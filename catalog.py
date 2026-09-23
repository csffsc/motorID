"""SQLite catalog for training takes. WAV bytes stay on disk; rows are the stream."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional

from adsbdb import apply_aircraft, enabled as adsbdb_enabled, enthusiast_suffix
from derive import address_is_non_icao, build_derived
from faa_registry import lookup as lookup_faa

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
    audio_range REAL
);

CREATE TABLE IF NOT EXISTS sbs_lines (
    id INTEGER PRIMARY KEY,
    take_id INTEGER NOT NULL REFERENCES takes(id),
    recv_at TEXT NOT NULL,
    raw TEXT NOT NULL,
    msg_type TEXT,
    parsed_json TEXT
);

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

CREATE TABLE IF NOT EXISTS adsbdb_jobs (
    hex TEXT PRIMARY KEY,
    requested_at TEXT NOT NULL,
    next_attempt_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS reviews (
    take_id INTEGER PRIMARY KEY REFERENCES takes(id),
    verdict TEXT NOT NULL,
    note TEXT,
    reviewed_at TEXT NOT NULL
);
"""

_REVIEW_ROWS = """
SELECT
    takes.id AS id,
    takes.started_at AS started_at,
    takes.icao24 AS icao24,
    takes.wav_path AS wav_path,
    takes.audio_duration_s AS audio_duration_s,
    takes.audio_mean AS audio_mean,
    takes.audio_range AS audio_range,
    derived.manufacturer AS manufacturer,
    derived.model AS model,
    derived.submodel AS submodel,
    derived.icao_type AS icao_type,
    derived.callsign AS callsign,
    derived.reg AS reg,
    derived.addr_non_icao AS addr_non_icao,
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


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_hex(hex_code: str) -> str:
    return str(hex_code or "").strip().lower()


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


def resolve_db_path(environ=None, cwd=None) -> str:
    """MOTORID_DB if set, otherwise motorid.sqlite in cwd."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_DB")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    base = os.getcwd() if cwd is None else cwd
    return os.path.join(base, "motorid.sqlite")


