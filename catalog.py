"""SQLite catalog for training takes. WAV bytes stay on disk; rows are the stream."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from typing import Optional

from adsbdb import apply_aircraft, enabled as adsbdb_enabled, enthusiast_suffix, fetch_aircraft
from derive import build_derived
from faa_registry import lookup as lookup_faa
from take_metrics import ClosestMetrics

SCHEMA = """
CREATE TABLE IF NOT EXISTS takes (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    icao24 TEXT NOT NULL,
    wav_path TEXT,
    fence_radius_km REAL NOT NULL,
    altitude_breach_ft INTEGER NOT NULL,
    audio_fs INTEGER,
    audio_duration_s REAL,
    audio_device TEXT,
    audio_mean REAL,
    audio_range REAL,
    closest_distance_km REAL,
    closest_altitude_ft REAL,
    closest_metrics_ready INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sbs_lines (
    id INTEGER PRIMARY KEY,
    take_id INTEGER NOT NULL REFERENCES takes(id),
    recv_at TEXT NOT NULL,
    raw TEXT NOT NULL,
    msg_type TEXT,
    parsed_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_sbs_lines_take_id_id
ON sbs_lines(take_id, id);

CREATE TABLE IF NOT EXISTS aircraft_json_snapshots (
    id INTEGER PRIMARY KEY,
    take_id INTEGER NOT NULL REFERENCES takes(id),
    pulled_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS derived (
    take_id INTEGER PRIMARY KEY REFERENCES takes(id),
    callsign TEXT,
    reg TEXT,
    icao_type TEXT,
    category TEXT,
    addr_non_icao INTEGER NOT NULL,
    manufacturer TEXT,
    model TEXT,
    submodel TEXT,
    lookup_hit INTEGER NOT NULL,
    serial_number TEXT,
    year_mfr TEXT,
    n_engines INTEGER,
    tc_data_sheet TEXT,
    tc_data_holder TEXT,
    faa_status TEXT,
    engine_manufacturer TEXT,
    engine_model TEXT,
    engine_type TEXT,
    engine_horsepower INTEGER,
    engine_thrust_lb INTEGER,
    registry_hit INTEGER NOT NULL DEFAULT 0,
    enthusiast_type TEXT
);

CREATE TABLE IF NOT EXISTS airframe_stcs (
    hex TEXT NOT NULL,
    stc_number TEXT NOT NULL,
    title TEXT,
    holder TEXT,
    source_name TEXT,
    parsed_at TEXT NOT NULL,
    PRIMARY KEY (hex, stc_number)
);

CREATE TABLE IF NOT EXISTS adsbdb_cache (
    hex TEXT PRIMARY KEY,
    hit INTEGER NOT NULL,
    aircraft_json TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    take_id INTEGER PRIMARY KEY REFERENCES takes(id),
    verdict TEXT NOT NULL,
    note TEXT,
    reviewed_at TEXT NOT NULL
);
"""

# Earlier takes of the same stable Mode S hex. takes_for_icao returns every
# column and cannot tell a non-ICAO address from a stable hex.
_STABLE_MODE_S_SQL = (
    "LOWER(TRIM(takes.icao24)) GLOB "
    "'[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'"
)
_PRIOR_STABLE_FROM = """
    FROM takes AS prior
    LEFT JOIN derived AS prior_derived ON prior_derived.take_id = prior.id
    WHERE prior.icao24 = takes.icao24 COLLATE NOCASE
      AND prior.id < takes.id
      AND COALESCE(prior_derived.addr_non_icao, 0) = 0
"""
_SEEN_BEFORE_COLUMNS = f"""
    CASE
        WHEN COALESCE(derived.addr_non_icao, 0) != 0 THEN 0
        WHEN NOT ({_STABLE_MODE_S_SQL}) THEN 0
        ELSE (SELECT COUNT(*) {_PRIOR_STABLE_FROM})
    END AS prior_count,
    CASE
        WHEN COALESCE(derived.addr_non_icao, 0) != 0 THEN NULL
        WHEN NOT ({_STABLE_MODE_S_SQL}) THEN NULL
        ELSE (
            SELECT prior.started_at
            {_PRIOR_STABLE_FROM}
            ORDER BY prior.id DESC
            LIMIT 1
        )
    END AS prior_started_at,
"""

_REVIEW_ROWS = f"""
SELECT
    takes.id AS id,
    takes.started_at AS started_at,
    takes.icao24 AS icao24,
    takes.wav_path AS wav_path,
    takes.audio_duration_s AS audio_duration_s,
    takes.audio_mean AS audio_mean,
    takes.audio_range AS audio_range,
    takes.closest_distance_km AS closest_distance_km,
    takes.closest_altitude_ft AS closest_altitude_ft,
    takes.closest_metrics_ready AS closest_metrics_ready,
    derived.manufacturer AS manufacturer,
    derived.model AS model,
    derived.submodel AS submodel,
    derived.icao_type AS icao_type,
    derived.callsign AS callsign,
    derived.reg AS reg,
    derived.lookup_hit AS lookup_hit,
    derived.serial_number AS serial_number,
    derived.n_engines AS n_engines,
    derived.tc_data_sheet AS tc_data_sheet,
    derived.engine_manufacturer AS engine_manufacturer,
    derived.engine_model AS engine_model,
    derived.engine_type AS engine_type,
    derived.engine_thrust_lb AS engine_thrust_lb,
    derived.engine_horsepower AS engine_horsepower,
    derived.registry_hit AS registry_hit,
    derived.enthusiast_type AS enthusiast_type,
    reviews.verdict AS verdict,
    reviews.note AS note,
    reviews.reviewed_at AS reviewed_at,
    {_SEEN_BEFORE_COLUMNS}
    EXISTS (
        SELECT 1 FROM aircraft_json_snapshots AS snap
        WHERE snap.take_id = takes.id
    ) AS has_snapshot
FROM takes
LEFT JOIN derived ON derived.take_id = takes.id
LEFT JOIN reviews ON reviews.take_id = takes.id
"""

_SAVED_RE = re.compile(r"saved to\s+(\S+)")
_MEAN_RE = re.compile(r"_mean_([+-]?\d+(?:\.\d+)?)_range_([+-]?\d+(?:\.\d+)?)")
_FS_RE = re.compile(r"at\s+(\d+)\s+Hz")

# CREATE TABLE IF NOT EXISTS will not add these to a database that already
# has takes. migrate() ALTERs when a name is missing.
_TAKES_ADDITIONS = (
    ("closest_distance_km", "REAL"),
    ("closest_altitude_ft", "REAL"),
    ("closest_metrics_ready", "INTEGER NOT NULL DEFAULT 0"),
)

# CREATE TABLE IF NOT EXISTS will not add these to a database that already
# has derived. migrate() ALTERs when a name is missing.
_DERIVED_ADDITIONS = (
    ("serial_number", "TEXT"),
    ("year_mfr", "TEXT"),
    ("n_engines", "INTEGER"),
    ("tc_data_sheet", "TEXT"),
    ("tc_data_holder", "TEXT"),
    ("faa_status", "TEXT"),
    ("engine_manufacturer", "TEXT"),
    ("engine_model", "TEXT"),
    ("engine_type", "TEXT"),
    ("engine_horsepower", "INTEGER"),
    ("engine_thrust_lb", "INTEGER"),
    ("registry_hit", "INTEGER NOT NULL DEFAULT 0"),
    ("enthusiast_type", "TEXT"),
)


DATA_RECORDING_DIR = "/mnt/ssd/motorID_data"


def recording_directory(cwd=None, data_dir=None) -> str:
    """SSD directory when it exists and is writable, otherwise the working directory."""
    base = os.getcwd() if cwd is None else cwd
    root = DATA_RECORDING_DIR if data_dir is None else data_dir
    if _directory_writable(root):
        return root
    return base


def _directory_writable(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    try:
        fd, name = tempfile.mkstemp(prefix=".motorid-write-", dir=path)
    except OSError:
        return False
    os.close(fd)
    try:
        os.remove(name)
    except OSError:
        return False
    return True


def _under_recording_dir(path: str) -> bool:
    root = os.path.realpath(DATA_RECORDING_DIR)
    if not os.path.isdir(root):
        return False
    candidate = os.path.realpath(path)
    try:
        inside = os.path.commonpath([root, candidate]) == root
    except ValueError:
        return False
    return inside and candidate != root


def resolve_db_path(environ=None, cwd=None) -> str:
    """MOTORID_DB if set, otherwise motorid.sqlite in cwd."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_DB")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    base = os.getcwd() if cwd is None else cwd
    return os.path.join(base, "motorid.sqlite")


def wav_catalog_path(printed: str) -> str:
    """Store a basename, a relative path, or an absolute path inside the SSD directory."""
    text = str(printed).strip()
    if _under_recording_dir(text):
        return os.path.abspath(text)
    if os.path.isabs(text):
        return os.path.basename(text)
    return text


def _finish_review_row(row) -> dict:
    item = dict(row)
    count = int(item["prior_count"] or 0)
    item["prior_count"] = count
    item["seen_before"] = count > 0
    if count < 1:
        item["prior_started_at"] = None
    return item


def audio_fields_from_stdout(stdout: str, device: Optional[str], duration_s):
    """Pull wav path, rate, mean, and range from audiorecord_cmd stdout."""
    text = stdout or ""
    wav_path = None
    saved = _SAVED_RE.search(text)
    if saved:
        wav_path = wav_catalog_path(saved.group(1))
    mean = None
    audio_range = None
    if wav_path:
        stats = _MEAN_RE.search(wav_path)
        if stats:
            mean = float(stats.group(1))
            audio_range = float(stats.group(2))
    fs = None
    rate = _FS_RE.search(text)
    if rate:
        fs = int(rate.group(1))
    return {
        "wav_path": wav_path,
        "audio_fs": fs,
        "audio_duration_s": duration_s,
        "audio_device": device,
        "audio_mean": mean,
        "audio_range": audio_range,
    }


class Catalog:
    def __init__(self, path: str, faa_db_path: str | None = None):
        self.path = path
        self.faa_db_path = faa_db_path
        self.adsbdb_fetch = None
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def close(self) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.close()
            self._conn = None

    def migrate(self) -> None:
        with self._lock:
            try:
                self._conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                existing = {
                    row[1]
                    for row in self._conn.execute("PRAGMA table_info(takes)")
                }
                for name, decl in _TAKES_ADDITIONS:
                    if name not in existing:
                        self._conn.execute(
                            f"ALTER TABLE takes ADD COLUMN {name} {decl}"
                        )
                existing = {
                    row[1]
                    for row in self._conn.execute("PRAGMA table_info(derived)")
                }
                for name, decl in _DERIVED_ADDITIONS:
                    if name not in existing:
                        self._conn.execute(
                            f"ALTER TABLE derived ADD COLUMN {name} {decl}"
                        )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower()

    def table_names(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        return [row[0] for row in rows]

    def column_types(self, table: str):
        with self._lock:
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [(row[1], row[2]) for row in rows]

    def open_take(self, icao24: str, started_at: str, fence_radius_km: float, altitude_breach_ft: int) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO takes (
                    started_at, icao24, wav_path, fence_radius_km, altitude_breach_ft
                ) VALUES (?, ?, NULL, ?, ?)
                """,
                (started_at, icao24, float(fence_radius_km), int(altitude_breach_ft)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def record_closest_metrics(
        self,
        take_id: int,
        metrics: ClosestMetrics,
    ) -> bool:
        return self.write_closest_metrics_batch([(take_id, metrics)])[0]

    def mark_closest_metrics_ready(self, take_id: int) -> None:
        self.write_closest_metrics_batch([(take_id, None)])

    def write_closest_metrics_batch(
        self,
        entries: list[tuple[int, ClosestMetrics | None]],
    ) -> list[bool]:
        if not entries:
            return []
        changed = []
        with self._lock:
            try:
                for take_id, metrics in entries:
                    if metrics is None:
                        cursor = self._conn.execute(
                            """
                            UPDATE takes
                            SET closest_metrics_ready=1
                            WHERE id=? AND closest_metrics_ready=0
                            """,
                            (int(take_id),),
                        )
                    else:
                        cursor = self._conn.execute(
                            """
                            UPDATE takes
                            SET closest_distance_km=?,
                                closest_altitude_ft=?,
                                closest_metrics_ready=1
                            WHERE id=?
                              AND (
                                closest_distance_km IS NULL
                                OR ? < closest_distance_km
                              )
                            """,
                            (
                                metrics.distance_km,
                                metrics.altitude_ft,
                                int(take_id),
                                metrics.distance_km,
                            ),
                        )
                    changed.append(cursor.rowcount == 1)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return changed

    def insert_sbs_lines(self, take_id: int, records) -> None:
        if not records:
            return
        rows = []
        for record in records:
            parsed = record.get("parsed")
            parsed_json = None if parsed is None else json.dumps(parsed, sort_keys=True)
            rows.append(
                (
                    take_id,
                    record["recv_at"],
                    record["raw"],
                    record.get("msg_type"),
                    parsed_json,
                )
            )
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO sbs_lines (take_id, recv_at, raw, msg_type, parsed_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()

    def insert_snapshot(self, take_id: int, payload: dict, pulled_at: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO aircraft_json_snapshots (take_id, pulled_at, payload_json)
                VALUES (?, ?, ?)
                """,
                (take_id, pulled_at, json.dumps(payload, sort_keys=True)),
            )
            self._conn.commit()

    def upsert_derived(self, take_id: int, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO derived (
                    take_id, callsign, reg, icao_type, category, addr_non_icao,
                    manufacturer, model, submodel, lookup_hit,
                    serial_number, year_mfr, n_engines, tc_data_sheet, tc_data_holder,
                    faa_status, engine_manufacturer, engine_model, engine_type,
                    engine_horsepower, engine_thrust_lb, registry_hit,
                    enthusiast_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(take_id) DO UPDATE SET
                    callsign=excluded.callsign,
                    reg=excluded.reg,
                    icao_type=excluded.icao_type,
                    category=excluded.category,
                    addr_non_icao=excluded.addr_non_icao,
                    manufacturer=excluded.manufacturer,
                    model=excluded.model,
                    submodel=excluded.submodel,
                    lookup_hit=excluded.lookup_hit,
                    serial_number=excluded.serial_number,
                    year_mfr=excluded.year_mfr,
                    n_engines=excluded.n_engines,
                    tc_data_sheet=excluded.tc_data_sheet,
                    tc_data_holder=excluded.tc_data_holder,
                    faa_status=excluded.faa_status,
                    engine_manufacturer=excluded.engine_manufacturer,
                    engine_model=excluded.engine_model,
                    engine_type=excluded.engine_type,
                    engine_horsepower=excluded.engine_horsepower,
                    engine_thrust_lb=excluded.engine_thrust_lb,
                    registry_hit=excluded.registry_hit,
                    enthusiast_type=excluded.enthusiast_type
                """,
                (
                    take_id,
                    row.get("callsign"),
                    row.get("reg"),
                    row.get("icao_type"),
                    row.get("category"),
                    1 if row.get("addr_non_icao") else 0,
                    row.get("manufacturer"),
                    row.get("model"),
                    row.get("submodel"),
                    1 if row.get("lookup_hit") else 0,
                    row.get("serial_number"),
                    row.get("year_mfr"),
                    row.get("n_engines"),
                    row.get("tc_data_sheet"),
                    row.get("tc_data_holder"),
                    row.get("faa_status"),
                    row.get("engine_manufacturer"),
                    row.get("engine_model"),
                    row.get("engine_type"),
                    row.get("engine_horsepower"),
                    row.get("engine_thrust_lb"),
                    1 if row.get("registry_hit") else 0,
                    row.get("enthusiast_type"),
                ),
            )
            self._conn.commit()

    def patch_audio(
        self,
        take_id: int,
        wav_path,
        audio_fs,
        audio_duration_s,
        audio_device,
        audio_mean,
        audio_range,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE takes
                SET wav_path=?, audio_fs=?, audio_duration_s=?, audio_device=?,
                    audio_mean=?, audio_range=?
                WHERE id=?
                """,
                (
                    wav_path,
                    audio_fs,
                    audio_duration_s,
                    audio_device,
                    audio_mean,
                    audio_range,
                    take_id,
                ),
            )
            self._conn.commit()

    def take(self, take_id: int) -> dict:
        with self._lock:
            row = self._conn.execute("SELECT * FROM takes WHERE id=?", (take_id,)).fetchone()
        if row is None:
            raise KeyError(take_id)
        return dict(row)

    def takes_for_icao(self, icao24: str):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM takes WHERE icao24=? ORDER BY id",
                (icao24,),
            ).fetchall()
        return [dict(row) for row in rows]

    def sbs_lines(self, take_id: int):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sbs_lines WHERE take_id=? ORDER BY id",
                (take_id,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            raw_json = item.pop("parsed_json")
            item["parsed"] = None if raw_json is None else json.loads(raw_json)
            out.append(item)
        return out

    def snapshot(self, take_id: int):
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM aircraft_json_snapshots
                WHERE take_id=? ORDER BY id DESC LIMIT 1
                """,
                (take_id,),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def recompute_derived(self, take_id: int, type_table: dict) -> dict:
        """Pure join of the rows already stored. Does not write."""
        return self._compose_derived(take_id, type_table, allow_network=False)

    def refresh_derived(self, take_id: int, type_table: dict) -> dict:
        row = self._compose_derived(take_id, type_table, allow_network=True)
        self.upsert_derived(take_id, row)
        return row

    def _compose_derived(self, take_id: int, type_table: dict, allow_network: bool) -> dict:
        take = self.take(take_id)
        lines = self.sbs_lines(take_id)
        snap = self.snapshot(take_id)
        registry = None
        if self.faa_db_path:
            registry = lookup_faa(self.faa_db_path, take["icao24"])
        faa_model = None if registry is None else registry.get("model")
        row = build_derived(take["icao24"], lines, snap, type_table, registry)
        self._apply_adsbdb(take["icao24"], row, allow_network, faa_model)
        row["addr_non_icao"] = 1 if row.get("addr_non_icao") else 0
        row["lookup_hit"] = 1 if row.get("lookup_hit") else 0
        row["registry_hit"] = 1 if row.get("registry_hit") else 0
        return row

    def _apply_adsbdb(self, icao24: str, row: dict, allow_network: bool, faa_model) -> None:
        if not adsbdb_enabled():
            return
        hex_code = str(icao24).strip().lower()
        if not hex_code:
            return
        needs_identity = not row.get("registry_hit") and not row.get("reg")
        cached = self._adsbdb_cached(hex_code)
        if cached is None and needs_identity:
            if not allow_network:
                return
            fetch = self.adsbdb_fetch if self.adsbdb_fetch is not None else fetch_aircraft
            outcome = fetch(hex_code)
            if not isinstance(outcome, dict):
                outcome = {"hit": False, "aircraft": None}
            self._adsbdb_store(hex_code, outcome)
            cached = outcome
        if not isinstance(cached, dict):
            return
        aircraft = cached.get("aircraft") if cached.get("hit") else None
        if needs_identity and isinstance(aircraft, dict):
            apply_aircraft(row, aircraft)
        if isinstance(aircraft, dict):
            row["enthusiast_type"] = enthusiast_suffix(faa_model, aircraft.get("type"))

    def _adsbdb_cached(self, hex_code: str):
        with self._lock:
            found = self._conn.execute(
                "SELECT hit, aircraft_json FROM adsbdb_cache WHERE hex = ?",
                (hex_code,),
            ).fetchone()
        if found is None:
            return None
        aircraft = None if found["aircraft_json"] is None else json.loads(found["aircraft_json"])
        return {"hit": bool(found["hit"]), "aircraft": aircraft}

    def _adsbdb_store(self, hex_code: str, outcome: dict) -> None:
        aircraft = outcome.get("aircraft") if outcome.get("hit") else None
        payload = None if aircraft is None else json.dumps(aircraft, sort_keys=True)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO adsbdb_cache (hex, hit, aircraft_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(hex) DO UPDATE SET
                    hit=excluded.hit,
                    aircraft_json=excluded.aircraft_json,
                    fetched_at=excluded.fetched_at
                """,
                (
                    hex_code,
                    1 if outcome.get("hit") else 0,
                    payload,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            self._conn.commit()

    def stcs_for_hex(self, icao24: str):
        """Installed STC numbers for this hex. Empty when none are stored."""
        hex_code = str(icao24 or "").strip().lower()
        if not hex_code:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT stc_number, title, holder
                FROM airframe_stcs
                WHERE hex = ?
                ORDER BY stc_number
                """,
                (hex_code,),
            ).fetchall()
        return [
            {"number": row["stc_number"], "title": row["title"], "holder": row["holder"]}
            for row in rows
        ]

    def derived(self, take_id: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM derived WHERE take_id=?",
                (take_id,),
            ).fetchone()
        if row is None:
            return None
        return dict(row)

    def take_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM takes").fetchone()
        return int(row[0])

    def take_ids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute("SELECT id FROM takes ORDER BY id").fetchall()
        return [int(row["id"]) for row in rows]

    def stable_icao_hexes(self) -> list[str]:
        """Real 6-hex addresses. A missing derived row counts as ICAO."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT lower(trim(takes.icao24)) AS hex
                FROM takes
                LEFT JOIN derived ON derived.take_id = takes.id
                WHERE COALESCE(derived.addr_non_icao, 0) = 0
                  AND lower(trim(takes.icao24)) GLOB
                    '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'
                ORDER BY hex
                """
            ).fetchall()
        return [str(row["hex"]) for row in rows]

    def cached_aircraft(self, hex_code: str) -> dict | None:
        cached = self._adsbdb_cached(str(hex_code or "").strip().lower())
        if not isinstance(cached, dict) or not cached.get("hit"):
            return None
        aircraft = cached.get("aircraft")
        return aircraft if isinstance(aircraft, dict) else None

    def has_adsbdb_cache(self, hex_code: str) -> bool:
        return self._adsbdb_cached(str(hex_code or "").strip().lower()) is not None

    def list_review_rows(self, limit: int):
        with self._lock:
            rows = self._conn.execute(
                _REVIEW_ROWS + " ORDER BY takes.id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [_finish_review_row(row) for row in rows]

    def review_row(self, take_id: int):
        with self._lock:
            row = self._conn.execute(
                _REVIEW_ROWS + " WHERE takes.id = ?",
                (int(take_id),),
            ).fetchone()
        if row is None:
            return None
        return _finish_review_row(row)

    def replace_review(self, take_id: int, verdict: str, note, reviewed_at: str) -> dict:
        """Store the current verdict. Does not write sbs_lines or derived."""
        with self._lock:
            found = self._conn.execute(
                "SELECT 1 FROM takes WHERE id=?",
                (int(take_id),),
            ).fetchone()
            if found is None:
                raise KeyError(take_id)
            self._conn.execute(
                """
                INSERT INTO reviews (take_id, verdict, note, reviewed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(take_id) DO UPDATE SET
                    verdict=excluded.verdict,
                    note=excluded.note,
                    reviewed_at=excluded.reviewed_at
                """,
                (int(take_id), verdict, note, reviewed_at),
            )
            self._conn.commit()
            row = self._conn.execute(
                """
                SELECT take_id, verdict, note, reviewed_at
                FROM reviews WHERE take_id=?
                """,
                (int(take_id),),
            ).fetchone()
        return dict(row)
