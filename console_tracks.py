"""Track, playback, join-layer, and metric-backfill helpers for the console.

Backfill only updates take metrics. SBS, derived, and join data stay read-only.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import struct
import wave
from datetime import datetime, timezone
from pathlib import Path

from geofence import FENCE_CENTER_LAT, FENCE_CENTER_LON
from take_metrics import closest_metrics

GAP_SECONDS = 60
BACKFILL_BATCH_SIZE = 100
SPLIT_RESIDUAL_M = 350.0
MIN_SPLIT_FIXES = 4
FILLET_FRACTION = 0.15
BEZIER_SAMPLES = 7
MIN_SEGMENT_M = 50.0
METERS_PER_DEG_LAT = 110540.0
METERS_PER_DEG_LON = 111320.0
LOGGER = logging.getLogger(__name__)
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOOLTIP = ("label", "alt", "note")
_ORDER = ("recv_at", "seq", "id")


def _persist_metric_batch(catalog, entries) -> int:
    if not entries:
        return 0
    try:
        catalog.write_closest_metrics_batch(entries)
    except Exception:
        LOGGER.exception(
            "closest-metric backfill write failed for takes %s",
            ", ".join(str(take_id) for take_id, _ in entries),
        )
        return 0
    return len(entries)


def backfill_closest_metrics(
    catalog,
    rows,
    center_lat=FENCE_CENTER_LAT,
    center_lon=FENCE_CENTER_LON,
) -> int:
    changed = 0
    pending = []
    for row in rows:
        if bool(row.get("closest_metrics_ready")):
            continue
        take_id = int(row["id"])
        try:
            metrics = closest_metrics(
                catalog.sbs_lines(take_id),
                center_lat,
                center_lon,
            )
        except Exception:
            LOGGER.exception(
                "closest-metric backfill failed for take %s",
                take_id,
            )
            continue
        pending.append((take_id, metrics))
        if len(pending) >= BACKFILL_BATCH_SIZE:
            changed += _persist_metric_batch(catalog, pending)
            pending.clear()
    changed += _persist_metric_batch(catalog, pending)
    return changed


def _float(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    if not math.isfinite(number):
        return None
    return number


def _parse_time(value):
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def position_points(lines) -> list:
    """Position fixes in line order. Rows without numeric lat and lon are skipped."""
    points = []
    for item in lines:
        parsed = item.get("parsed") or {}
        lat = _float(parsed.get("lat"))
        lon = _float(parsed.get("lon"))
        if lat is None or lon is None:
            continue
        points.append(
            {
                "id": item.get("id"),
                "recv_at": item.get("recv_at"),
                "lat": lat,
                "lon": lon,
                "alt_ft": parsed.get("altitude"),
                "track_deg": parsed.get("track"),
                "gs_kt": parsed.get("ground_speed"),
                "msg_type": parsed.get("msg_type") or item.get("msg_type"),
            }
        )
    return points


def path_groups(points, gap_seconds: float = GAP_SECONDS) -> list:
    """Index groups. A gap longer than gap_seconds starts a new path."""
    if not points:
        return []
    groups = [[0]]
    for index in range(1, len(points)):
        previous = _parse_time(points[index - 1].get("recv_at"))
        current = _parse_time(points[index].get("recv_at"))
        if previous is not None and current is not None:
            if (current - previous).total_seconds() > gap_seconds:
                groups.append([index])
                continue
        groups[-1].append(index)
    return groups


def flight_line(points) -> dict | None:
    """Fitted polylines and summary numbers for one take's position fixes."""
    if not points:
        return None
    lines = []
    segments = []
    for group in path_groups(points):
        grouped = [points[index] for index in group]
        drawn, fitted = _fit_run(grouped)
        lines.extend(drawn)
        segments.extend(fitted)
    heading = None
    if segments:
        _length, bearing = max(segments, key=lambda item: item[0])
        heading = int(round(bearing)) % 360
    return {
        "lines": lines,
        "heading_deg": heading,
        "ground_speed_kt": _median_rounded(points, "gs_kt"),
        "altitude_ft": _median_rounded(points, "alt_ft"),
    }


