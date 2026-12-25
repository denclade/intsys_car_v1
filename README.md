# intsys car v1

This repository contains code run on our intsys cars (v1). It's primarily code to control the motors, servos and sensors.

## Fahrzeug-Konfiguration

Pins und Kalibrierung eines Autos stehen in `/etc/intsys/car.toml` (zentral per Ansible
gepflegt, anderer Pfad über `INTSYS_CAR_CONFIG`). Die Abschnitte passen direkt zu den
Konstruktoren:

```python
from gpiozero.pins.lgpio import LGPIOFactory
from intsys_car_v1 import load_car_config, Motor, Servo, HC_SR04, AnalogGrayscale

car = load_car_config()
factory = LGPIOFactory()
motor_links = Motor(factory=factory, **car["motor_left"])
lenkung = Servo("Lenkung", **car["servo_steering"])
ultraschall = HC_SR04(factory=factory, **car["ultrasonic"])
linie = AnalogGrayscale(**car["line_sensor"])
```

Fehlt die Datei, gilt der Standard (`CAR_CONFIG_STANDARD`). Unbekannte Schlüssel oder
falsche Typen lösen `ValueError` aus.

## Fahrzeug und Schüler-Server: `Car` und `CarServer`

Beide Seiten werden gleich bedient: Steuerwerte sind Eigenschaften, die Fahrschleife ist
`while car.next_frame():`. Port (5555), Takt, Sicherheitsstopp und Protokoll stecken in
den Klassen.

| Eigenschaft | Bedeutung |
|---|---|
| `speed`, `left`, `right` | Motoren −100 … 100 (`speed` setzt beide, mit Differenzial) |
| `steering`, `pan`, `tilt` | Lenkung −30 … 30°, Kamera schwenken −90 … 90°, neigen −65 … 40° |
| `distance` | Ultraschall in cm, 999 ohne Echo |
| `line_left`, `line_center`, `line_right` | Linie erkannt (`*_value`: Rohwert) |
| `frame_count`, `image` | Durchläufe/Bilder, Kamerabild (numpy, BGR) |

Werte außerhalb des Bereichs werden begrenzt, Nicht-Zahlen lösen `ValueError` aus.
`car.stop()` setzt alles auf 0, `car.calibrate("servo_steering", "compensate_angle", -8)`
kalibriert live (Fahrzeug: sofort bis Programmende; Server: mit der nächsten Antwort).

**Fahrzeug** (Hardware aus `car.toml`; `car.motor_left`, `car.servo_steering` usw. bleiben
erreichbar, aber nicht zusätzlich eigene `Motor`-Objekte für dieselben Pins anlegen):

```python
from intsys_car_v1 import Car

car = Car()
car.connect("192.168.0.10")   # optional: Schüler-Server
while car.next_frame():       # max. 30/s; mit Server: Bild + Sensordaten senden, Antwort fahren
    if car.distance < 15:
        car.speed = 0         # eigene Regeln nach der Server-Antwort
```

Ohne Antwort hält das Fahrzeug nach 2 s an. Programmende stoppt die Motoren
und stellt die Servos auf 0°, auch bei Strg+C, `kill` (SIGTERM) und getrennter SSH-Verbindung
(SIGHUP). Nur `kill -9` und ein Absturz des Interpreters lassen sich nicht abfangen.

**Elektronisches Differenzial** (Standard: an): Bei Lenkeinschlag verteilt `speed` die
Geschwindigkeit so auf die Hinterräder, wie es der Kurvenradius verlangt. Das kurveninnere Rad
dreht langsamer, das äußere schneller, damit die Hinterachse das Fahrzeug nicht geradeaus
schiebt. `speed` gilt für die Mitte der Hinterachse. Müsste das äußere Rad schneller als 100
drehen, werden beide gleich stark verlangsamt, der Radius bleibt. Ein neuer `steering`-Wert
gilt sofort. Selbst gesetzte `left`/`right` (auch vom Server) gelten unverändert.
Abschalten mit `Car(differential=False)` oder `car.differential = False`; ohne Parameter gilt
`car.toml`. Ein Server schaltet es mit `CarServer.differential = True/False` (im Protokoll
`"differential": true/false`) für seine Antworten um, auch bei SPARK-E; ohne diesen Wert gilt
wieder die Einstellung des Fahrzeugs.

Einstellungen in `car.toml` (Standard: `intsys_car_v1.differential.GEOMETRY`), pro Fahrzeug
überschreibbar:

```toml
[differential]
enabled = true          # Standard für Car(); Car(differential=…) hat Vorrang
wheelbase_mm = 95       # Radstand
track_mm = 120          # Spurweite hinten, Mitte Reifen zu Mitte Reifen
max_wheel_angle = 40    # wirksamer Radeinschlag in Grad bei steering ±30 (linear dazwischen)
```

