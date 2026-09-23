"""Published NASR airways for the review console.

Reads a local FAA CSV directory. Does not download the subscription and does
not write the training catalog. Resolved segments are cached beside the CSVs.
"""

from __future__ import annotations

import csv
import os
import sqlite3
import threading
from pathlib import Path

REQUIRED = ("AWY_BASE.csv", "AWY_SEG_ALT.csv", "FIX_BASE.csv", "NAV_BASE.csv")
CACHE_NAME = "nasr-airways.sqlite"
BBOX_PAD_DEG = 0.02
LOW_LETTERS = frozenset("VTABGR")
HIGH_LETTERS = frozenset("JQ")
NAVAID_TYPES = frozenset(
    {"VORTAC", "VOR", "VOR/DME", "NDB", "NDB/DME", "DME", "TACAN", "CN"}
)

_LOCK = threading.Lock()

_CACHE_SCHEMA = """
CREATE TABLE segments (
    airway_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    from_ident TEXT NOT NULL,
    to_ident TEXT NOT NULL,
    lat1 REAL NOT NULL,
    lon1 REAL NOT NULL,
    lat2 REAL NOT NULL,
    lon2 REAL NOT NULL,
    mea TEXT,
    course TEXT,
    high INTEGER NOT NULL,
    min_lat REAL NOT NULL,
    max_lat REAL NOT NULL,
    min_lon REAL NOT NULL,
    max_lon REAL NOT NULL
);
CREATE TABLE meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


def nasr_directory(environ=None):
    """MOTORID_NASR when it is an existing directory, otherwise None."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_NASR")
    if raw is None or not str(raw).strip():
        return None
    path = str(raw).strip()
    if not os.path.isdir(path):
        return None
    return path


def _source_files(directory: str):
    files = {name: os.path.join(directory, name) for name in REQUIRED}
    if not all(os.path.isfile(path) for path in files.values()):
        return None
    return files


def _signature(files: dict) -> str:
    parts = []
    for name in REQUIRED:
        stat = os.stat(files[name])
        parts.append(f"{name}:{stat.st_mtime_ns}:{stat.st_size}")
    return "|".join(parts)


def _open_csv(path: str):
    handle = open(path, newline="", encoding="utf-8-sig")
    return handle, csv.DictReader(handle)


def _require_columns(reader: csv.DictReader, needed: set, label: str) -> None:
    fieldnames = set(reader.fieldnames or [])
    missing = needed - fieldnames
    if missing:
        raise ValueError(f"{label} missing columns: {', '.join(sorted(missing))}")


def _decimal(row: dict, lat_key: str = "LAT_DECIMAL", lon_key: str = "LONG_DECIMAL"):
    try:
        lat = float(str(row.get(lat_key) or "").strip())
        lon = float(str(row.get(lon_key) or "").strip())
    except ValueError:
        return None
    if lat != lat or lon != lon:
        return None
    return lat, lon


def _load_fixes(path: str) -> dict:
    handle, reader = _open_csv(path)
    try:
        _require_columns(reader, {"FIX_ID", "LAT_DECIMAL", "LONG_DECIMAL"}, "FIX_BASE.csv")
        found = {}
        for row in reader:
            ident = str(row.get("FIX_ID") or "").strip().upper()
            coord = _decimal(row)
            if ident and coord is not None:
                found[ident] = coord
        return found
    finally:
        handle.close()


def _load_navaids(path: str):
    handle, reader = _open_csv(path)
    try:
        _require_columns(
            reader,
            {"NAV_ID", "STATE_CODE", "LAT_DECIMAL", "LONG_DECIMAL"},
            "NAV_BASE.csv",
        )
        by_state = {}
        by_ident = {}
        for row in reader:
            ident = str(row.get("NAV_ID") or "").strip().upper()
            state = str(row.get("STATE_CODE") or "").strip().upper()
            coord = _decimal(row)
            if not ident or coord is None:
                continue
            by_state[(ident, state)] = coord
            by_ident.setdefault(ident, []).append(coord)
        return by_state, by_ident
    finally:
        handle.close()


def _load_base(path: str) -> set:
    handle, reader = _open_csv(path)
    try:
        _require_columns(reader, {"AWY_ID", "AWY_LOCATION"}, "AWY_BASE.csv")
        found = set()
        for row in reader:
            airway_id = str(row.get("AWY_ID") or "").strip().upper()
            location = str(row.get("AWY_LOCATION") or "").strip().upper()
            if airway_id:
                found.add((airway_id, location))
        return found
    finally:
        handle.close()


def _lookup_nav(ident: str, state: str, by_state: dict, by_ident: dict):
    if state and (ident, state) in by_state:
        return by_state[(ident, state)]
    options = by_ident.get(ident) or []
    if len(options) == 1:
        return options[0]
    return None


def _lookup_point(ident: str, state: str, kind: str, fixes, by_state, by_ident):
    prefer_nav = kind in NAVAID_TYPES
    if prefer_nav:
        coord = _lookup_nav(ident, state, by_state, by_ident)
        if coord is not None:
            return coord
        return fixes.get(ident)
    if ident in fixes:
        return fixes[ident]
    return _lookup_nav(ident, state, by_state, by_ident)


def _airway_class(airway_id: str):
    letter = airway_id[:1]
    if letter in LOW_LETTERS:
        return 0
    if letter in HIGH_LETTERS:
        return 1
    return None


def _mea(row: dict):
    for key in ("GPS_MIN_ENROUTE_ALT", "MIN_ENROUTE_ALT"):
        text = str(row.get(key) or "").strip()
        if text:
            return text
    return None


