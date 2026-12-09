"""Elektronisches Differenzial: Sollwerte der Hinterradmotoren passend zum Lenkwinkel.

Ohne Differenzial schieben beide Hinterräder gleich schnell und das Fahrzeug fährt
trotz Lenkeinschlag fast geradeaus (Untersteuern). Mit Differenzial dreht das
kurveninnere Rad langsamer, das äußere schneller, wie es der Kurvenradius verlangt
(Einspurmodell, bezogen auf die Mitte der Hinterachse):

    R        = L / tan(δ)
    v_innen  = v · (1 − b·tan(δ) / (2L))
    v_außen  = v · (1 + b·tan(δ) / (2L))

Grenzen: Es gibt keine Drehgeber, die Werte werden nur vorgegeben, nicht geregelt.
Die Rechnung gilt für die Sollwerte −100 … 100; Motor bildet sie auf die PWM ab.
"""
import math
from dataclasses import dataclass

from .protocol import ACTUATOR_LIMITS


@dataclass(frozen=True)
class Geometry:
    """Maße des Fahrzeugs, die das Differenzial braucht."""

    wheelbase_mm: float  # Radstand L: Mitte Vorderachse bis Mitte Hinterachse
    track_mm: float  # Spurweite hinten b: Mitte Reifen links bis Mitte Reifen rechts
    max_wheel_angle: float  # wirksamer Radeinschlag δ in Grad bei voller Lenkung (steering ±30)

    def __post_init__(self):
        if not (self.wheelbase_mm > 0 and self.track_mm > 0):
            raise ValueError("Radstand und Spurweite müssen größer als 0 sein")
        if not 0 <= self.max_wheel_angle < 90:
            raise ValueError("max_wheel_angle muss zwischen 0 und 90 Grad liegen")


# Standard für alle Fahrzeuge (PiCar-X), gemessen 2026-12; pro Fahrzeug in car.toml
# [differential] überschreibbar (config.STANDARD). max_wheel_angle ist geschätzt; genauer
# aus dem gefahrenen Wendekreis bei voller Lenkung (Durchmesser D der Spur des äußeren
# Hinterrads): δ = atan(L / (D/2 − b/2)).
GEOMETRY = Geometry(wheelbase_mm=95, track_mm=120, max_wheel_angle=40)


def wheel_speeds(speed, steering, geometry=GEOMETRY):
    """(links, rechts) für speed −100 … 100 und steering in Grad (positiv = rechts).

    speed gilt für die Mitte der Hinterachse. Müsste das äußere Rad schneller als 100
    drehen, werden beide Räder gleich stark verlangsamt: Das Verhältnis und damit der
    Kurvenradius bleiben erhalten.
    """
    max_steering = ACTUATOR_LIMITS["steering"][1]
    angle = math.radians(steering / max_steering * geometry.max_wheel_angle)
    offset = geometry.track_mm * math.tan(angle) / (2 * geometry.wheelbase_mm)
    left, right = speed * (1 + offset), speed * (1 - offset)
    scale = max(1.0, abs(left) / 100, abs(right) / 100)
    return left / scale + 0.0, right / scale + 0.0  # + 0.0: kein "-0.0" in Ausgaben
