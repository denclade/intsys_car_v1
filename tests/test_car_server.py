"""Protocol, CarServer and Car without a Raspberry Pi: real ZeroMQ over localhost,
I2C is a fake bus, GPIO is gpiozero's MockFactory, the camera is a numpy array."""
import copy
import socket
import threading
import time

import numpy as np
import pytest
import zmq
from gpiozero.pins.mock import MockFactory
from test_library import FakeBus

from intsys_car_v1 import CAR_CONFIG_STANDARD, Car, CarServer
from intsys_car_v1.comm_lib import SerializingContext
from intsys_car_v1.differential import Geometry, wheel_speeds
from intsys_car_v1.protocol import check_calibration, parse_differential, parse_reply
from intsys_car_v1.robot_hat import i2c

IMAGE = np.zeros((48, 64, 3), np.uint8)
STOP = {"speed": 0.0, "left": 0.0, "right": 0.0, "steering": 0.0, "pan": 0.0, "tilt": 0.0}


@pytest.fixture(autouse=True)
def fake_bus(monkeypatch):
    monkeypatch.setattr(i2c, "SMBus", FakeBus)
    i2c._detected_addresses.clear()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- protocol -----------------------------------------------------------------

def test_empty_reply_stops():
    assert parse_reply({}) == {**STOP, "left": None, "right": None}  # Räder folgen speed
    assert str(parse_reply({"controller": {"rt": 0, "lt": 0}})["speed"]) == "0.0"


def test_controller_data_like_the_standard():
    values = parse_reply({"controller": {"rt": 50, "lt": 0, "left_stick": {"left": 100},
                                         "right_stick": {"up": 50, "right": 50}}})
    assert values == {"speed": 50, "left": None, "right": None, "steering": -30, "pan": 45, "tilt": -32.5}
    assert parse_reply({"controller": {"rt": 0, "lt": 40}})["speed"] == -40


def test_direct_values_take_precedence_and_are_clamped():
    values = parse_reply({"controller": {"rt": 80, "steering": 10}, "speed": 20, "steering": 99, "motor": 5})
    assert values["speed"] == 20 and values["steering"] == 30
    assert parse_reply({"drive": {"speed": 30, "angle": -12}})["steering"] == -12
    assert parse_reply({"throttle": 15, "left": -200})["left"] == -100


@pytest.mark.parametrize("reply", [None, {"speed": "fast"}, {"speed": float("nan")}, {"controller": {"rt": []}}])
def test_invalid_replies_raise(reply):
    with pytest.raises(ValueError):
        parse_reply(reply)


def test_calibration_all_or_nothing():
    assert check_calibration({"servo_steering": {"compensate_angle": -8}}) == [
        ("servo_steering", "compensate_angle", -8.0)]
    for bad in ({"servo_steering": {"compensate_angle": 46}}, {"motor_left": {"pwm_pin": 1}},
                {"servo_pan": {"compensate_angle": True}}, {"servo_pan": 3}, {"unbekannt": {}}, []):
        with pytest.raises(ValueError):
            check_calibration(bad)


# --- CarServer ----------------------------------------------------------------

class FakeVehicle:
    """The vehicle side of the protocol, as SPARK-E or record_drive.py speak it."""

    def __init__(self, port):
        self.context = SerializingContext()
        self.socket = self.context.socket(zmq.PAIR)
        self.socket.setsockopt(zmq.RCVTIMEO, 2000)
        self.socket.connect(f"tcp://127.0.0.1:{port}")

    def exchange(self, message):
        self.socket.send_img(IMAGE, message)
        return self.socket.recv_json()

    def close(self):
        self.socket.close(linger=0)
        self.context.term()


@pytest.fixture
def server():
    port = free_port()
    car = CarServer(port=port, show_image=False)
    vehicle = FakeVehicle(port)
    yield car, vehicle
    car.close()
    vehicle.close()


def run_frames(car, vehicle, messages, body):
    """Vehicle sends each message; the server loop runs body once per frame."""
    replies = []
    thread = threading.Thread(target=lambda: replies.extend(vehicle.exchange(m) for m in messages))
    thread.start()
    for _ in messages:
        assert car.next_frame()
        body(car)
    car.close()  # sends the reply to the last frame
    thread.join(5)
    return replies