Ungültige Geometrie (Maße ≤ 0, Winkel außerhalb 0 … < 90) lässt `Car()` mit `ValueError`
abbrechen, bevor Pins belegt werden. Den Radeinschlag genauer bestimmen: mit voller Lenkung
langsam im Kreis fahren, den Durchmesser D der Spur des äußeren Hinterrads messen, dann
δ = atan(L / (D/2 − b/2)). Es gibt keine Drehgeber; das Differenzial gibt die Werte nur vor.

**Schüler-Server** (`pip install "intsys_car_v1[server]"` für pygame):

```python
from intsys_car_v1 import CarServer

car = CarServer()             # Port 5555, Kamerafenster
while car.next_frame():       # wartet auf das nächste Bild; q oder Fenster schließen beendet
    car.drive_manually()      # WASD im Fenster oder Xbox-/Steam-Controller
    if car.distance < 20 and car.speed > 0:
        car.speed = 0
```

- Gesetzte Werte bleiben stehen und gehen mit jeder Antwort mit; nie gesetzte Werte werden
  nicht gesendet (das Fahrzeug nimmt 0).
- `drive_manually()`: W/S vor/zurück mit 100, A/D lenken 30°, loslassen = 0, wie im
  Dashboard von intsys-car-v1-server. Gedrückte Tasten haben Vorrang vor dem Controller.
- `key_pressed("space")`, `controller` (Rohdaten), `message` (Sensordaten des Fahrzeugs).
- `calibrate("servo_steering", "compensate_angle", -8)`: Live-Kalibrierung, einmal gesendet.
- `differential = True/False`: elektronisches Differenzial auf dem Fahrzeug an/aus, geht mit
  jeder Antwort mit; `None` (Standard) sendet nichts, dann gilt `car.toml` des Fahrzeugs.
- Neben dem Kamerabild zeigt eine Spalte die aktuellen Werte (nur Anzeige): Verbindung (fps,
  Bildalter, Rechenzeit bis zur Antwort), Ultraschall, Liniensensor (erkannt + Rohwert),
  Aktoren gesendet vs. vom Fahrzeug gemeldet (Abweichung gelb), Kalibrierung und
  `sensor_errors`. Abschalten mit `CarServer(show_info=False)`. Schriften: Inter und
  JetBrains Mono (SIL OFL 1.1, liegen mit Lizenz in `fonts/`).
- Das Kamerafenster ist in der Größe veränderbar: Die Spalte bleibt rechts mit fester Breite,
  das Bild füllt den Rest seitenrichtig (schwarze Balken). `Strg +` / `Strg −` ändern die
  Schriftgröße der Spalte (80 … 200 %), `Strg 0` setzt sie zurück. Ist das Bild größer als der
  Bildschirm, öffnet sich das Fenster passend verkleinert.

Auf beiden Seiten wertet `car.brightness("left")` (0 … 255; `"center"`, `"right"`, `"all"`)
und `car.color_share("red")` (% der Pixel; `"orange"`, `"yellow"`, `"green"`, `"blue"`) das
Kamerabild aus; `car.save_image("bilder")` speichert es als `bild_<Nummer>.jpg`.

`intsys_car_v1.protocol` enthält die Regeln ohne Hardware (`parse_reply`,
`check_calibration`, Grenzen); `Car` und SPARK-E werten Antworten gleich aus.

## Änderungen in 0.0.8

- Neu: `Car`, `CarServer`, `intsys_car_v1.protocol` und `intsys_car_v1.vision` (siehe oben). Extra `[server]`
  installiert pygame für Fenster, Tastatur und Controller.

## Änderungen in 0.0.7

- `Motor.min_speed_to_move` ist eine öffentliche Eigenschaft (0 … < 100) und wirkt bei
  laufendem Motor sofort. Damit lässt sich live kalibrieren, wie mit
  `Servo.compensate_angle`.

## Änderungen in 0.0.6

- `Motor`: Rückwärts wird mit `min_speed_to_move` gleich skaliert wie vorwärts (vorher
  maximal 50 % und Stillstand zwischen 0 und −33). Richtung wird vor der Leistung
  gesetzt. Neu: `close()`.
- `Servo`: `min_angle`/`max_angle` begrenzen den gewünschten Winkel vor
  `compensate_angle`, also symmetrisch um die kalibrierte Mitte; danach Begrenzung auf
  ±90°. Kein `print` mehr, numpy-Zahlen erlaubt.
- I2C: Bus-Sperre für alle Zugriffe; nach fünf Fehlversuchen `OSError` statt still
  `False`. Adresssuche ohne `i2cdetect`, einmal pro Prozess. Ein Logger pro Klasse.
