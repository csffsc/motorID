"""SQLite catalog for training takes. WAV bytes stay on disk; rows are the stream."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from typing import Optional

from derive import build_derived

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
    lookup_hit INTEGER NOT NULL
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
    derived.lookup_hit AS lookup_hit,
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
    def __init__(self, path: str):
        self.path = path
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
            self._conn.executescript(SCHEMA)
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
                    manufacturer, model, submodel, lookup_hit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(take_id) DO UPDATE SET
                    callsign=excluded.callsign,
                    reg=excluded.reg,
                    icao_type=excluded.icao_type,
                    category=excluded.category,
                    addr_non_icao=excluded.addr_non_icao,
                    manufacturer=excluded.manufacturer,
                    model=excluded.model,
                    submodel=excluded.submodel,
                    lookup_hit=excluded.lookup_hit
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
        take = self.take(take_id)
        lines = self.sbs_lines(take_id)
        snap = self.snapshot(take_id)
        row = build_derived(take["icao24"], lines, snap, type_table)
        row["addr_non_icao"] = 1 if row.get("addr_non_icao") else 0
        row["lookup_hit"] = 1 if row.get("lookup_hit") else 0
        return row

    def refresh_derived(self, take_id: int, type_table: dict) -> dict:
        row = self.recompute_derived(take_id, type_table)
        self.upsert_derived(take_id, row)
        return row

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