def test_server_values_stay_until_changed(server):
    car, vehicle = server
    sensors = {"ultraschall": 12.5, "linien": {"leftDetected": True, "centerValue": 210}}
    seen = []

    def body(car):
        seen.append((car.frame_count, car.distance, car.line_left, car.line_right, car.line_center_value))
        if car.frame_count == 1:
            car.speed = 40
            car.steering = 99
        if car.frame_count == 2:
            car.left = 10

    replies = run_frames(car, vehicle, [sensors, {"ultraschall": None}, {}], body)
    assert seen == [(1, 12.5, True, False, 210), (2, 999.0, False, False, None), (3, 999.0, False, False, None)]
    assert replies[0] == {"speed": 40.0, "steering": 30.0}
    assert replies[1] == {"speed": 40.0, "steering": 30.0, "left": 10.0}
    assert replies[2] == {}  # close() answers the last frame with "stop"
    assert car.right == 40.0


def test_setting_speed_drives_both_motors_again(server):
    car, _ = server
    car.left, car.right = 10, -10
    car.speed = 20
    assert (car.left, car.right) == (20.0, 20.0)
    with pytest.raises(ValueError):
        car.speed = "schnell"


def test_server_sends_differential_only_when_set(server):
    car, vehicle = server
    assert car.differential is None

    def body(car):
        if car.frame_count == 1:
            car.speed, car.differential = 30, False
        if car.frame_count == 3:
            car.differential = None  # wieder die Einstellung des Fahrzeugs

    replies = run_frames(car, vehicle, [{}, {}, {}], body)
    assert replies[0] == {"speed": 30.0, "differential": False}
    assert replies[1] == {"speed": 30.0, "differential": False}  # bleibt, bis geändert
    assert replies[2] == {}  # close() antwortet mit "anhalten"
    with pytest.raises(ValueError):
        car.differential = "aus"


def test_parse_differential():
    assert parse_differential({}) is None
    assert parse_differential({"differential": True}) is True
    assert parse_differential({"differential": False, "speed": 10}) is False
    for invalid in ({"differential": 1}, {"differential": "true"}, []):
        with pytest.raises(ValueError):
            parse_differential(invalid)


def test_server_calibration_is_sent_once(server):
    car, vehicle = server

    def body(car):
        if car.frame_count == 1:
            car.calibrate("servo_steering", "compensate_angle", -8)

    replies = run_frames(car, vehicle, [{}, {}], body)
    assert replies == [{"calibration": {"servo_steering": {"compensate_angle": -8}}}, {}]
    with pytest.raises(ValueError):
        car.calibrate("servo_steering", "compensate_angle", 60)


def test_drive_manually_keys_override_controller(server, monkeypatch):
    car, _ = server
    pressed = set()
    monkeypatch.setattr(CarServer, "key_pressed", lambda self, key: key in pressed)
    monkeypatch.setattr(CarServer, "controller", property(
        lambda self: {"rt": 50, "left_stick": {"right": 50}, "right_stick": {"left": 100}}))
    car.drive_manually()
    assert (car.speed, car.steering, car.pan) == (50, 15, -90)
    pressed.update({"s", "a"})
    car.drive_manually()
    assert (car.speed, car.steering, car.pan) == (-100, -30, -90)


def test_next_frame_after_close_ends_the_loop(server):
    car, _ = server
    car.close()
    assert not car.next_frame()


# --- Car ----------------------------------------------------------------------

@pytest.fixture
def car(monkeypatch):
    factory = MockFactory()
    vehicle = Car(config=CAR_CONFIG_STANDARD, factory=factory)
    speeds = {"left": [], "right": []}
    for side in speeds:
        motor = getattr(vehicle, f"motor_{side}")
        monkeypatch.setattr(motor, "setSpeed", lambda value, side=side: speeds[side].append(value))
    angles = {name: [] for name in ("steering", "pan", "tilt")}
    for name in angles:
        servo = getattr(vehicle, f"servo_{name}")
        monkeypatch.setattr(servo, "setAngle", lambda value, name=name: angles[name].append(value))
    monkeypatch.setattr(vehicle.ultrasonic, "get_distance_cm", lambda: None)
    monkeypatch.setattr(vehicle.line_sensor, "get_line_detection_data",
                        lambda: {"leftDetected": False, "centerDetected": True, "rightDetected": False})
    monkeypatch.setattr(vehicle, "_capture", lambda: IMAGE)
    vehicle.speeds, vehicle.angles = speeds, angles
    yield vehicle
    vehicle.close()
    factory.close()