def path_rollup(points) -> dict | None:
    """Start and end time, elevation range, and endpoints for one take."""
    if not points:
        return None
    times = []
    for point in points:
        parsed = _parse_time(point.get("recv_at"))
        if parsed is not None:
            times.append(parsed)
    altitudes = []
    for point in points:
        number = _float(point.get("alt_ft"))
        if number is not None:
            altitudes.append(number)
    start = points[0]
    end = points[-1]
    return {
        "time": {
            "start": times[0].isoformat() if times else None,
            "end": times[-1].isoformat() if times else None,
        },
        "elevation": {
            "min_ft": int(round(min(altitudes))) if altitudes else None,
            "median_ft": _median_rounded(points, "alt_ft"),
            "max_ft": int(round(max(altitudes))) if altitudes else None,
        },
        "position": {
            "start": {"lat": start["lat"], "lon": start["lon"]},
            "end": {"lat": end["lat"], "lon": end["lon"]},
        },
    }


def _median_rounded(points, key):
    values = []
    for point in points:
        number = _float(point.get(key))
        if number is not None:
            values.append(number)
    if not values:
        return None
    values.sort()
    count = len(values)
    middle = count // 2
    if count % 2 == 1:
        chosen = values[middle]
    else:
        chosen = (values[middle - 1] + values[middle]) / 2
    return int(round(chosen))


def _fit_run(points):
    if len(points) < 2:
        return [], []
    lat0 = points[0]["lat"]
    lon0 = points[0]["lon"]
    cos_lat = math.cos(math.radians(lat0))
    coords = [_local_meters(point, lat0, lon0, cos_lat) for point in points]
    return _fit_coords(coords, lat0, lon0, cos_lat)


def _local_meters(point, lat0, lon0, cos_lat):
    east = (point["lon"] - lon0) * cos_lat * METERS_PER_DEG_LON
    north = (point["lat"] - lat0) * METERS_PER_DEG_LAT
    return (east, north)


def _latlon(east, north, lat0, lon0, cos_lat):
    denom = cos_lat * METERS_PER_DEG_LON
    lon = lon0 if denom == 0 else lon0 + east / denom
    lat = lat0 + north / METERS_PER_DEG_LAT
    return {"lat": lat, "lon": lon}


def _fit_coords(coords, lat0, lon0, cos_lat):
    if len(coords) < 2:
        return [], []
    segment = _fitted_segment(coords)
    if segment is None:
        return [], []
    length = _span(segment[0], segment[1])
    if len(coords) >= MIN_SPLIT_FIXES:
        split_at, residual = _split_candidate(coords, segment)
        if split_at is not None and residual > SPLIT_RESIDUAL_M:
            return _split_run(coords, split_at, lat0, lon0, cos_lat)
    if length < MIN_SEGMENT_M:
        return [], []
    line = [
        _latlon(segment[0][0], segment[0][1], lat0, lon0, cos_lat),
        _latlon(segment[1][0], segment[1][1], lat0, lon0, cos_lat),
    ]
    return [line], [(length, _bearing(segment[0], segment[1]))]


def _split_run(coords, split_at, lat0, lon0, cos_lat):
    left = _fitted_segment(coords[: split_at + 1])
    right = _fitted_segment(coords[split_at:])
    if left is None or right is None:
        return [], []
    left_length = _span(left[0], left[1])
    right_length = _span(right[0], right[1])
    drawn = []
    segments = []
    if left_length >= MIN_SEGMENT_M and right_length >= MIN_SEGMENT_M:
        polyline = _fillet(left, right)
        drawn.append(
            [_latlon(east, north, lat0, lon0, cos_lat) for east, north in polyline]
        )
        segments.append((left_length, _bearing(left[0], left[1])))
        segments.append((right_length, _bearing(right[0], right[1])))
        return drawn, segments
    if left_length >= MIN_SEGMENT_M:
        drawn.append(
            [
                _latlon(left[0][0], left[0][1], lat0, lon0, cos_lat),
                _latlon(left[1][0], left[1][1], lat0, lon0, cos_lat),
            ]
        )
        segments.append((left_length, _bearing(left[0], left[1])))
    if right_length >= MIN_SEGMENT_M:
        drawn.append(
            [
                _latlon(right[0][0], right[0][1], lat0, lon0, cos_lat),
                _latlon(right[1][0], right[1][1], lat0, lon0, cos_lat),
            ]
        )
        segments.append((right_length, _bearing(right[0], right[1])))
    return drawn, segments


def _variance(values):
    count = len(values)
    if count == 0:
        return 0.0
    mean = sum(values) / count
    return sum((value - mean) ** 2 for value in values) / count


