"""Geometry and SBS aggregates for one take."""

import json
import math
import re
import statistics
from datetime import datetime, timedelta, timezone

from motorid_features.constants import (
    AUDIO_COLUMNS,
    FT_TO_KM,
    LABEL_COLUMNS,
    MIC_LAT,
    MIC_LON,
    SBS_AGG_STATS,
    SBS_NUMERIC_FIELDS,
    SNAPSHOT_KEYS,
)

_FILENAME_TIMES = re.compile(r"_(\d{8})_(\d{6})_to_(\d{8})_(\d{6})")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    p1, l1, p2, l2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = p2 - p1
    dlon = l2 - l1
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, l1, p2, l2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlon = l2 - l1
    y = math.sin(dlon) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dlon)
    return math.degrees(math.atan2(y, x)) % 360.0


def wrap180(degrees: float) -> float:
    return (degrees + 180.0) % 360.0 - 180.0


def slant_km(ground_km: float, alt_ft: float) -> float:
    alt_km = alt_ft * FT_TO_KM
    return math.sqrt(ground_km * ground_km + alt_km * alt_km)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_filename_start(wav_path: str | None) -> datetime | None:
    if not wav_path:
        return None
    match = _FILENAME_TIMES.search(wav_path)
    if match is None:
        return None
    naive = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    return naive.replace(tzinfo=timezone.utc)


def filename_raw_delta_s(started_at: str | None, wav_path: str | None) -> float | None:
    started = parse_time(started_at)
    named = parse_filename_start(wav_path)
    if started is None or named is None:
        return None
    return (named - started).total_seconds()


