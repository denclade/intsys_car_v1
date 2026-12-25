"""Das ganze Fahrzeug als ein Objekt: Hardware aus /etc/intsys/car.toml, Steuerwerte als
Eigenschaften, optional ferngesteuert von einem Schüler-Server (CarServer)::

    from intsys_car_v1.car import Car

    car = Car()
    car.steering = 30
    car.speed = 40
    time.sleep(5)
    car.speed = 0

Mit Server (gleiche Regeln wie SPARK-E)::

    car = Car()
    car.connect("192.168.0.10")
    while car.next_frame():          # Bild + Sensordaten senden, nach der Antwort fahren
        pass

Motoren, Servos und Sensoren bleiben als car.motor_left, car.servo_steering usw.
erreichbar. Car belegt die GPIO-Pins: nicht zusätzlich eigene Motor/HC_SR04-Objekte
für dieselben Pins anlegen.
"""
import atexit
import signal
import sys
import time
import threading
import uuid
from contextlib import suppress
from pathlib import Path

import zmq

from .actors import Motor, Servo
from .comm_lib import SerializingContext
from .config import load_car_config
from .differential import Geometry, wheel_speeds
from .protocol import (
    ACTUATOR_LIMITS,
    HEARTBEAT_IVL_MS,
    HEARTBEAT_TIMEOUT_MS,
    JPEG_QUALITY,
    NO_ECHO,
    PORT,
    actuator_value,
    check_calibration,
    parse_differential,
    parse_reply,
)
from .sensors import HC_SR04, AnalogGrayscale
from .vision import ImageMixin

FRAME_INTERVAL = 1 / 30  # Ziel 30 Bilder/s
ULTRASONIC_INTERVAL = 0.07  # >60 ms zwischen Triggern
ULTRASONIC_MAX_AGE = 0.5  # ältere Messwerte gelten als unbekannt
ULTRASONIC_STARTUP_WAIT = 0.2  # Car() wartet so lange auf die erste Messung (eine dauert <= ~80 ms)
REPLY_TIMEOUT_MS = 2000  # ohne Antwort nach 2 s anhalten (Standard)
_SERVOS = {"steering": "servo_steering", "pan": "servo_pan", "tilt": "servo_tilt"}


def _actuator(key, doc):
    return property(lambda self: self._values[key], lambda self, value: self._set(key, value), doc=doc)


def _line(key):
    return property(lambda self: bool(self._measure()["linien"].get(key, False)),
                    doc=f"Liniensensor: {key} (True/False)")


def _line_value(key):
    return property(lambda self: self._measure()["linien"].get(key), doc=f"Liniensensor-Rohwert {key}")


def _exposure_time(metadata):
    """libcamera SensorTimestamp (CLOCK_BOOTTIME in ns, Belichtungsbeginn) als time.monotonic().

    None, wenn er fehlt oder unplausibel ist: lieber unbekannt als falsch.
    """
    stamp = (metadata or {}).get("SensorTimestamp")
    if not isinstance(stamp, int):
        return None
    age = (time.clock_gettime_ns(time.CLOCK_BOOTTIME) - stamp) / 1e9
    return time.monotonic() - age if 0 <= age < 5 else None


def camera_tuning(picamera2, noir, sysfs="/sys/class/video4linux"):
    """Tuning für Picamera2(tuning=…): bei NoIR-Modulen <sensor>_noir.json, sonst None (Standard).

    Den fehlenden IR-Filter kann der Sensor nicht melden, deshalb steht er in car.toml
    (camera.noir). Das Sensormodell (z. B. ov5647, imx219) kommt aus sysfs, nicht aus
    Picamera2.global_camera_info(): Die startet libcamera schon mit dem Standard-Tuning,
    und Picamera2(tuning=…) wirkt danach nicht mehr.
    """
    if not noir:
        return None
    models = []
    for name_file in sorted(Path(sysfs).glob("*/name")):  # z. B. "ov5647 10-0036"
        try:
            model = name_file.read_text().split()[0]
        except (OSError, IndexError):
            continue
        if model not in models:
            models.append(model)
    for model in models:  # andere Geräte (CSI, ISP) haben keine Tuning-Datei
        try:
            return picamera2.load_tuning_file(f"{model}_noir.json")
        except RuntimeError:
            continue
    print(f"Keine NoIR-Tuning-Datei gefunden (Geräte: {', '.join(models) or 'keine'}), "
          "nutze das Standard-Tuning")
    return None