def test_car_properties_drive_the_hardware(car):
    car.speed = 40
    car.steering = -50
    car.left = -20
    inner, outer = wheel_speeds(40, -30)
    assert car.speeds == {"left": [40.0, inner, -20.0], "right": [40.0, outer]}
    assert car.angles["steering"] == [-30.0]
    assert (car.speed, car.left, car.right, car.steering) == (40.0, -20.0, outer, -30.0)
    assert car.distance == 999.0 and car.line_center and not car.line_left


def test_car_differential_follows_steering_and_can_be_switched_off(car):
    car.steering = 30
    car.speed = 40
    assert (car.left, car.right) == wheel_speeds(40, 30)
    assert car.right < 40 < car.left  # rechts ist innen
    car.steering = -10  # neuer Einschlag gilt sofort
    assert (car.left, car.right) == wheel_speeds(40, -10)
    car.differential = False
    assert (car.left, car.right) == (40.0, 40.0)
    assert car.speeds["left"][-1] == car.speeds["right"][-1] == 40.0
    car.differential = True
    car.left, car.right = 10, 20  # eigene Werte: Lenkung ändert sie nicht
    car.steering = 30
    assert (car.left, car.right) == (10.0, 20.0)


def test_car_differential_off_from_the_start():
    factory = MockFactory()
    plain = Car(config=CAR_CONFIG_STANDARD, factory=factory, differential=False)
    try:
        plain.steering, plain.speed = 30, 40
        assert (plain.left, plain.right) == (40.0, 40.0)
    finally:
        plain.close()
        factory.close()


def test_car_takes_differential_settings_from_the_config():
    factory = MockFactory()
    config = copy.deepcopy(CAR_CONFIG_STANDARD)
    config["differential"].update(enabled=False, track_mm=100, max_wheel_angle=30)
    geometry = Geometry(wheelbase_mm=95, track_mm=100, max_wheel_angle=30)
    vehicle = Car(config=config, factory=factory)
    try:
        vehicle.steering, vehicle.speed = 30, 40
        assert (vehicle.left, vehicle.right) == (40.0, 40.0)  # aus laut Konfiguration
        vehicle.differential = True  # Fahrzeuggeometrie aus der Konfiguration
        assert (vehicle.left, vehicle.right) == wheel_speeds(40, 30, geometry)
        assert (vehicle.left, vehicle.right) != wheel_speeds(40, 30)
    finally:
        vehicle.close()
    forced = Car(config=config, factory=factory, differential=True)  # Parameter vor Konfiguration
    try:
        assert forced.differential
    finally:
        forced.close()
        factory.close()


def test_car_rejects_invalid_geometry_before_claiming_pins():
    factory = MockFactory()
    config = copy.deepcopy(CAR_CONFIG_STANDARD)
    config["differential"]["track_mm"] = 0
    try:
        with pytest.raises(ValueError, match="Spurweite"):
            Car(config=config, factory=factory)
        Car(config=CAR_CONFIG_STANDARD, factory=factory).close()  # Pins noch frei
    finally:
        factory.close()


def test_car_without_server_just_loops(car):
    assert car.next_frame() and car.next_frame()
    assert car.frame_count == 2


def test_car_and_server_end_to_end(car):
    port = free_port()
    server = CarServer(port=port, show_image=False)
    car.connect("127.0.0.1", port)
    seen = []

    def server_loop():
        while server.next_frame():
            seen.append((server.distance, server.line_center, server.message["actor_data"]["speed"]))
            if server.frame_count == 1:
                server.speed = 40
                server.steering = 20
                server.calibrate("motor_left", "min_speed_to_move", 30)
            if server.frame_count == 3:
                server.close()  # the reply to frame 3 is empty: stop

    thread = threading.Thread(target=server_loop)
    thread.start()
    for _ in range(2):
        assert car.next_frame()
    assert (car.speed, car.steering) == (40.0, 20.0)
    assert (car.left, car.right) == wheel_speeds(40, 20)  # Differenzial auch mit Server
    assert car.motor_left.min_speed_to_move == 30
    assert car.sensor_data()["calibration"]["motor_left"]["min_speed_to_move"] == 30
    assert car.next_frame()
    thread.join(5)
    assert seen == [(999.0, True, 0.0), (999.0, True, 40.0), (999.0, True, 40.0)]
    assert (car.speed, car.left, car.right, car.steering) == (0.0, 0.0, 0.0, 0.0)