def estimate_clock_offset_s(raw_deltas: list[float]) -> float | None:
    """Nearest hour to the smallest filename-versus-started_at gap.

    Queued takes inflate the gap. The earliest recording is the one that
    started with the recorder free, so its gap is the clock offset.
    """
    if not raw_deltas:
        return None
    return float(((min(raw_deltas) + 1800.0) // 3600.0) * 3600.0)


def queue_delay_s(raw_delta: float | None, clock_offset_s: float | None) -> float | None:
    if raw_delta is None or clock_offset_s is None:
        return None
    return raw_delta - clock_offset_s


def to_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return None
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def _nearest(samples: list[tuple[datetime, float]], when: datetime | None) -> float | None:
    if when is None or not samples:
        return None
    best_value = samples[0][1]
    best_gap = abs((samples[0][0] - when).total_seconds())
    for instant, value in samples[1:]:
        gap = abs((instant - when).total_seconds())
        if gap < best_gap:
            best_gap = gap
            best_value = value
    return best_value


def snapshot_key_order(payloads: list[dict]) -> list[str]:
    seen = set(SNAPSHOT_KEYS)
    extra: set[str] = set()
    for payload in payloads:
        for key in payload:
            if key not in seen and _IDENT_RE.match(str(key)):
                extra.add(str(key))
    return list(SNAPSHOT_KEYS) + sorted(extra)


def numeric_field_order(parsed_rows: list[dict]) -> list[str]:
    seen = set(SBS_NUMERIC_FIELDS)
    extra: set[str] = set()
    skip = {"callsign", "addr_non_icao", "msg_type", "icao24"}
    for parsed in parsed_rows:
        for key, value in parsed.items():
            if key in seen or key in skip:
                continue
            if not _IDENT_RE.match(str(key)):
                continue
            if to_float(value) is not None:
                extra.add(str(key))
    return list(SBS_NUMERIC_FIELDS) + sorted(extra)


def _jsonish(value: object) -> object:
    if isinstance(value, (list, dict)):
        return json.dumps(value, separators=(",", ":"))
    return value


def empty_audio() -> dict[str, None]:
    return {name: None for name in AUDIO_COLUMNS}


def empty_labels() -> dict[str, object]:
    blank: dict[str, object] = {name: None for name in LABEL_COLUMNS}
    blank["label_resolved"] = 0
    return blank


def aggregate_numeric(
    samples: list[tuple[datetime, float]],
    cpa_time: datetime | None,
) -> dict[str, float | int | None]:
    values = [value for _, value in samples]
    ordered = sorted(samples, key=lambda item: item[0])
    return {
        "count": len(values),
        "first": ordered[0][1] if ordered else None,
        "last": ordered[-1][1] if ordered else None,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "median": _median(values),
        "at_cpa": _nearest(samples, cpa_time),
    }


def position_series(
    lines: list[dict],
) -> list[tuple[datetime, float]]:
    """Slant range at each position fix, using the nearest altitude."""
    altitudes: list[tuple[datetime, float]] = []
    positions: list[tuple[datetime, float, float, float | None]] = []
    for line in lines:
        parsed = line["parsed"]
        instant = line["recv_at"]
        if instant is None or parsed is None:
            continue
        altitude = to_float(parsed.get("altitude"))
        if altitude is not None:
            altitudes.append((instant, altitude))
        lat = to_float(parsed.get("lat"))
        lon = to_float(parsed.get("lon"))
        if lat is None or lon is None:
            continue
        positions.append((instant, lat, lon, altitude))
    series: list[tuple[datetime, float]] = []
    for instant, lat, lon, altitude in positions:
        alt = altitude if altitude is not None else _nearest(altitudes, instant)
        if alt is None:
            continue
        ground = haversine_km(MIC_LAT, MIC_LON, lat, lon)
        series.append((instant, slant_km(ground, alt)))
    series.sort(key=lambda item: item[0])
    return series


def build_row(
    take: dict,
    lines: list[dict],
    snapshot: dict | None,
    derived: dict | None,
    review: dict | None,
    clock_offset: float | None,
    numeric_fields: list[str],
    snapshot_keys: list[str],
) -> dict:
    row: dict[str, object] = {
        "take_id": take["id"],
        "started_at": take["started_at"],
        "icao24": take["icao24"],
        "wav_path": take["wav_path"],
        "wav_resolved": 0,
        "fence_radius_km": take["fence_radius_km"],
        "altitude_breach_ft": take["altitude_breach_ft"],
        "audio_fs": take["audio_fs"],
        "audio_duration_s": take["audio_duration_s"],
        "audio_device": take["audio_device"],
        "audio_mean": take["audio_mean"],
        "audio_range": take["audio_range"],
    }

    raw_delta = filename_raw_delta_s(take["started_at"], take["wav_path"])
    row["filename_raw_delta_s"] = raw_delta
    row["filename_clock_offset_s"] = clock_offset if raw_delta is not None else None
    row["queue_delay_s"] = queue_delay_s(raw_delta, clock_offset)

    derived = derived or {}
    for key in (
        "callsign",
        "reg",
        "icao_type",
        "category",
        "addr_non_icao",
        "manufacturer",
        "model",
        "submodel",
        "lookup_hit",
    ):
        row[key] = derived.get(key)

    review = review or {}
    row["verdict"] = review.get("verdict")
    row["note"] = review.get("note")
    row["reviewed_at"] = review.get("reviewed_at")

    payload = snapshot or {}
    for key in snapshot_keys:
        row[f"snap_{key}"] = _jsonish(payload.get(key))

    parsed_lines = [line for line in lines if line["recv_at"] is not None]
    times = [line["recv_at"] for line in parsed_lines]
    if times:
        row["sbs_t_start"] = min(times).isoformat()
        row["sbs_t_end"] = max(times).isoformat()
        row["sbs_duration_s"] = (max(times) - min(times)).total_seconds()
    else:
        row["sbs_t_start"] = None
        row["sbs_t_end"] = None
        row["sbs_duration_s"] = None

    msg_counts = {index: 0 for index in range(1, 9)}
    other = 0
    callsigns: list[str] = []
    addr_flags: list[int] = []
    numeric: dict[str, list[tuple[datetime, float]]] = {name: [] for name in numeric_fields}
    positions: list[tuple[datetime, float, float, float]] = []

    for line in parsed_lines:
        msg_type = line.get("msg_type")
        if msg_type is None and line["parsed"] is not None:
            msg_type = line["parsed"].get("msg_type")
        try:
            msg_index = int(msg_type) if msg_type not in (None, "") else None
        except (TypeError, ValueError):
            msg_index = None
        if msg_index in msg_counts:
            msg_counts[msg_index] += 1
        elif msg_index is not None:
            other += 1
        parsed = line["parsed"] or {}
        callsign = parsed.get("callsign")
        if isinstance(callsign, str) and callsign.strip():
            callsigns.append(callsign.strip())
        if "addr_non_icao" in parsed and parsed.get("addr_non_icao") is not None:
            addr_flags.append(1 if parsed.get("addr_non_icao") else 0)
        instant = line["recv_at"]
        for name in numeric_fields:
            value = to_float(parsed.get(name))
            if value is not None:
                numeric[name].append((instant, value))
        lat = to_float(parsed.get("lat"))
        lon = to_float(parsed.get("lon"))
        if lat is not None and lon is not None:
            ground = haversine_km(MIC_LAT, MIC_LON, lat, lon)
            positions.append((instant, lat, lon, ground))

    for index, count in msg_counts.items():
        row[f"sbs_msg_{index}"] = count
    row["sbs_msg_other"] = other
    row["sbs_callsign"] = statistics.mode(callsigns) if callsigns else None
    row["sbs_addr_non_icao"] = max(addr_flags) if addr_flags else None

    cpa_time: datetime | None = None
    if positions:
        instant, lat, lon, ground = min(positions, key=lambda item: item[3])
        cpa_time = instant
        altitude = _nearest(numeric.get("altitude", []), instant)
        row["cpa_time"] = instant.isoformat()
        row["cpa_lat"] = lat
        row["cpa_lon"] = lon
        row["cpa_ground_km"] = ground
        row["cpa_alt_ft"] = altitude
        row["cpa_gs_kt"] = _nearest(numeric.get("ground_speed", []), instant)
        row["cpa_vr_fpm"] = _nearest(numeric.get("vertical_rate", []), instant)
        row["cpa_track_deg"] = _nearest(numeric.get("track", []), instant)
        row["cpa_slant_km"] = slant_km(ground, altitude) if altitude is not None else None
        bearing = bearing_deg(MIC_LAT, MIC_LON, lat, lon)
        row["bearing_deg"] = bearing
        track = row["cpa_track_deg"]
        row["aspect_deg"] = wrap180(float(track) - bearing) if track is not None else None
    else:
        for key in (
            "cpa_time",
            "cpa_lat",
            "cpa_lon",
            "cpa_ground_km",
            "cpa_alt_ft",
            "cpa_gs_kt",
            "cpa_vr_fpm",
            "cpa_track_deg",
            "cpa_slant_km",
            "bearing_deg",
            "aspect_deg",
        ):
            row[key] = None

    for name in numeric_fields:
        stats = aggregate_numeric(numeric[name], cpa_time)
        for stat in SBS_AGG_STATS:
            row[f"sbs_{name}_{stat}"] = stats[stat]

    row.update(empty_audio())
    row.update(empty_labels())
    row["slant_series"] = position_series(lines)
    return row


def wav_start_utc(started_at: str | None, delay_s: float | None) -> datetime | None:
    started = parse_time(started_at)
    if started is None or delay_s is None:
        return None
    return started + timedelta(seconds=delay_s)
