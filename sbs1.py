"""SBS1 parse, fence math, and per-ICAO fused state."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


ACCEPTED_MSG_TYPES = frozenset({1, 2, 3, 4, 5, 6, 8})
_EARTH_RADIUS_KM = 6371.0


@dataclass
class Sbs1Update:
    msg_type: int
    icao: str
    callsign: str | None = None
    altitude_ft: int | None = None
    gs_kt: float | None = None
    track_deg: float | None = None
    lat: float | None = None
    lon: float | None = None
    vrate_fpm: float | None = None
    squawk: str | None = None
    on_ground: bool | None = None


@dataclass
class AircraftState:
    icao: str
    callsign: str | None = None
    lat: float | None = None
    lon: float | None = None
    altitude_ft: int | None = None
    gs_kt: float | None = None
    track_deg: float | None = None
    vrate_fpm: float | None = None
    squawk: str | None = None
    on_ground: bool | None = None
    last_seen: float = 0.0
    in_fence_streak: int = 0
    last_dist_km: float | None = None


def _optional_int(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _optional_float(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _optional_text(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None
    return text


def parse_sbs1_line(line: str) -> Sbs1Update | None:
    text = line.strip()
    if not text:
        return None
    parts = text.split(",")
    if len(parts) < 5 or parts[0] != "MSG":
        return None
    try:
        msg_type = int(parts[1])
    except ValueError:
        return None
    if msg_type not in ACCEPTED_MSG_TYPES:
        return None
    icao = parts[4].strip().upper()
    if not icao:
        return None
    while len(parts) < 22:
        parts.append("")

    callsign = _optional_text(parts[10])
    altitude_ft = _optional_int(parts[11])
    gs_kt = _optional_float(parts[12])
    track_deg = _optional_float(parts[13])
    lat = _optional_float(parts[14])
    lon = _optional_float(parts[15])
    vrate_fpm = _optional_float(parts[16])
    squawk = _optional_text(parts[17])
    ground_flag = _optional_int(parts[21])
    on_ground: bool | None
    if ground_flag == 1:
        on_ground = True
    elif ground_flag == 0:
        on_ground = False
    else:
        on_ground = None

    if msg_type in (2, 3) and (lat is None or lon is None):
        return None
    if msg_type == 2:
        on_ground = True

    return Sbs1Update(
        msg_type=msg_type,
        icao=icao,
        callsign=callsign,
        altitude_ft=altitude_ft,
        gs_kt=gs_kt,
        track_deg=track_deg,
        lat=lat,
        lon=lon,
        vrate_fpm=vrate_fpm,
        squawk=squawk,
        on_ground=on_ground,
    )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rlat1, rlon1, rlat2, rlon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    )
    return _EARTH_RADIUS_KM * 2 * math.asin(math.sqrt(a))


def in_geofence(
    lat: float,
    lon: float,
    center_lat: float,
    center_lon: float,
    radius_km: float,
) -> bool:
    return haversine_km(lat, lon, center_lat, center_lon) <= radius_km


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rlat1, rlon1, rlat2, rlon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlon = rlon2 - rlon1
    x = math.sin(dlon) * math.cos(rlat2)
    y = math.cos(rlat1) * math.sin(rlat2) - math.sin(rlat1) * math.cos(rlat2) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def angle_diff_deg(a: float, b: float) -> float:
    delta = abs(a - b) % 360.0
    return min(delta, 360.0 - delta)


def is_approaching(
    lat: float,
    lon: float,
    center_lat: float,
    center_lon: float,
    prev_dist_km: float | None,
    track_deg: float | None,
    heading_window_deg: float = 90.0,
) -> bool:
    dist = haversine_km(lat, lon, center_lat, center_lon)
    decreasing = prev_dist_km is not None and dist < prev_dist_km
    bearing = bearing_deg(lat, lon, center_lat, center_lon)
    track_ok = (
        track_deg is not None and angle_diff_deg(track_deg, bearing) <= heading_window_deg
    )
    return decreasing or track_ok


def apply_update(state: AircraftState, update: Sbs1Update | None, now: float) -> AircraftState:
    if update is None:
        return state
    state.icao = update.icao
    state.last_seen = now
    msg_type = update.msg_type
    if msg_type == 1:
        if update.callsign is not None:
            state.callsign = update.callsign
    elif msg_type == 2:
        if update.lat is not None:
            state.lat = update.lat
        if update.lon is not None:
            state.lon = update.lon
        state.on_ground = True
        if update.altitude_ft is not None:
            state.altitude_ft = update.altitude_ft
    elif msg_type == 3:
        if update.lat is not None:
            state.lat = update.lat
        if update.lon is not None:
            state.lon = update.lon
        if update.altitude_ft is not None:
            state.altitude_ft = update.altitude_ft
        if update.callsign is not None:
            state.callsign = update.callsign
        if update.on_ground is not None:
            state.on_ground = update.on_ground
    elif msg_type == 4:
        if update.gs_kt is not None:
            state.gs_kt = update.gs_kt
        if update.track_deg is not None:
            state.track_deg = update.track_deg
        if update.vrate_fpm is not None:
            state.vrate_fpm = update.vrate_fpm
    elif msg_type == 5:
        if update.altitude_ft is not None:
            state.altitude_ft = update.altitude_ft
    elif msg_type == 6:
        if update.squawk is not None:
            state.squawk = update.squawk
    elif msg_type == 8:
        pass
    else:
        raise ValueError(f"unhandled MSG type: {msg_type}")
    return state


def update_from_readsb(state: AircraftState, aircraft: dict[str, Any], now: float) -> AircraftState:
    hex_id = str(aircraft.get("hex") or "").strip().upper()
    if hex_id:
        state.icao = hex_id
    flight = str(aircraft.get("flight") or "").strip()
    if flight:
        state.callsign = flight
    lat = aircraft.get("lat")
    lon = aircraft.get("lon")
    if lat is not None and lon is not None:
        try:
            state.lat = float(lat)
            state.lon = float(lon)
        except (TypeError, ValueError):
            pass
    alt = aircraft.get("alt_baro", aircraft.get("alt_geom"))
    if alt == "ground":
        state.on_ground = True
    elif alt is not None:
        try:
            state.altitude_ft = int(float(alt))
        except (TypeError, ValueError):
            pass
    gs = aircraft.get("gs")
    if gs is not None:
        try:
            state.gs_kt = float(gs)
        except (TypeError, ValueError):
            pass
    track = aircraft.get("track")
    if track is not None:
        try:
            state.track_deg = float(track)
        except (TypeError, ValueError):
            pass
    rate = aircraft.get("baro_rate", aircraft.get("geom_rate"))
    if rate is not None:
        try:
            state.vrate_fpm = float(rate)
        except (TypeError, ValueError):
            pass
    squawk = aircraft.get("squawk")
    if squawk:
        state.squawk = str(squawk).strip()
    state.last_seen = now
    return state