def test_car_reports_rejected_calibration_once(car):
    car._apply_calibration({"servo_tilt": {"compensate_angle": 99}})
    assert "servo_tilt" in car.sensor_data()["calibration_error"]
    assert car.servo_tilt.compensate_angle == 0


# --- vision -------------------------------------------------------------------

def test_brightness_and_color_share(server, tmp_path):
    car, _ = server
    assert car.brightness() == 0.0 and car.color_share("red") == 0.0  # no image yet
    image = np.zeros((30, 90, 3), np.uint8)
    image[:, :30] = (0, 0, 255)       # left third red (BGR)
    image[:, 60:] = (255, 255, 255)   # right third white
    car.image = image
    assert car.brightness("right") == 255.0 and car.brightness("center") == 0.0
    assert 0 < car.brightness("left") < 255
    assert car.color_share("red") == 33.3 and car.color_share("red", "left") == 100.0
    assert car.color_share("blue") == 0.0
    with pytest.raises(ValueError):
        car.color_share("lila")
    first, second = car.save_image(tmp_path / "bilder"), car.save_image(tmp_path / "bilder")
    assert first.endswith("bild_1.jpg") and second.endswith("bild_2.jpg")


def test_car_image_analysis(car):
    assert car.brightness("all") == 0.0 and car.color_share("green") == 0.0


# --- Xbox controller ------------------------------------------------------------

class FakePygame:
    """Just enough of pygame.joystick for XboxController."""

    class error(Exception):
        pass

    def __init__(self):
        self.axes = None  # None = no controller plugged in
        fake = self

        class Joystick:
            def __init__(self, index):
                pass

            def init(self):
                pass

            def get_name(self):
                return "Xbox 360 Controller"

            def get_axis(self, index):
                if fake.axes is None:
                    raise fake.error("unplugged")
                return fake.axes[index]

        class joystick:
            init = staticmethod(lambda: None)
            get_count = staticmethod(lambda: 0 if fake.axes is None else 1)

        joystick.Joystick = Joystick
        self.joystick = joystick


def test_xbox_controller_hotplug_and_mapping():
    from intsys_car_v1.controller import XboxController, neutral
    pygame = FakePygame()
    xbox = XboxController(pygame, backend="pygame")
    assert xbox.read() == neutral() and not xbox.connected
    pygame.axes = [-1.0, 0.05, -1.0, 0.5, -0.5, 1.0]  # stick left, nearly centred, rt pressed
    data = xbox.read()
    assert xbox.connected and xbox.name == "Xbox 360 Controller"
    assert data["left_stick"] == {"left": 100, "right": 0, "up": 0, "down": 0}
    assert data["right_stick"] == {"left": 0, "right": 50, "up": 50, "down": 0}
    assert (data["lt"], data["rt"]) == (0, 100)
    assert parse_reply({"controller": data})["steering"] == -30
    pygame.axes = None
    assert xbox.read() == neutral() and not xbox.connected


def test_car_calibrate_directly_and_stop(car):
    car.steering = 10
    car.calibrate("servo_steering", "compensate_angle", -8)
    assert car.servo_steering.compensate_angle == -8
    assert car.angles["steering"][-1] == 10.0  # servo moves to the new centre
    with pytest.raises(ValueError):
        car.calibrate("servo_steering", "compensate_angle", 99)
    car.speed = 40
    car.stop()
    assert (car.speed, car.left, car.steering, car.pan) == (0.0, 0.0, 0.0, 0.0)


def test_server_stop(server):
    car, _ = server
    car.left, car.steering = 30, 20
    car.stop()
    assert (car.speed, car.left, car.right, car.steering) == (0.0, 0.0, 0.0, 0.0)


