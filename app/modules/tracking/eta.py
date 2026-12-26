"""Transparent ETA: straight-line (Haversine) distance at an assumed city speed, plus a
pickup buffer. It is an estimate, labelled as such; road distance is typically 1.2-1.4x
longer and traffic is ignored."""

import math
from dataclasses import asdict, dataclass
from typing import Any

EARTH_RADIUS_KM = 6371.0
AVG_SPEED_KMH = 20.0
PICKUP_BUFFER_MIN = 2.0
METHOD = "straight_line_estimate"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


@dataclass(frozen=True, slots=True)
class Eta:
    eta_minutes: int | None
    method: str
    remaining_km: float | None
    stale_location: bool
    reason: str | None = None  # why there is no number, when eta_minutes is None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def estimate(
    *,
    status: str,
    rider: tuple[float, float] | None,
    rider_fresh: bool,
    restaurant: tuple[float, float],
    drop: tuple[float, float],
) -> Eta:
    if status == "DELIVERED":
        return Eta(0, METHOD, 0.0, False)
    if status == "CANCELLED":
        return Eta(None, METHOD, None, False, "order_cancelled")
    if rider is None:
        # Without a rider there is no honest delivery time to give.
        return Eta(None, METHOD, None, False, "no_rider_assigned")

    if status == "PICKED_UP":
        km = haversine_km(*rider, *drop)
        minutes = km / AVG_SPEED_KMH * 60
    else:  # assigned, heading to the restaurant
        km = haversine_km(*rider, *restaurant) + haversine_km(*restaurant, *drop)
        minutes = km / AVG_SPEED_KMH * 60 + PICKUP_BUFFER_MIN
    return Eta(max(1, math.ceil(minutes)), METHOD, round(km, 2), not rider_fresh)
