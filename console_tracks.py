"""Track, playback, join-layer, and metric-backfill helpers for the console.

Backfill only updates take metrics. SBS, derived, and join data stay read-only.
"""

from __future__ import annotations

import io
import logging
import math
import os
import re
import sqlite3
import wave
from datetime import datetime, timezone
from pathlib import Path

from geofence import FENCE_CENTER_LAT, FENCE_CENTER_LON
from take_metrics import closest_metrics

GAP_SECONDS = 60
BACKFILL_BATCH_SIZE = 100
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


def track_payload(catalog, take_id: int):
    """Track JSON for one take, or None when the take does not exist."""
    try:
        take = catalog.take(take_id)
    except KeyError:
        return None
    points = position_points(catalog.sbs_lines(take_id))
    return {
        "take_id": int(take_id),
        "fence": {
            "lat": FENCE_CENTER_LAT,
            "lon": FENCE_CENTER_LON,
            "radius_km": take["fence_radius_km"],
        },
        "points": points,
        "paths": path_groups(points),
    }


def _pcm16_frames(frames: bytes, width: int) -> bytes:
    if width == 2:
        return frames
    if width not in (1, 3, 4):
        raise wave.Error(f"unsupported sample width {width}")
    count = len(frames) // width
    out = bytearray(count * 2)
    for index in range(count):
        chunk = frames[index * width : (index + 1) * width]
        if width == 1:
            sample = chunk[0] - 128
            scaled = sample << 8
        elif width == 3:
            sample = int.from_bytes(chunk, "little", signed=True)
            scaled = sample >> 8
        else:
            sample = int.from_bytes(chunk, "little", signed=True)
            scaled = sample >> 16
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        out[index * 2 : (index + 1) * 2] = int(scaled).to_bytes(2, "little", signed=True)
    return bytes(out)


def transcode_wav_to_pcm16(path: str) -> bytes:
    """16-bit PCM WAV in memory. The file on disk is not modified."""
    with wave.open(path, "rb") as source:
        channels = source.getnchannels()
        width = source.getsampwidth()
        rate = source.getframerate()
        frames = source.readframes(source.getnframes())
    pcm = _pcm16_frames(frames, width)
    return _wrap_pcm16(pcm, channels, rate)


def _wrap_pcm16(frames: bytes, channels: int, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(2)
        target.setframerate(rate)
        target.writeframes(frames)
    return buffer.getvalue()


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