def stop_ultrasonic(car):
    car._ultrasonic_stop.set()
    car._ultrasonic_thread.join()


def test_car_frames_do_not_wait_for_ultrasonic(car, monkeypatch):
    entered, finish = threading.Event(), threading.Event()

    def slow_distance():
        entered.set()
        finish.wait(1)
        return 42

    monkeypatch.setattr(car.ultrasonic, "get_distance_cm", slow_distance)
    try:
        assert entered.wait(1)
        started = time.monotonic()
        assert car.next_frame() and car.next_frame()
        assert time.monotonic() - started < 0.5
        assert car.sensor_data()["ultraschall"] is None
        assert not finish.is_set()
        finish.set()
        stop_ultrasonic(car)
        assert car._measure(force=True)["ultraschall"] == 42
    finally:
        finish.set()


def test_car_waits_for_first_distance(car):
    assert car._distance_sample is not None  # Car() hat auf die erste Messung gewartet
    assert "ultrasonic" not in car.sensor_errors


def test_car_stale_distance_is_unknown(car):
    stop_ultrasonic(car)
    car._distance_sample = (12.0, None, time.monotonic())
    assert car._measure(force=True)["ultraschall"] == 12.0 and car.distance == 12.0
    car._distance_sample = (12.0, None, time.monotonic() - 1)
    assert car._measure(force=True)["ultraschall"] is None and car.distance == 999.0
    assert "veraltet" in car.sensor_errors["ultrasonic"]


def test_car_ultrasonic_thread_survives_unexpected_errors(car, monkeypatch):
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("kaputt")
        return 33.0

    monkeypatch.setattr(car.ultrasonic, "get_distance_cm", flaky)
    deadline = time.monotonic() + 2
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.01)
    assert car._ultrasonic_thread.is_alive()
    assert car._measure(force=True)["ultraschall"] == 33.0


def test_car_frame_rate_keeps_a_fixed_grid(car):
    started = time.monotonic()
    for _ in range(31):
        car.next_frame()
    assert 0.95 < time.monotonic() - started < 1.15  # 30 Abstände zu 1/30 s


def test_car_sends_timing(car):
    data = car.sensor_data()
    timing = data["timing"]
    assert abs(timing["sent"] - time.time()) < 1
    assert timing["image_age"] is None  # Testbild ohne Kamera-Metadaten
    assert 0 <= timing["ultrasonic_age"] < 0.5


def test_exposure_time_from_libcamera_timestamp():
    from intsys_car_v1.car import _exposure_time
    assert _exposure_time({}) is None and _exposure_time({"SensorTimestamp": 0}) is None
    stamp = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - 30_000_000
    assert 0.029 <= time.monotonic() - _exposure_time({"SensorTimestamp": stamp}) < 0.5


def test_car_uses_the_newest_reply(car):
    """Server mit Extra-Antworten (ältere Dashboards): kein Rückstau alter Befehle."""
    port = free_port()
    ctx = SerializingContext()
    server = ctx.socket(zmq.PAIR)
    server.bind(f"tcp://127.0.0.1:{port}")
    try:
        car.connect("127.0.0.1", port)
        first = threading.Thread(target=car.next_frame)
        first.start()
        server.recv_img()
        server.send_json({"speed": 5})
        first.join(3)
        assert car.speed == 5.0
        for speed in (10, 20, 30):  # unaufgefordert, liegen vor dem nächsten Bild bereit
            server.send_json({"speed": speed})
        time.sleep(0.1)
        assert car.next_frame()
        server.recv_img()
        assert car.speed == 30.0
        assert not car._socket.poll(0)  # nichts mehr im Rückstau
        server.send_json({"speed": 40, "steering": 30, "left": 10})
        assert car.next_frame()
        server.recv_img()
        # Server steuert ein Rad selbst: kein Differenzial, das andere folgt speed
        assert (car.speed, car.left, car.right) == (40.0, 10.0, 40.0)
        server.send_json({"speed": 40, "steering": 30, "differential": False})
        assert car.next_frame()
        server.recv_img()
        assert not car.differential and (car.left, car.right) == (40.0, 40.0)  # Server schaltet ab
        server.send_json({"speed": 40, "steering": 30})
        assert car.next_frame()
        server.recv_img()
        # ohne differential gilt wieder die Einstellung des Fahrzeugs
        assert car.differential and (car.left, car.right) == wheel_speeds(40, 30)
        car.differential = False
        server.send_json({"speed": 40, "steering": 30, "differential": True})
        assert car.next_frame()
        server.recv_img()
        assert (car.left, car.right) == wheel_speeds(40, 30)  # Server hat Vorrang
        server.send_json({"speed": 40, "steering": 30, "differential": "ja"})
        assert car.next_frame()
        server.recv_img()
        assert (car.speed, car.left, car.right) == (0.0, 0.0, 0.0)  # ungültig: anhalten
    finally:
        server.close(linger=0)
        ctx.term()