- `AnalogGrayscale`: findet die Controller-Adresse wie die PWM, misst als eine gesperrte
  Transaktion mit Wiederholung, akzeptiert `"A0"`…`"A7"`, warnt bei Kanälen, die kein
  ADC-Eingang sind. Neu: `close()`.
- `HC_SR04`: Zeitlimit 40 ms beim Warten auf Beginn und Ende des Echos (vorher ohne
  Limit bzw. abhängig von der CPU), `perf_counter` statt `time.time`. `factory` ist
  optional und wird erst im Konstruktor erzeugt; `import intsys_car_v1` öffnet keinen
  GPIO-Chip mehr. Neu: `temperature_c`, `close()`.
- `load_car_config()` / `CAR_CONFIG_STANDARD` für `/etc/intsys/car.toml`.
- Paket: Python ≥ 3.11, `opencv-python-headless` statt `opencv-python`, `gpiozero` als
  Abhängigkeit. `lgpio` und `picamera2` kommen aus Raspberry Pi OS.

## Entwicklungsumgebung

```bash
mise trust          # einmalig: mise.toml freigeben
mise install        # installiert uv
mise run dev        # Paket editierbar + Test-Extras in .venv installieren
```

mise legt beim Betreten des Ordners `.venv` (Python 3.11 wie auf den Autos, von uv
bereitgestellt) an und aktiviert sie automatisch – `python` und `pytest` kommen dann
aus `.venv`. Voraussetzung: mise ist in der Shell aktiviert (`mise activate`).

## Tests

```bash
mise run check       # Lint und Tests; einzeln: mise run lint, mise run test
# ohne mise:
pip install -e '.[test]' && python -m pytest
```

Laufen ohne Raspberry Pi (I2C-Attrappe, gpiozero `MockFactory`).

## Build & Upload (PyPI)

Voraussetzung: Entwicklungsumgebung wie oben eingerichtet (uv kommt über mise).

### API-Tokens

Die Tokens gehören **ausschließlich** in die Datei `.env` im Wurzelverzeichnis dieses
Repos. Sie ist git-ignoriert; eingecheckt wird nur die Vorlage `.env.template`.

```bash
cp .env.template .env
```

Dann in `.env` eintragen:

| Variable         | Für                     | Token erstellen                                   |
| ---------------- | ----------------------- | ------------------------------------------------- |
| `PYPI_TOKEN`     | `mise run publish`      | https://pypi.org/manage/account/token/            |
| `TESTPYPI_TOKEN` | `mise run publish:test` | https://test.pypi.org/manage/account/token/       |

Tokens beginnen mit `pypi-…`. TestPyPI ist ein eigener Dienst mit eigenem Account und
eigenem Token. Am besten das Token auf das Projekt `intsys_car_v1` beschränken.
mise lädt `.env` automatisch und blendet die Werte in seinen Ausgaben aus.

### Ablauf

1. Version setzen, testen, committen und taggen (eine Version lässt sich nur einmal
   hochladen):
   ```bash
   mise run release:prepare patch   # oder minor, major, X.Y.Z; --dry-run zeigt nur Version und Commits
   ```
2. Den ausgegebenen Push ausführen. Der Tag `v<version>` startet
   [`.forgejo/workflows/release.yml`](.forgejo/workflows/release.yml) (Runner-Label
   `docker`): Tests, Build und Forgejo-Release mit Wheel, Quellpaket und `SHA256SUMS`.
   Auf PyPI lädt der Workflow nichts hoch.
3. Erst auf TestPyPI, dann ausprobieren:
   ```bash
   mise run publish:test
   pip install -i https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ intsys_car_v1
   ```
4. Auf PyPI:
   ```bash
   mise run publish
   ```

`publish` und `publish:test` bauen vorher immer frisch (`clean` → `build`). Alle Tasks:
`mise tasks`.

Die Fahrschleife hat einen Zieltakt von 30 Hz; die Kamera wird mit 640 × 480
und 30 FPS konfiguriert (OV5647 unterstützt diesen Modus). Bei Serverbetrieb
begrenzen auch Bildverarbeitung und Antwortzeit den tatsächlich erreichten Takt.
Der Liniensensor wird pro Durchlauf gelesen. Ultraschall misst unabhängig
in einem Hintergrundthread mit mindestens 70 ms zwischen Messstarts; verwendet
wird der letzte abgeschlossene Messwert. `Car()` wartet beim Start kurz auf die
erste Messung. Ist ein Messwert älter als 0,5 s (oder fehlt er), gilt der Abstand
als unbekannt: `None` im Protokoll, `999` über `car.distance`, Grund in
`car.sensor_errors["ultrasonic"]`.

