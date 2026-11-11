"""Rider delivery fee from the customer's pinned location.

Distance = straight line (haversine) from the pick-up point x a road factor (default 1.3),
an estimate of road distance that needs no paid maps API. The fee is the first band the
distance fits in; beyond the last band the rider doesn't go there (returns None).
"""

import math

EARTH_RADIUS_KM = 6371.0


def straight_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def fee_for(road_km: float, bands: list[tuple[float, int]]) -> int | None:
    """bands: (up_to_km, price_kes), ascending. None = outside the delivery area."""
    for up_to, price in sorted(bands):
        if road_km <= up_to:
            return price
    return None


def valid_coordinates(lat, lng) -> bool:
    try:
        return -90 <= float(lat) <= 90 and -180 <= float(lng) <= 180
    except (TypeError, ValueError):
        return False
