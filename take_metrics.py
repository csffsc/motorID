"""Pure closest-point metrics for stored SBS lines."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from pass_tracker import haversine_km


@dataclass(frozen=True)
class ClosestMetrics:
    distance_km: float
    altitude_ft: float


def _finite(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def point_metrics(
    parsed: dict,
    center_lat: float,
    center_lon: float,
) -> ClosestMetrics | None:
    payload = parsed if isinstance(parsed, dict) else {}
    lat = _finite(payload.get("lat"))
    lon = _finite(payload.get("lon"))
    altitude = _finite(payload.get("altitude"))
    if lat is None or lon is None or altitude is None:
        return None
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return None
    return ClosestMetrics(
        haversine_km(center_lat, center_lon, lat, lon),
        altitude,
    )


def closest_metrics(
    lines: Iterable[dict],
    center_lat: float,
    center_lon: float,
) -> ClosestMetrics | None:
    closest = None
    for line in lines:
        candidate = point_metrics(
            (line or {}).get("parsed"),
            center_lat,
            center_lon,
        )
        if candidate is None:
            continue
        if closest is None or candidate.distance_km < closest.distance_km:
            closest = candidate
    return closest