OLD_CAR = """
import sys, time
import numpy as np, zmq
from intsys_car_v1.comm_lib import SerializingContext
ctx = SerializingContext(); s = ctx.socket(zmq.PAIR); s.connect(f"tcp://127.0.0.1:{sys.argv[1]}")
s.send_img(np.zeros((8, 8, 3), np.uint8), {}); s.recv_json()
print("ready", flush=True); time.sleep(30)
"""


def test_server_heartbeat_frees_port_from_vanished_car(monkeypatch):
    """Fahrzeug ohne Abmeldung weg (eingefrorener Prozess): ein neues kommt trotzdem durch."""
    import os
    import signal
    import subprocess
    import sys
    import intsys_car_v1.server as server_module
    monkeypatch.setattr(server_module, "HEARTBEAT_IVL_MS", 100)
    monkeypatch.setattr(server_module, "HEARTBEAT_TIMEOUT_MS", 300)
    port = free_port()
    server = CarServer(port=port, show_image=False)
    old = subprocess.Popen([sys.executable, "-c", OLD_CAR, str(port)], stdout=subprocess.PIPE, text=True)
    ctx = SerializingContext()
    new = ctx.socket(zmq.PAIR)
    try:
        assert server.next_frame()
        server._send_reply()
        assert old.stdout.readline().strip() == "ready"
        os.kill(old.pid, signal.SIGSTOP)
        new.setsockopt(zmq.SNDTIMEO, 0)
        new.connect(f"tcp://127.0.0.1:{port}")
        deadline = time.monotonic() + 5
        received = False
        while not received and time.monotonic() < deadline:
            try:
                new.send_img(IMAGE, {"ultraschall": 7})
            except zmq.Again:
                pass
            received = server._socket.poll(200)
        assert received
    finally:
        os.kill(old.pid, signal.SIGKILL)
        old.wait()
        new.close(linger=0)
        ctx.term()
        server.close()


def test_camera_tuning_for_noir_modules(tmp_path):
    from intsys_car_v1.car import camera_tuning

    class FakePicamera2:
        files = {"ov5647_noir.json": {"algorithms": "noir"}}

        @staticmethod
        def global_camera_info():
            # Startet libcamera mit dem Standard-Tuning; danach wirkte tuning=… nicht mehr.
            raise AssertionError("global_camera_info() vor Picamera2(tuning=…)")

        @classmethod
        def load_tuning_file(cls, name):
            if name not in cls.files:
                raise RuntimeError("Tuning file not found")
            return cls.files[name]

    sysfs = tmp_path / "video4linux"
    for device, name in (("v4l-subdev0", "rp1-cfe-csi2_ch0"), ("v4l-subdev1", "ov5647 10-0036")):
        (sysfs / device).mkdir(parents=True)
        (sysfs / device / "name").write_text(name + "\n")
    assert camera_tuning(FakePicamera2, False, sysfs) is None  # normales Modul: Standard
    assert camera_tuning(FakePicamera2, True, sysfs) == {"algorithms": "noir"}
    (sysfs / "v4l-subdev1" / "name").write_text("imx999 10-0010\n")
    assert camera_tuning(FakePicamera2, True, sysfs) is None  # keine NoIR-Datei: Standard statt Absturz
    assert camera_tuning(FakePicamera2, True, tmp_path / "fehlt") is None