def sensor_mode(modes, fps):
    """Sensor-Modus für Picamera2 (raw={"size": …}): der größte mit vollem Bildwinkel, der fps schafft.

    Ohne Vorgabe nimmt libcamera den kleinsten passenden Modus; beim OV5647 ist das für
    640 × 480 ein stark zusammengefasster Modus mit wenig Schärfe und viel Rauschen. Ein
    größerer Modus, den der ISP herunterskaliert, sieht deutlich besser aus (OV5647:
    1296 × 972, IMX219: 1640 × 1232). None, wenn kein Modus fps schafft (libcamera wählt).
    """
    fast = [mode for mode in modes if mode.get("fps", 0) >= fps]
    if not fast:
        return None
    def view(mode):  # Bildwinkel als Fläche des genutzten Sensorausschnitts
        return mode["crop_limits"][2] * mode["crop_limits"][3]
    widest = max(view(mode) for mode in fast)
    full_view = [mode for mode in fast if view(mode) >= 0.95 * widest]
    return max(full_view, key=lambda mode: mode["size"][0] * mode["size"][1])


def _timing(image_time, ultrasonic_time):
    """Zeitfelder fürs Protokoll (wie SPARK-E): Sendezeit (Unix) und Alter der Daten in s."""
    now = time.monotonic()

    def age(stamp):
        return None if stamp is None else round(max(0.0, now - stamp), 4)
    return {"sent": time.time(), "image_age": age(image_time), "ultrasonic_age": age(ultrasonic_time)}


def _exit_on_signals():
    """SIGTERM (kill, systemd) und SIGHUP (SSH weg) beenden Python sonst ohne atexit.

    Die Motor-PWM erzeugt der Robot HAT selbst, die Motoren liefen also weiter. Eigene
    Handler des Programms und ein ignoriertes SIGHUP (nohup) bleiben unverändert.
    """
    if threading.current_thread() is not threading.main_thread():
        return  # signal.signal() geht nur im Hauptthread
    for signum in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if signum is not None and signal.getsignal(signum) is signal.SIG_DFL:
            signal.signal(signum, lambda number, _frame: sys.exit(128 + number))


