import pytest

from app.modules.tracking.eta import estimate, haversine_km

BLR = (12.9716, 77.5946)


def test_haversine_known_distance():
    # Bengaluru MG Road -> Koramangala is ~5 km in a straight line
    assert haversine_km(12.9756, 77.6066, 12.9352, 77.6245) == pytest.approx(4.9, abs=0.2)
    assert haversine_km(*BLR, *BLR) == 0


def test_no_rider_gives_no_number():
    eta = estimate(status="READY", rider=None, rider_fresh=False, restaurant=BLR, drop=BLR)
    assert eta.eta_minutes is None and eta.reason == "no_rider_assigned"


def test_before_pickup_includes_restaurant_leg_and_buffer():
    rider = (12.9716 + 2 / 111.32, 77.5946)  # 2 km from restaurant
    drop = (12.9716 - 3 / 111.32, 77.5946)  # 3 km the other way
    eta = estimate(status="READY", rider=rider, rider_fresh=True, restaurant=BLR, drop=drop)
    # 5 km at 20 km/h = 15 min, + 2 min pickup buffer
    assert eta.eta_minutes == 17
    assert eta.remaining_km == pytest.approx(5, abs=0.05)
    assert eta.method == "straight_line_estimate"


def test_after_pickup_only_remaining_leg():
    rider = (12.9716 - 1 / 111.32, 77.5946)
    drop = (12.9716 - 3 / 111.32, 77.5946)
    eta = estimate(status="PICKED_UP", rider=rider, rider_fresh=True, restaurant=BLR, drop=drop)
    assert eta.eta_minutes == 6  # 2 km at 20 km/h


def test_eta_never_zero_until_delivered_and_flags_stale():
    eta = estimate(status="PICKED_UP", rider=BLR, rider_fresh=False, restaurant=BLR, drop=BLR)
    assert eta.eta_minutes == 1 and eta.stale_location
    done = estimate(status="DELIVERED", rider=None, rider_fresh=False, restaurant=BLR, drop=BLR)
    assert done.eta_minutes == 0