# Picamera2.sensor_modes (gekürzt) der beiden Kameras in der Flotte
OV5647_MODES = [
    {"size": (640, 480), "fps": 58.92, "crop_limits": (16, 0, 2560, 1920)},
    {"size": (1296, 972), "fps": 46.34, "crop_limits": (0, 0, 2592, 1944)},
    {"size": (1920, 1080), "fps": 32.81, "crop_limits": (348, 434, 1928, 1080)},
    {"size": (2592, 1944), "fps": 15.63, "crop_limits": (0, 0, 2592, 1944)},
]
IMX219_MODES = [
    {"size": (640, 480), "fps": 103.33, "crop_limits": (1000, 752, 1280, 960)},
    {"size": (1640, 1232), "fps": 41.85, "crop_limits": (0, 0, 3280, 2464)},
    {"size": (1920, 1080), "fps": 47.57, "crop_limits": (680, 692, 1920, 1080)},
    {"size": (3280, 2464), "fps": 21.19, "crop_limits": (0, 0, 3280, 2464)},
]


def test_sensor_mode_prefers_large_full_view_modes():
    from intsys_car_v1.car import sensor_mode
    assert sensor_mode(OV5647_MODES, 30)["size"] == (1296, 972)  # nicht 640 × 480, nicht der 1080p-Ausschnitt
    assert sensor_mode(OV5647_MODES, 50)["size"] == (640, 480)   # nur der schafft 50 FPS
    assert sensor_mode(IMX219_MODES, 30)["size"] == (1640, 1232)
    assert sensor_mode(OV5647_MODES, 100) is None                # libcamera entscheidet
    assert sensor_mode([], 30) is None


# --- Info-Spalte im Kamerafenster ---------------------------------------------

def test_info_panel_draws_vehicle_data(monkeypatch):
    pygame = pytest.importorskip("pygame")
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    from intsys_car_v1 import panel

    car = CarServer(port=free_port())
    try:
        assert car._show()  # wartet: Spalte ohne Daten
        needed = car._panel_needed(pygame)
        assert car._window.get_size() == (640 + panel.WIDTH, max(480, needed))
        car.image = IMAGE
        car.message = {"ultraschall": 12.5, "linien": {"centerDetected": True, "centerValue": 210},
                       "actor_data": {"speed": 40, "steering_angle": -15},
                       "sensor_errors": {"linien": "I2C"}, "timing": {"image_age": 0.07},
                       "calibration": {"servo_steering": {"compensate_angle": -12}}}
        car.speed, car.left = 40, 60
        info = car._info()
        assert info["target"]["steering"] == 0 and info["motors"] == (60, 40)
        assert car._show()  # neue Bildgröße: Fenster passt sich an
        assert car._window.get_size() == (64 + panel.WIDTH, needed)
        _, height = panel.draw(pygame, info, needed)
        assert height == needed  # Fenster springt nicht
    finally:
        car.close()


def test_window_scales_image_and_panel_font(monkeypatch):
    pygame = pytest.importorskip("pygame")
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    from intsys_car_v1 import panel

    car = CarServer(port=free_port())
    try:
        car.image = np.full((48, 64, 3), 255, np.uint8)
        car._show()
        # größeres Fenster: Bild wird hochskaliert, Spalte bleibt gleich breit
        pygame.display.set_mode((1000, 600), pygame.RESIZABLE)
        car._show()
        window = pygame.display.get_surface()
        assert car._camera_cache[1].get_size() == (700, 525)
        assert window.get_at((350, 300))[:3] == (255, 255, 255)  # Bild, mittig
        assert window.get_at((350, 10))[:3] == (0, 0, 0)         # schwarzer Balken
        assert window.get_at((1000 - panel.WIDTH + 2, 3))[:3] == panel.BASE

        def key(code):
            pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=code, mod=pygame.KMOD_CTRL))
            car._show()

        key(pygame.K_PLUS)
        assert car._panel_scale == 1.1
        assert window.get_at((1000 - panel.width(1.1) + 2, 3))[:3] == panel.BASE
        for _ in range(20):
            key(pygame.K_PLUS)
        assert car._panel_scale == panel.SCALE_MAX
        assert pygame.display.get_surface().get_size()[1] >= car._panel_needed(pygame)
        key(pygame.K_0)
        assert car._panel_scale == 1.0
        key(pygame.K_MINUS)
        assert car._panel_scale == 0.9
        pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_q, mod=0))
        assert not car._show()
    finally:
        car.close()
