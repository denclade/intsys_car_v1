"""Motoren bleiben nie unbeaufsichtigt an: Signale, Busfehler, Abbruch beim Beenden."""
import signal
import subprocess
import sys
import threading
import time

import pytest
import zmq

from test_car_server import IMAGE, FakeVehicle, car, fake_bus, free_port, server  # noqa: F401

PROGRAM = '''
import sys, time
from gpiozero.pins.mock import MockFactory
from intsys_car_v1.robot_hat import i2c

class Bus:
    def __init__(self, bus): pass
    def write_word_data(self, *args): pass
    write_byte_data = write_word_data
    def read_byte(self, address): return 0
    def close(self): pass

i2c.SMBus = Bus
from intsys_car_v1 import Car
car = Car(factory=MockFactory())
for name in ("left", "right"):
    motor = getattr(car, "motor_" + name)
    percent = motor.pwm.pulse_width_percent
    motor.pwm.pulse_width_percent = lambda v, n=name: print(n, float(v), flush=True)
car.speed = 40
print("ready", flush=True)
time.sleep(20)
'''


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_signals_stop_the_motors(signum):
    process = subprocess.Popen([sys.executable, "-c", PROGRAM], text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    guard = threading.Timer(20, process.kill)
    guard.start()
    try:
        before = list(iter(process.stdout.readline, "ready\n"))
        process.send_signal(signum)
        after = process.stdout.read().split("\n")
    finally:
        guard.cancel()
        process.kill()
        process.wait()
    assert len(before) == 2 and all(float(line.split()[1]) > 0 for line in before)
    assert {"left 0.0", "right 0.0"} <= set(after)


def test_own_signal_handlers_are_kept():
    from intsys_car_v1.car import _exit_on_signals
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        _exit_on_signals()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN  # nohup
    finally:
        signal.signal(signal.SIGHUP, previous)


def broken(speeds):
    """setSpeed, das nur beim Fahren funktioniert hat und jetzt I2C-Fehler wirft."""
    def fail(value):
        speeds.append("Fehler")
        raise OSError("bus error")
    return fail


def test_motor_error_stops_the_other_motor(car, monkeypatch):  # noqa: F811
    car.differential = False
    car.speed = 40
    monkeypatch.setattr(car.motor_left, "setSpeed", broken([]))
    for action in (lambda: setattr(car, "speed", 60), car.stop, lambda: setattr(car, "left", 20)):
        car.motor_right.setSpeed(40)
        with pytest.raises(OSError):
            action()
        assert car.speeds["right"][-1] == 0


def test_servo_error_does_not_skip_the_motor_stop(car, monkeypatch):  # noqa: F811
    car.speed = 40
    monkeypatch.setattr(car.servo_steering, "setAngle", broken([]))
    with pytest.raises(OSError):
        car.stop()
    assert car.speeds["left"][-1] == car.speeds["right"][-1] == 0
    # Dasselbe, wenn die Antwort des Servers ausbleibt.
    car.differential = False
    car.speed = 40

    class SilentServer:
        def send_img(self, *args):
            raise zmq.Again
        def close(self, linger):
            pass
    car._socket, car._context = SilentServer(), type("Context", (), {"term": lambda self: None})()
    with pytest.raises(OSError):
        car.next_frame()
    assert car.speeds["left"][-1] == car.speeds["right"][-1] == 0


def test_interrupted_close_can_be_repeated(car, monkeypatch):  # noqa: F811
    car.speed = 40
    with monkeypatch.context() as patch:
        def interrupt(value):
            raise KeyboardInterrupt
        patch.setattr(car.motor_left, "setSpeed", interrupt)
        with pytest.raises(KeyboardInterrupt):
            car.close()
    car.close()  # wie atexit
    assert car.speeds["left"][-1] == car.speeds["right"][-1] == 0


def test_unreadable_reply_stops_the_car(car):  # noqa: F811
    context = zmq.Context()
    peer = context.socket(zmq.PAIR)
    port = peer.bind_to_random_port("tcp://127.0.0.1")
    try:
        car.connect("127.0.0.1", port)
        car.speed = 40
        peer.send(b"\xff kein JSON")
        assert car.next_frame()
        assert car.speed == 0
        first = car._socket
        car.connect("127.0.0.1", port)
        assert first.closed  # eine zweite Verbindung würde den PAIR-Platz blockieren
    finally:
        car.close()
        peer.close(linger=0)
        context.term()


def test_server_uses_the_newest_waiting_frame(server):  # noqa: F811
    control, vehicle = server
    vehicle.socket.send(b"kein JSON")
    for number in range(5):
        vehicle.socket.send_img(IMAGE, {"ultraschall": number})
    time.sleep(0.3)
    assert control.next_frame()
    assert control.distance == 4 and control.frame_count == 1


def test_server_keeps_calibration_until_it_is_sent(server, monkeypatch):  # noqa: F811
    control, vehicle = server
    vehicle.socket.send_img(IMAGE, {})
    assert control.next_frame()
    control.calibrate("servo_steering", "compensate_angle", -8)

    def busy(reply):
        raise zmq.Again
    with monkeypatch.context() as patch:
        patch.setattr(type(control._socket), "send_json", lambda self, reply: busy(reply))
        control._send_reply()
    control._send_reply()
    assert vehicle.socket.recv_json()["calibration"] == {"servo_steering": {"compensate_angle": -8}}


def test_i2c_fallback_address_is_not_remembered(monkeypatch):
    from intsys_car_v1.robot_hat import i2c

    class Bus:
        present = set()
        def __init__(self, bus):
            pass
        def read_byte(self, address):
            if address not in self.present:
                raise OSError
            return 0
        def close(self):
            pass
    monkeypatch.setattr(i2c, "SMBus", Bus)
    i2c._detected_addresses.clear()
    assert i2c.I2C(address=[0x14, 0x15]).address == 0x14  # Bus gestört
    Bus.present = {0x15}
    device = i2c.I2C(address=[0x14, 0x15])
    assert device.address == 0x15
    assert device.is_ready() and device.scan() == [0x15]