def _build_segments(files: dict) -> list:
    fixes = _load_fixes(files["FIX_BASE.csv"])
    by_state, by_ident = _load_navaids(files["NAV_BASE.csv"])
    published = _load_base(files["AWY_BASE.csv"])
    handle, reader = _open_csv(files["AWY_SEG_ALT.csv"])
    needed = {
        "AWY_LOCATION",
        "AWY_ID",
        "POINT_SEQ",
        "FROM_POINT",
        "FROM_PT_TYPE",
        "STATE_CODE",
        "TO_POINT",
        "MAG_COURSE",
        "AWY_SEG_GAP_FLAG",
        "GPS_MIN_ENROUTE_ALT",
        "MIN_ENROUTE_ALT",
    }
    try:
        _require_columns(reader, needed, "AWY_SEG_ALT.csv")
        segments = []
        for row in reader:
            if str(row.get("AWY_SEG_GAP_FLAG") or "").strip().upper() == "Y":
                continue
            airway_id = str(row.get("AWY_ID") or "").strip().upper()
            location = str(row.get("AWY_LOCATION") or "").strip().upper()
            high = _airway_class(airway_id)
            if high is None or (airway_id, location) not in published:
                continue
            try:
                seq = int(str(row.get("POINT_SEQ") or "").strip())
            except ValueError:
                continue
            from_ident = str(row.get("FROM_POINT") or "").strip().upper()
            to_ident = str(row.get("TO_POINT") or "").strip().upper()
            state = str(row.get("STATE_CODE") or "").strip().upper()
            kind = str(row.get("FROM_PT_TYPE") or "").strip().upper()
            start = _lookup_point(from_ident, state, kind, fixes, by_state, by_ident)
            end = _lookup_point(to_ident, "", "", fixes, by_state, by_ident)
            if start is None or end is None or not from_ident or not to_ident:
                continue
            lat1, lon1 = start
            lat2, lon2 = end
            course = str(row.get("MAG_COURSE") or "").strip() or None
            segments.append(
                (
                    airway_id,
                    seq,
                    from_ident,
                    to_ident,
                    lat1,
                    lon1,
                    lat2,
                    lon2,
                    _mea(row),
                    course,
                    high,
                    min(lat1, lat2),
                    max(lat1, lat2),
                    min(lon1, lon2),
                    max(lon1, lon2),
                )
            )
        return segments
    finally:
        handle.close()


def _write_cache(path: str, signature: str, segments: list) -> None:
    temporary = path + ".tmp"
    if os.path.exists(temporary):
        os.remove(temporary)
    conn = sqlite3.connect(temporary)
    try:
        conn.executescript(_CACHE_SCHEMA)
        conn.executemany(
            """
            INSERT INTO segments (
                airway_id, seq, from_ident, to_ident, lat1, lon1, lat2, lon2,
                mea, course, high, min_lat, max_lat, min_lon, max_lon
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            segments,
        )
        conn.execute("INSERT INTO meta (k, v) VALUES ('signature', ?)", (signature,))
        conn.commit()
    finally:
        conn.close()
    os.replace(temporary, path)


def _ensure_cache(directory: str, files: dict) -> str:
    cache_path = os.path.join(directory, CACHE_NAME)
    signature = _signature(files)
    current = None
    if os.path.isfile(cache_path):
        try:
            conn = sqlite3.connect(f"{_file_uri(cache_path)}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT v FROM meta WHERE k = 'signature'"
                ).fetchone()
            finally:
                conn.close()
            if row is not None:
                current = row[0]
        except sqlite3.Error:
            current = None
    if current != signature:
        _write_cache(cache_path, signature, _build_segments(files))
    return cache_path


def _file_uri(path: str) -> str:
    return Path(path).resolve().as_uri()


def _query_cache(cache_path: str, box, level: str) -> list:
    min_lat, max_lat, min_lon, max_lon = box
    min_lat -= BBOX_PAD_DEG
    max_lat += BBOX_PAD_DEG
    min_lon -= BBOX_PAD_DEG
    max_lon += BBOX_PAD_DEG
    conn = sqlite3.connect(f"{_file_uri(cache_path)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT airway_id, seq, from_ident, to_ident, lat1, lon1, lat2, lon2,
                   mea, course, high
            FROM segments
            WHERE max_lat >= ? AND min_lat <= ? AND max_lon >= ? AND min_lon <= ?
              AND (? = 'all' OR high = 0)
            ORDER BY airway_id, seq
            """,
            (min_lat, max_lat, min_lon, max_lon, level),
        ).fetchall()
    finally:
        conn.close()
    segments = []
    for row in rows:
        segments.append(
            {
                "airway_id": row["airway_id"],
                "seq": row["seq"],
                "from_ident": row["from_ident"],
                "to_ident": row["to_ident"],
                "lat1": row["lat1"],
                "lon1": row["lon1"],
                "lat2": row["lat2"],
                "lon2": row["lon2"],
                "mea": row["mea"],
                "course": row["course"],
            }
        )
    return segments


def airways_in_box(directory, min_lat, max_lat, min_lon, max_lon, level: str = "low"):
    """Segments whose box meets the query. None when the directory is not a NASR set."""
    if level not in ("low", "all"):
        raise ValueError("level must be low or all")
    if directory is None:
        return None
    files = _source_files(directory)
    if files is None:
        return None
    with _LOCK:
        cache_path = _ensure_cache(directory, files)
        return _query_cache(cache_path, (min_lat, max_lat, min_lon, max_lon), level)