def _ols(xs, ys):
    count = len(xs)
    mean_x = sum(xs) / count
    mean_y = sum(ys) / count
    spread = sum((value - mean_x) ** 2 for value in xs)
    if spread == 0:
        return mean_y, 0.0
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    slope = covariance / spread
    return mean_y - slope * mean_x, slope


def _fitted_segment(coords):
    easts = [point[0] for point in coords]
    norths = [point[1] for point in coords]
    if _variance(easts) == 0 and _variance(norths) == 0:
        return None
    if _variance(easts) > _variance(norths):
        intercept, slope = _ols(easts, norths)

        def project(east, north):
            scale = 1 + slope * slope
            parameter = (east + slope * (north - intercept)) / scale
            return (parameter, intercept + slope * parameter)
    else:
        intercept, slope = _ols(norths, easts)

        def project(east, north):
            scale = 1 + slope * slope
            parameter = (north + slope * (east - intercept)) / scale
            return (intercept + slope * parameter, parameter)

    return project(*coords[0]), project(*coords[-1])


def _split_candidate(coords, segment):
    best_index = None
    best_distance = -1.0
    last = len(coords) - 1
    for index in range(1, last):
        distance = _perp_distance(coords[index], segment[0], segment[1])
        if distance > best_distance:
            best_distance = distance
            best_index = index
    return best_index, best_distance


def _perp_distance(point, start, end):
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length = math.hypot(dx, dy)
    if length == 0:
        return math.hypot(point[0] - start[0], point[1] - start[1])
    return abs(dx * (point[1] - start[1]) - dy * (point[0] - start[0])) / length


def _span(start, end):
    return math.hypot(end[0] - start[0], end[1] - start[1])


def _bearing(start, end):
    east = end[0] - start[0]
    north = end[1] - start[1]
    return math.degrees(math.atan2(east, north)) % 360


def _fillet(left, right):
    start, left_corner = left
    right_corner, end = right
    if _span(left_corner, right_corner) < 1:
        corner = left_corner
    else:
        corner = _line_intersection(start, left_corner, right_corner, end)
        if corner is None:
            corner = (
                (left_corner[0] + right_corner[0]) / 2,
                (left_corner[1] + right_corner[1]) / 2,
            )
    trim = FILLET_FRACTION * min(_span(start, left_corner), _span(right_corner, end))
    control_start = _travel(left_corner, start, trim)
    control_end = _travel(right_corner, end, trim)
    samples = [
        _quadratic(control_start, corner, control_end, index / (BEZIER_SAMPLES - 1))
        for index in range(BEZIER_SAMPLES)
    ]
    return [start, *samples, end]


def _travel(origin, toward, distance):
    dx = toward[0] - origin[0]
    dy = toward[1] - origin[1]
    length = math.hypot(dx, dy)
    if length == 0:
        return origin
    scale = distance / length
    return (origin[0] + dx * scale, origin[1] + dy * scale)


def _quadratic(start, control, end, t):
    remain = 1 - t
    return (
        remain * remain * start[0] + 2 * remain * t * control[0] + t * t * end[0],
        remain * remain * start[1] + 2 * remain * t * control[1] + t * t * end[1],
    )


def _line_intersection(a, b, c, d):
    dx1 = b[0] - a[0]
    dy1 = b[1] - a[1]
    dx2 = d[0] - c[0]
    dy2 = d[1] - c[1]
    denom = dx1 * dy2 - dy1 * dx2
    if denom == 0:
        return None
    t = ((c[0] - a[0]) * dy2 - (c[1] - a[1]) * dx2) / denom
    return (a[0] + t * dx1, a[1] + t * dy1)


def track_payload(catalog, take_id: int):
    """Track JSON for one take, or None when the take does not exist."""
    try:
        take = catalog.take(take_id)
    except KeyError:
        return None
    points = position_points(catalog.sbs_lines(take_id))
    flight = flight_line(points) or {
        "lines": [],
        "heading_deg": None,
        "ground_speed_kt": None,
        "altitude_ft": None,
    }
    return {
        "take_id": int(take_id),
        "fence": {
            "lat": FENCE_CENTER_LAT,
            "lon": FENCE_CENTER_LON,
            "radius_km": take["fence_radius_km"],
        },
        "points": points,
        "paths": path_groups(points),
        "flight": {
            "lines": flight["lines"],
            "heading_deg": flight["heading_deg"],
            "ground_speed_kt": flight["ground_speed_kt"],
            "altitude_ft": flight["altitude_ft"],
        },
        "rollup": path_rollup(points),
    }


