"""Elektronisches Differenzial: Drehzahlverhältnis der Hinterräder aus Geometrie und Lenkwinkel."""
import math

import pytest

from intsys_car_v1.differential import GEOMETRY, Geometry, wheel_speeds


def test_straight_ahead_both_wheels_equal():
    assert wheel_speeds(40, 0) == (40.0, 40.0)
    assert wheel_speeds(0, 30) == (0.0, 0.0)


def test_full_right_slows_the_inner_right_wheel_by_the_geometry():
    # b = 120 mm, L = 95 mm, δ = 40° bei steering 30
    offset = 120 * math.tan(math.radians(40)) / (2 * 95)
    left, right = wheel_speeds(50, 30)
    assert left == pytest.approx(50 * (1 + offset))
    assert right == pytest.approx(50 * (1 - offset))


def test_left_turn_mirrors_right_turn_and_reverse_keeps_the_ratio():
    left, right = wheel_speeds(40, 15)
    assert wheel_speeds(40, -15) == pytest.approx((right, left))
    assert wheel_speeds(-40, 15) == pytest.approx((-left, -right))


def test_outer_wheel_is_limited_to_100_without_changing_the_radius():
    left, right = wheel_speeds(100, 30)
    assert left == pytest.approx(100)
    assert right / left == pytest.approx(wheel_speeds(20, 30)[1] / wheel_speeds(20, 30)[0])
    left, right = wheel_speeds(-100, -30)
    assert right == pytest.approx(-100) and -100 < left < 0


def test_geometry_is_validated():
    assert GEOMETRY.max_wheel_angle == 40
    with pytest.raises(ValueError):
        Geometry(wheelbase_mm=0, track_mm=120, max_wheel_angle=40)
    with pytest.raises(ValueError):
        Geometry(wheelbase_mm=95, track_mm=120, max_wheel_angle=90)
    assert wheel_speeds(40, 30, Geometry(95, 120, 0)) == (40.0, 40.0)