def wav_catalog_path(printed: str) -> str:
    """Store a basename or a relative path, never a blob and not an absolute path."""
    text = str(printed).strip()
    if os.path.isabs(text):
        return os.path.basename(text)
    return text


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
    def __init__(
        self,
        path: str,
        faa_db_path: str | None = None,
        sqlite_timeout: float = 5.0,
    ):
        self.path = path
        self.faa_db_path = faa_db_path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            path,
            timeout=float(sqlite_timeout),
            check_same_thread=False,
        )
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

    def rollback(self) -> None:
        with self._lock:
            self._conn.rollback()

    def migrate(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            existing = {row[1] for row in self._conn.execute("PRAGMA table_info(derived)")}
            for name, decl in _DERIVED_ADDITIONS:
                if name not in existing:
                    self._conn.execute(f"ALTER TABLE derived ADD COLUMN {name} {decl}")
            self._conn.commit()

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

    def enqueue_adsbdb_for_take(
        self,
        take_id: int,
        requested_at: str | None = None,
    ) -> bool:
        timestamp = _utc_now() if requested_at is None else requested_at
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO adsbdb_jobs (
                    hex, requested_at, next_attempt_at, attempts, last_error
                )
                SELECT lower(trim(takes.icao24)), ?, ?, 0, NULL
                FROM takes
                JOIN derived ON derived.take_id = takes.id
                WHERE takes.id = ?
                  AND derived.addr_non_icao = 0
                  AND NOT EXISTS (
                      SELECT 1
                      FROM adsbdb_cache
                      WHERE adsbdb_cache.hex = lower(trim(takes.icao24))
                  )
                ON CONFLICT(hex) DO NOTHING
                """,
                (timestamp, timestamp, int(take_id)),
            )
            self._conn.commit()
        return cursor.rowcount == 1

    def enqueue_missing_adsbdb(self, requested_at: str | None = None) -> int:
        timestamp = _utc_now() if requested_at is None else requested_at
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO adsbdb_jobs (
                    hex, requested_at, next_attempt_at, attempts, last_error
                )
                SELECT DISTINCT lower(trim(takes.icao24)), ?, ?, 0, NULL
                FROM takes
                JOIN derived ON derived.take_id = takes.id
                WHERE derived.addr_non_icao = 0
                  AND NOT EXISTS (
                      SELECT 1
                      FROM adsbdb_cache
                      WHERE adsbdb_cache.hex = lower(trim(takes.icao24))
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM adsbdb_jobs
                      WHERE adsbdb_jobs.hex = lower(trim(takes.icao24))
                  )
                ON CONFLICT(hex) DO NOTHING
                """,
                (timestamp, timestamp),
            )
            self._conn.commit()
        return int(cursor.rowcount)

    def next_adsbdb_job(self, now: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT hex, requested_at, next_attempt_at, attempts, last_error
                FROM adsbdb_jobs
                WHERE next_attempt_at <= ?
                ORDER BY next_attempt_at, requested_at, hex
                LIMIT 1
                """,
                (now,),
            ).fetchone()
        return None if row is None else dict(row)

    def defer_adsbdb_job(
        self,
        hex_code: str,
        attempts: int,
        next_attempt_at: str,
        error: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE adsbdb_jobs
                SET attempts = ?, next_attempt_at = ?, last_error = ?
                WHERE hex = ?
                """,
                (
                    int(attempts),
                    next_attempt_at,
                    error,
                    _normalize_hex(hex_code),
                ),
            )
            self._conn.commit()

    def delete_adsbdb_job(self, hex_code: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM adsbdb_jobs WHERE hex = ?",
                (_normalize_hex(hex_code),),
            )
            self._conn.commit()

    def take_ids_for_hex(self, hex_code: str) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT takes.id
                FROM takes
                JOIN derived ON derived.take_id = takes.id
                WHERE lower(trim(takes.icao24)) = ?
                  AND derived.addr_non_icao = 0
                ORDER BY takes.id
                """,
                (_normalize_hex(hex_code),),
            ).fetchall()
        return [int(row["id"]) for row in rows]

    def has_real_icao_take(self, hex_code: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1
                FROM takes
                JOIN derived ON derived.take_id = takes.id
                WHERE lower(trim(takes.icao24)) = ?
                  AND derived.addr_non_icao = 0
                LIMIT 1
                """,
                (_normalize_hex(hex_code),),
            ).fetchone()
        return row is not None

    def non_icao_take_ids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT take_id
                FROM derived
                WHERE addr_non_icao = 1
                ORDER BY take_id
                """
            ).fetchall()
        return [int(row["take_id"]) for row in rows]

    def recompute_derived(self, take_id: int, type_table: dict) -> dict:
        """Pure join of the rows already stored. Does not write."""
        return self._compose_derived(take_id, type_table)

    def refresh_derived(self, take_id: int, type_table: dict) -> dict:
        row = self._compose_derived(take_id, type_table)
        self.upsert_derived(take_id, row)
        return row

    def _compose_derived(self, take_id: int, type_table: dict) -> dict:
        take = self.take(take_id)
        lines = self.sbs_lines(take_id)
        snap = self.snapshot(take_id)
        non_icao = address_is_non_icao(take["icao24"], lines)
        registry = None
        if self.faa_db_path and not non_icao:
            registry = lookup_faa(self.faa_db_path, take["icao24"])
        faa_model = None if registry is None else registry.get("model")
        row = build_derived(take["icao24"], lines, snap, type_table, registry)
        self._apply_cached_adsbdb(take["icao24"], row, faa_model)
        row["addr_non_icao"] = 1 if row.get("addr_non_icao") else 0
        row["lookup_hit"] = 1 if row.get("lookup_hit") else 0
        row["registry_hit"] = 1 if row.get("registry_hit") else 0
        return row

    def _apply_cached_adsbdb(self, icao24: str, row: dict, faa_model) -> None:
        if not adsbdb_enabled() or row.get("addr_non_icao"):
            return
        cached = self.adsbdb_cached(icao24)
        if not isinstance(cached, dict):
            return
        aircraft = cached.get("aircraft") if cached.get("hit") else None
        needs_identity = not row.get("registry_hit") and not row.get("reg")
        if needs_identity and isinstance(aircraft, dict):
            apply_aircraft(row, aircraft)
        if isinstance(aircraft, dict):
            row["enthusiast_type"] = enthusiast_suffix(faa_model, aircraft.get("type"))

    def adsbdb_cached(self, hex_code: str) -> dict | None:
        with self._lock:
            found = self._conn.execute(
                "SELECT hit, aircraft_json FROM adsbdb_cache WHERE hex = ?",
                (_normalize_hex(hex_code),),
            ).fetchone()
        if found is None:
            return None
        aircraft = None if found["aircraft_json"] is None else json.loads(found["aircraft_json"])
        return {"hit": bool(found["hit"]), "aircraft": aircraft}

    def store_adsbdb_result(self, hex_code: str, outcome: dict) -> None:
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
                    _normalize_hex(hex_code),
                    1 if outcome.get("hit") else 0,
                    payload,
                    _utc_now(),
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

    def list_review_rows(self, limit: int):
        with self._lock:
            rows = self._conn.execute(
                _REVIEW_ROWS + " ORDER BY takes.id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def review_row(self, take_id: int):
        with self._lock:
            row = self._conn.execute(
                _REVIEW_ROWS + " WHERE takes.id = ?",
                (int(take_id),),
            ).fetchone()
        if row is None:
            return None
        return dict(row)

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