class Car(ImageMixin):
    """PiCar-X mit Robot HAT nach dem intsys-car-v1-Standard."""

    speed = _actuator("speed", "Geschwindigkeit beider Motoren, −100 … 100 (mit Differenzial)")
    left = _actuator("left", "Motor links, −100 … 100")
    right = _actuator("right", "Motor rechts, −100 … 100")
    steering = _actuator("steering", "Lenkung in Grad, −30 … 30, positiv = rechts")
    pan = _actuator("pan", "Kamera schwenken in Grad, −90 … 90")
    tilt = _actuator("tilt", "Kamera neigen in Grad, −65 (oben) … 40 (unten)")

    line_left = _line("leftDetected")
    line_center = _line("centerDetected")
    line_right = _line("rightDetected")
    line_left_value = _line_value("leftValue")
    line_center_value = _line_value("centerValue")
    line_right_value = _line_value("rightValue")

    def __init__(self, config=None, factory=None, jpeg_quality=JPEG_QUALITY, differential=None):
        self.config = config if config is not None else load_car_config()
        # Vor der Hardware prüfen: Eine ungültige Geometrie soll keine Pins belegen.
        differential_config = dict(self.config["differential"])
        enabled = differential_config.pop("enabled")
        self._geometry = Geometry(**differential_config)
        self.jpeg_quality = jpeg_quality  # Bilder an den Server; kleiner = weniger WLAN-Last
        if factory is None:
            from gpiozero.pins.lgpio import LGPIOFactory
            factory = LGPIOFactory()
        self.factory = factory
        self.motor_left = Motor(factory=factory, **self.config["motor_left"])
        self.motor_right = Motor(factory=factory, **self.config["motor_right"])
        self.servo_steering = Servo("Lenkung", **self.config["servo_steering"])
        self.servo_pan = Servo("Kamera schwenken", **self.config["servo_pan"])
        self.servo_tilt = Servo("Kamera neigen", **self.config["servo_tilt"])
        self.ultrasonic = HC_SR04(factory=factory, **self.config["ultrasonic"])
        self.line_sensor = AnalogGrayscale(**self.config["line_sensor"])

        self.reply = {}        # letzte Antwort des Servers
        self.frame_count = 0   # Anzahl Durchläufe von next_frame()
        self.sensor_errors = {}
        self._values = dict.fromkeys(ACTUATOR_LIMITS, 0.0)
        # None: wie in car.toml [differential] enabled
        self._differential = bool(enabled if differential is None else differential)
        self._server_differential = None  # differential der letzten Server-Antwort, None = nicht gesendet
        self._wheels_follow_speed = False  # True: zuletzt speed gesetzt, nicht left/right
        self._calibration_session = uuid.uuid4().hex
        self._calibration_error = None
        self._distance_sample = None  # (Abstand oder None, Fehler oder None, Zeitpunkt)
        self._distance_ready = threading.Event()
        self._ultrasonic_stop = threading.Event()
        self._ultrasonic_thread = None
        self._sensors = None
        self._sensors_time = None
        self._camera = None
        self._image = None
        self._image_time = None  # time.monotonic() des Belichtungsbeginns
        self._context = None
        self._socket = None
        self._server_lost = False
        self._frame_deadline = None
        self._closed = False
        atexit.register(self.close)
        _exit_on_signals()
        self.stop()
        self._ultrasonic_thread = threading.Thread(target=self._sample_distance, name="ultrasonic", daemon=True)
        self._ultrasonic_thread.start()
        self._distance_ready.wait(ULTRASONIC_STARTUP_WAIT)  # sonst gälte der Weg anfangs als frei

    # --- Steuerung ----------------------------------------------------------

    def stop(self):
        """Motoren aus, Lenkung und Kamera geradeaus.

        Motoren zuerst; ein Fehler an einem Gerät lässt die übrigen nicht aus.
        """
        failure = None
        for key in ("speed", *_SERVOS):
            try:
                self._set(key, 0)
            except Exception as error:
                failure = failure or error
        if failure is not None:
            raise failure

    @property
    def differential(self):
        """Elektronisches Differenzial für speed (Standard: car.toml [differential] enabled).

        An: Bei Lenkeinschlag dreht das kurveninnere Hinterrad langsamer, das äußere
        schneller (siehe intsys_car_v1.differential). left/right selbst gesetzt gelten
        immer unverändert. Sendet ein Server differential (CarServer.differential), gilt
        für seine Antwort dessen Wert; gelesen wird der Wert, der gerade gilt.
        """
        if self._server_differential is not None:
            return self._server_differential
        return self._differential

    @differential.setter
    def differential(self, enabled):
        self._differential = bool(enabled)
        if self._wheels_follow_speed:
            self._drive()

    def _set(self, key, value):
        value = actuator_value(key, value)
        self._values[key] = value
        if key == "speed":
            self._wheels_follow_speed = True
            self._drive()
        elif key in ("left", "right"):
            self._wheels_follow_speed = False
            self._write_motors((getattr(self, f"motor_{key}"), value))
        else:
            getattr(self, _SERVOS[key]).setAngle(value)
            if key == "steering" and self._wheels_follow_speed:
                self._drive()

    def _drive(self):
        """Beide Motoren nach speed, mit Differenzial abhängig von steering."""
        speed = self._values["speed"]
        if self.differential:
            left, right = wheel_speeds(speed, self._values["steering"], self._geometry)
        else:
            left = right = speed
        self._values["left"], self._values["right"] = left, right
        self._write_motors((self.motor_left, left), (self.motor_right, right))

    def _write_motors(self, *speeds):
        try:
            for motor, value in speeds:
                motor.setSpeed(value)
        except Exception:
            # Nicht mit nur einem Motor oder altem Tempo weiterfahren.
            for motor in (self.motor_left, self.motor_right):
                with suppress(Exception):
                    motor.setSpeed(0)
            raise

    # --- Sensoren -----------------------------------------------------------

    @property
    def distance(self):
        """Ultraschall-Abstand in cm; 999 ohne Echo oder ohne aktuellen Messwert."""
        distance = self._measure()["ultraschall"]
        return NO_ECHO if distance is None else distance

    @property
    def image(self):
        """Kamerabild (numpy, BGR); startet die Kamera beim ersten Zugriff."""
        if self._image is None:
            self._image_time = None
            self._image = self._capture()
        return self._image

    def _measure(self, force=False):
        """Liniensensor (höchstens alle FRAME_INTERVAL Sekunden neu gelesen) und letzter Ultraschallwert.

        Der Ultraschall misst im Hintergrund (_sample_distance); fehlt ein Wert oder ist er älter
        als ULTRASONIC_MAX_AGE, ist der Abstand None und sensor_errors["ultrasonic"] gesetzt.
        """
        now = time.monotonic()
        if force or self._sensors is None or now - self._sensors_time >= FRAME_INTERVAL:
            errors = {}
            sample = self._distance_sample
            if sample is None:
                distance, error = None, "noch kein Messwert"
            else:
                distance, error, measured = sample
                if now - measured > ULTRASONIC_MAX_AGE:
                    distance, error = None, f"Messwert veraltet ({now - measured:.1f} s)"
            if error:
                errors["ultrasonic"] = error
            try:
                lines = self.line_sensor.get_line_detection_data()
            except OSError as error:
                lines = {}
                errors["grayscale"] = str(error)
            self._sensors = {"ultraschall": distance, "linien": lines}
            self._sensors_time = now
            self.sensor_errors = errors
        return self._sensors

    def _sample_distance(self):
        """Hintergrundthread: misst etwa alle ULTRASONIC_INTERVAL Sekunden, bis close()."""
        while not self._ultrasonic_stop.is_set():
            started = time.monotonic()
            try:
                distance, error = self.ultrasonic.get_distance_cm(), None
            except Exception as exc:  # Thread darf nicht sterben, sonst bliebe der Wert stehen
                distance, error = None, f"{type(exc).__name__}: {exc}"
            self._distance_sample = (distance, error, time.monotonic())
            self._distance_ready.set()
            if self._ultrasonic_stop.wait(max(0, ULTRASONIC_INTERVAL - (time.monotonic() - started))):
                break

    def _capture(self):
        if self._camera is None:
            from libcamera import Transform
            from picamera2 import Picamera2
            flip = self.config["camera"]
            camera = Picamera2(tuning=camera_tuning(Picamera2, flip.get("noir", False)))
            mode = sensor_mode(camera.sensor_modes, 30)
            camera.configure(camera.create_video_configuration(
                main={"format": "XRGB8888", "size": (640, 480)},
                raw={"size": mode["size"]} if mode else {},  # schärfer, weniger Rauschen
                controls={"FrameRate": 30},  # passend zu FRAME_INTERVAL
                transform=Transform(hflip=flip["hflip"], vflip=flip["vflip"])))
            camera.start()
            time.sleep(2)  # Sensor aufwärmen lassen
            self._camera = camera
        request = self._camera.capture_request()
        try:
            # XRGB8888 liegt als B, G, R, X vor; die ersten drei Kanäle sind OpenCVs BGR.
            image = request.make_array("main")[:, :, :3]
            self._image_time = _exposure_time(request.get_metadata())
        finally:
            request.release()
        return image

    # --- Server -------------------------------------------------------------

    def connect(self, server_ip, port=PORT):
        """Mit dem Schüler-Server verbinden; next_frame() tauscht dann Bild und Antwort aus.

        Ein erneuter Aufruf ersetzt die bisherige Verbindung.
        """
        self._disconnect()
        self._context = SerializingContext()
        self._socket = self._context.socket(zmq.PAIR)
        self._socket.setsockopt(zmq.RCVTIMEO, REPLY_TIMEOUT_MS)
        self._socket.setsockopt(zmq.SNDTIMEO, REPLY_TIMEOUT_MS)
        self._socket.setsockopt(zmq.LINGER, 0)
        self._socket.enable_heartbeat(HEARTBEAT_IVL_MS, HEARTBEAT_TIMEOUT_MS)
        self._socket.connect(f"tcp://{server_ip}:{port}")
        print(f"Verbinde mit Server {server_ip}:{port}")

    def _disconnect(self):
        if self._socket is not None:
            self._socket.close(linger=0)
            self._context.term()
        self._socket = self._context = None

    def next_frame(self):
        """Ein Durchlauf der Fahrschleife (höchstens 30 pro Sekunde).

        Liest den Liniensensor und den letzten Ultraschallwert. Mit Server: Bild + Sensordaten
        senden und nach der Antwort fahren; bleibt sie 2 s aus, hält das Fahrzeug an.
        False nach Strg+C.
        """
        if self._closed:
            return False
        try:
            # Fester Takt: Verspätungen beim Aufwachen summieren sich nicht auf. Wer mehr als
            # einen Durchlauf hinterherhängt, setzt neu auf, statt Durchläufe nachzuholen.
            if self._frame_deadline is not None:
                time.sleep(max(0.0, self._frame_deadline - time.monotonic()))
            start = time.monotonic()
            if self._frame_deadline is None or start - self._frame_deadline > FRAME_INTERVAL:
                self._frame_deadline = start
            self._frame_deadline += FRAME_INTERVAL
            self._measure(force=True)
            self._image = None
            if self._socket is not None:
                self._exchange()
        except KeyboardInterrupt:
            self.close()
            return False
        self.frame_count += 1
        return True

    def sensor_data(self):
        """Sensordaten für den Server, wie im Standard."""
        sensors = self._measure()
        sample = self._distance_sample
        data = {
            "ultraschall": sensors["ultraschall"],
            "linien": dict(sensors["linien"]),
            "actor_data": {"speed": self.speed, "steering_angle": self.steering,
                           "cam_pan_angle": self.pan, "cam_tilt_angle": self.tilt},
            "sensor_errors": dict(self.sensor_errors),
            "calibration": self._current_calibration(),
            "calibration_session": self._calibration_session,
            "timing": _timing(self._image_time, sample[2] if sample else None),
        }
        if self._calibration_error:
            data["calibration_error"] = self._calibration_error
        return data

    def _exchange(self):
        try:
            self._socket.send_img(self.image, self.sensor_data(), self.jpeg_quality)
            self._calibration_error = None  # einmal gemeldet
            reply = self._socket.recv_json()
            # Schickt ein Server mehr als eine Antwort pro Bild, gilt die neueste;
            # sonst stauen sich Antworten und das Fahrzeug führe mit alten Befehlen.
            while self._socket.poll(0):
                reply = self._socket.recv_json()
        except zmq.Again:
            if not self._server_lost:
                print("Keine Antwort vom Server, Fahrzeug hält an")
            self._server_lost = True
            reply = {}
        except ValueError as error:  # kein JSON
            print(f"Ungültige Antwort ({error}), Fahrzeug hält an")
            reply = {}
        else:
            self._server_lost = False
        self.reply = reply if isinstance(reply, dict) else {}
        if "calibration" in self.reply:
            self._apply_calibration(self.reply["calibration"])
        try:
            values = parse_reply(self.reply)
            self._server_differential = parse_differential(self.reply)
        except ValueError as error:
            print(f"{error}, Fahrzeug hält an")
            values = parse_reply({})
            self._server_differential = None
        try:
            for key in _SERVOS:
                self._set(key, values[key])
        finally:  # Ein Servofehler darf das Anhalten nicht verhindern.
            if values["left"] is None and values["right"] is None:
                self._set("speed", values["speed"])
            else:  # Server steuert die Räder selbst: kein Differenzial
                for key in ("left", "right"):
                    self._set(key, values["speed"] if values[key] is None else values[key])
                self._values["speed"] = values["speed"]

    # --- Live-Kalibrierung --------------------------------------------------

    def _calibration_devices(self):
        return {
            ("motor_left", "min_speed_to_move"): self.motor_left,
            ("motor_right", "min_speed_to_move"): self.motor_right,
            ("servo_steering", "compensate_angle"): self.servo_steering,
            ("servo_pan", "compensate_angle"): self.servo_pan,
            ("servo_tilt", "compensate_angle"): self.servo_tilt,
        }

    def _current_calibration(self):
        current = {}
        for (section, key), device in self._calibration_devices().items():
            current.setdefault(section, {})[key] = getattr(device, key)
        return current

    def calibrate(self, section, key, value):
        """Live-Kalibrierung bis Programmende, z. B. ("servo_steering", "compensate_angle", -8).

        Dauerhaft nur über car.toml (Ansible). Ungültige Werte lösen ValueError aus.
        """
        self._set_calibration(check_calibration({section: {key: value}}))

    def _apply_calibration(self, changes):
        """Vom Server: alle Werte oder keiner; ein Fehler wird einmal an den Server gemeldet."""
        try:
            checked = check_calibration(changes)
        except ValueError as error:
            self._calibration_error = str(error)
            return
        self._set_calibration(checked)

    def _set_calibration(self, checked):
        devices = self._calibration_devices()
        for section, key, value in checked:
            setattr(devices[(section, key)], key, value)  # Motoren übernehmen das sofort
        for key, servo in _SERVOS.items():  # Servos fahren die neue Mitte an
            getattr(self, servo).setAngle(self._values[key])

    # --- Ende ---------------------------------------------------------------

    def close(self):
        """Anhalten, Servos auf 0° und alles freigeben (läuft auch bei Programmende)."""
        if self._closed:
            return
        try:
            self.stop()
        except Exception as error:
            print(f"Fehler beim Anhalten: {error}")
        # Erst jetzt: Nach Strg+C mitten im Anhalten versucht es close() bei Programmende erneut.
        self._closed = True
        self._ultrasonic_stop.set()
        if self._ultrasonic_thread is not None:
            self._ultrasonic_thread.join()
        actions = [self.motor_left.close, self.motor_right.close,
                   self.ultrasonic.close, self.line_sensor.close]
        if self._camera is not None:
            actions += [self._camera.stop, self._camera.close]
        for action in (*actions, self._disconnect):
            try:
                action()
            except Exception as error:  # beim Aufräumen weitermachen
                print(f"Fehler beim Beenden: {error}")
        atexit.unregister(self.close)  # sonst bliebe das Objekt bis Programmende im Speicher

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