def overview_tracks(catalog, ids) -> dict:
    """Fitted lines for existing takes, in first-seen id order."""
    tracks = []
    seen = set()
    for take_id in ids:
        if take_id in seen:
            continue
        seen.add(take_id)
        payload = track_payload(catalog, take_id)
        if payload is None:
            continue
        flight = payload["flight"]
        tracks.append(
            {
                "take_id": payload["take_id"],
                "lines": flight["lines"],
                "heading_deg": flight["heading_deg"],
                "ground_speed_kt": flight["ground_speed_kt"],
                "altitude_ft": flight["altitude_ft"],
                "rollup": payload["rollup"],
            }
        )
    return {"tracks": tracks}


_PLAY_CHUNK_FRAMES = 8192
_U8_HIGH = bytes(value ^ 0x80 for value in range(256))


def _pcm16_header(channels: int, rate: int, nframes: int) -> bytes:
    data_bytes = nframes * channels * 2
    block_align = channels * 2
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_bytes,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        rate,
        rate * block_align,
        block_align,
        16,
        b"data",
        data_bytes,
    )


def _pcm16_frames(frames: bytes, width: int) -> bytes:
    if width == 2:
        return frames
    if width == 4:
        return _high_bytes(frames, 4, 2)
    if width == 3:
        return _high_bytes(frames, 3, 1)
    if width == 1:
        return _u8_to_pcm16(frames)
    raise wave.Error(f"unsupported sample width {width}")


def _high_bytes(frames: bytes, width: int, start: int) -> bytes:
    count = len(frames) // width
    if count == 0:
        return b""
    src = memoryview(frames)
    out = bytearray(count * 2)
    out[0::2] = src[start:count * width : width]
    out[1::2] = src[start + 1:count * width : width]
    return bytes(out)


def _u8_to_pcm16(frames: bytes) -> bytes:
    if not frames:
        return b""
    out = bytearray(len(frames) * 2)
    out[1::2] = frames.translate(_U8_HIGH)
    return bytes(out)


class Pcm16Wav:
    """16-bit WAV stream. The first chunk is the header and reads no audio frames."""

    def __init__(self, path: str, frames_per_chunk: int = _PLAY_CHUNK_FRAMES):
        self._source = wave.open(path, "rb")
        self._closed = False
        try:
            self.channels = self._source.getnchannels()
            self.width = self._source.getsampwidth()
            self.rate = self._source.getframerate()
            self.nframes = self._source.getnframes()
            if self.width not in (1, 2, 3, 4):
                raise wave.Error(f"unsupported sample width {self.width}")
            self.header = _pcm16_header(self.channels, self.rate, self.nframes)
            self.content_length = len(self.header) + self.nframes * self.channels * 2
        except Exception:
            self.close()
            raise
        self._frames_per_chunk = frames_per_chunk
        self._remaining = self.nframes
        self._header_sent = False

    def close(self) -> None:
        if not self._closed:
            self._source.close()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        if not self._header_sent:
            self._header_sent = True
            return self.header
        if self._remaining <= 0:
            self.close()
            raise StopIteration
        count = min(self._frames_per_chunk, self._remaining)
        raw = self._source.readframes(count)
        frame_bytes = self.width * self.channels
        got = len(raw) // frame_bytes if frame_bytes else 0
        if got <= 0:
            self.close()
            raise EOFError("truncated wav")
        self._remaining -= got
        if self.width == 2:
            return raw
        return _pcm16_frames(raw, self.width)


def transcode_wav_to_pcm16(path: str) -> bytes:
    """16-bit PCM WAV in memory. The file on disk is not modified."""
    with Pcm16Wav(path) as stream:
        return b"".join(stream)