Jedes Bild trägt ab 0.0.10 `timing` für Latenzanzeigen (wie der SPARK-E-Agent):
`sent` (Sendezeit, Unix-Sekunden), `image_age` (Belichtungsbeginn bis Senden) und
`ultrasonic_age` (Ende der Messung bis Senden), beide in Sekunden auf dem Fahrzeug
gemessen; unbekannt ist `None`.

Verbindung (ab 0.0.10): `Car` und `CarServer` setzen einen ZeroMQ-Heartbeat (1 s,
Zeitlimit 3 s). Ein ohne Abmeldung verschwundenes Fahrzeug blockiert den
`zmq.PAIR`-Port des Servers dann nur einige Sekunden statt bis zum Neustart.
Liegen beim Fahrzeug mehrere Antworten bereit, nimmt `Car` die neueste.
`Car(jpeg_quality=90)` legt die JPEG-Qualität der gesendeten Bilder fest
(kleiner = weniger WLAN-Last).

Kamera ohne IR-Filter (NoIR-Modul, wirksam ab 0.0.12; 0.0.11 kennt den Schlüssel, aber
libcamera ignorierte das Tuning): in `car.toml` `[camera] noir = true`.
`Car` lädt dann die Tuning-Datei `<sensor>_noir.json` (z. B. `ov5647_noir.json`), sonst
hat das Bild einen grün/magenta Farbstich. Der Sensor kann den fehlenden Filter nicht
selbst melden. Für eigene Picamera2-Skripte: `Picamera2(tuning=camera_tuning(Picamera2,
config["camera"]["noir"]))` mit `from intsys_car_v1.car import camera_tuning`.

Sensor-Modus (ab 0.0.11): `Car` nimmt den größten Modus mit vollem Bildwinkel, der
30 FPS schafft (OV5647: 1296 × 972), und lässt den ISP auf 640 × 480 verkleinern.
Das ist deutlich schärfer und rauscht weniger als der kleinste Modus, den libcamera
sonst wählt. Für eigene Skripte: `sensor_mode(camera.sensor_modes, fps)` aus
`intsys_car_v1.car`, Ergebnis als `raw={"size": mode["size"]}`.

## Controller (Xbox und Steam)

`CarServer.controller`, `drive_manually()`, das Server-Dashboard und die Blockly-Blöcke
verwenden `intsys_car_v1.controller.Gamepad`. Trigger rechts fährt vorwärts, links rückwärts;
der linke Stick lenkt, der rechte bewegt die Kamera. An- und Abstecken wird erkannt;
ohne Gerät werden neutrale Werte gesendet. `XboxController` bleibt als kompatibler Alias erhalten.

- `pip install "intsys_car_v1[server]"`: pygame mit standardisiertem SDL-2-GameController-Mapping,
  etwa für Xbox und Steam Virtual Gamepad über Steam Input.
- `pip install "intsys_car_v1[server,controller]"` und einmal
  `python -m intsys_car_v1.controller --sdl3 --once`: SDL 3 über PySDL3 für Steam Controller
  ohne Steam. Für neue Steam Controller wird eine aktuelle SDL 3 empfohlen
  (mindestens 3.4.10, abhängig von Firmware und Betriebssystem). Alternativ SDL 3 als Systembibliothek installieren.

`auto` bevorzugt SDL 3 und fällt bei fehlender Bibliothek auf pygame zurück.
`INTSYS_CONTROLLER=pygame` bzw. `sdl3` erzwingt das Backend;
`INTSYS_SDL3_LIBRARY` setzt einen eigenen Bibliothekspfad. Downloads erfolgen nur beim
expliziten Aufruf von `--sdl3`. Live-Test: `python -m intsys_car_v1.controller`.

Eigene Anwendungen erstellen, lesen und schließen `Gamepad` im Hauptthread (`close()`). Wenn sie ein pygame-Modul an den
Konstruktor übergeben, verarbeiten sie dessen Ereignisse selbst vor `read()`.

SDL 3 bleibt als Geräteadapter isoliert; pygame stellt weiterhin Kamerafenster und
Tastatur bereit. Die Gamepad-API vermeidet gerätespezifische Achsenlisten. Nur der alte
Xbox-360-Fallback unter Linux verwendet rohe Achsen; unbekannte Layouts liefern neutrale
Werte und brauchen ein SDL-Mapping.

Backend-Wahl und Thread-Regeln: [SDL Gamepad-API](https://wiki.libsdl.org/SDL3/CategoryGamepad),
[SDL-Initialisierung](https://wiki.libsdl.org/SDL3/SDL_InitSubSystem),
[aktuelle SDL-Releases](https://github.com/libsdl-org/SDL/releases).