def _quote(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ValueError(name)
    return '"' + name + '"'


def join_db_paths(environ=None) -> list:
    """Existing files from MOTORID_JOIN_DB. Missing paths are skipped."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_JOIN_DB")
    if raw is None or not str(raw).strip():
        return []
    found = []
    for part in str(raw).split(os.pathsep):
        text = part.strip()
        if text and os.path.isfile(text):
            found.append(text)
    return found


def _columns(conn: sqlite3.Connection, alias: str, table: str) -> dict:
    rows = conn.execute(f"PRAGMA {alias}.table_info({_quote(table)})").fetchall()
    found = {}
    for row in rows:
        name = str(row[1])
        if _NAME.fullmatch(name):
            found[name.lower()] = name
    return found


def _layer_points(conn, alias, table, columns, take_id, icao24):
    if "lat" not in columns or "lon" not in columns:
        return None
    if "take_id" in columns:
        join_name = "take_id"
        where_sql = f"{_quote(columns['take_id'])} = ?"
        where_value = int(take_id)
    elif "icao24" in columns:
        join_name = "icao24"
        where_sql = f"LOWER({_quote(columns['icao24'])}) = LOWER(?)"
        where_value = str(icao24)
    else:
        return None
    order_key = next((key for key in _ORDER if key in columns), None)
    selected = [("lat", "lat"), ("lon", "lon")]
    if order_key is not None:
        selected.append((order_key, order_key))
    for key in _TOOLTIP:
        if key in columns and key not in (item[0] for item in selected):
            selected.append((key, key))
    sql_cols = ", ".join(
        f"{_quote(columns[source])} AS {_quote(alias_name)}" for source, alias_name in selected
    )
    order_sql = ""
    if order_key is not None:
        order_sql = f" ORDER BY {_quote(columns[order_key])}"
    query = (
        f"SELECT {sql_cols} FROM {alias}.{_quote(table)} WHERE {where_sql}{order_sql}"
    )
    rows = conn.execute(query, (where_value,)).fetchall()
    points = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        lat = _float(item.get("lat"))
        lon = _float(item.get("lon"))
        if lat is None or lon is None:
            continue
        point = {"lat": lat, "lon": lon}
        for key in _TOOLTIP:
            if key in item and item[key] is not None:
                point[key] = item[key]
        if order_key == "recv_at" and item.get("recv_at") is not None:
            point["recv_at"] = item["recv_at"]
        points.append(point)
    geometry = "path" if order_key is not None else "points"
    body = {
        "geometry": geometry,
        "source": "join",
        "join": join_name,
        "points": points,
    }
    if geometry == "path" and points:
        body["paths"] = [list(range(len(points)))]
    return body


def _unique_name(name: str, used: set) -> str:
    if name not in used:
        used.add(name)
        return name
    number = 2
    while f"{name}_{number}" in used:
        number += 1
    chosen = f"{name}_{number}"
    used.add(chosen)
    return chosen


def join_layers(take_id: int, icao24: str, environ=None) -> list:
    """Layers from attached read-only databases. No files means no extra layers."""
    paths = join_db_paths(environ)
    if not paths:
        return []
    used = {"sbs-track", "snapshot"}
    layers = []
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        for index, path in enumerate(paths):
            alias = f"j{index}"
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            try:
                conn.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))
            except sqlite3.Error:
                continue
            tables = conn.execute(
                f"SELECT name FROM {alias}.sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            for table_row in tables:
                table = str(table_row[0])
                if not _NAME.fullmatch(table):
                    continue
                columns = _columns(conn, alias, table)
                built = _layer_points(conn, alias, table, columns, take_id, icao24)
                if built is None:
                    continue
                built["name"] = _unique_name(table, used)
                layers.append(built)
    finally:
        conn.close()
    return layers


def snapshot_layer(catalog, take_id: int):
    snap = catalog.snapshot(take_id)
    if snap is None:
        return None
    payload = snap.get("payload") or {}
    if not isinstance(payload, dict):
        return None
    lat = _float(payload.get("lat"))
    lon = _float(payload.get("lon"))
    if lat is None or lon is None:
        return None
    label = payload.get("hex") or payload.get("flight") or payload.get("r")
    point = {"lat": lat, "lon": lon}
    if label:
        point["label"] = label
    return {
        "name": "snapshot",
        "geometry": "points",
        "source": "builtin",
        "points": [point],
    }


def layer_list(catalog, take_id: int, environ=None):
    """Layer catalog for one take, or None when the take does not exist."""
    try:
        take = catalog.take(take_id)
    except KeyError:
        return None
    layers = [
        {
            "name": "sbs-track",
            "geometry": "path",
            "source": "builtin",
        }
    ]
    snap = snapshot_layer(catalog, take_id)
    if snap is not None:
        layers.append(snap)
    layers.extend(join_layers(int(take_id), str(take["icao24"]), environ))
    return {"layers": layers}
