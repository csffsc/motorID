"""Build the pass table, audio frames, and quality report."""

import csv
import json
import multiprocessing
import os
import sqlite3
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from motorid_features.audio import measure, read_wav
from motorid_features.constants import AUDIO_COLUMNS, LABEL_COLUMNS, SBS_AGG_STATS
from motorid_features.executors import shutdown_executor
from motorid_features.labels import apply_lookups, unresolved_hexes
from motorid_features.progress import Progress
from motorid_features.report import render
from motorid_features.telemetry import (
    build_row,
    estimate_clock_offset_s,
    filename_raw_delta_s,
    numeric_field_order,
    parse_time,
    snapshot_key_order,
    wav_start_utc,
)
from motorid_features.train_gate import training_block_reason

_TRANSIENT = "slant_series"
_FRAME_COLUMNS = [
    "take_id",
    "t_s",
    "rms",
    "band_20_200",
    "band_200_1000",
    "band_1k_4k",
    "band_4k_8k",
]


def profile_database(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    counts: dict[str, int] = {}
    for name in names:
        if not name.replace("_", "").isalnum():
            continue
        counts[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
    return counts


def _load(conn: sqlite3.Connection) -> tuple[list[dict], dict, dict, dict, dict]:
    takes = [dict(row) for row in conn.execute("SELECT * FROM takes ORDER BY id")]
    lines: dict[int, list[dict]] = defaultdict(list)
    query = "SELECT id, take_id, recv_at, msg_type, parsed_json FROM sbs_lines ORDER BY take_id, id"
    for row in conn.execute(query):
        parsed = None
        if row["parsed_json"]:
            parsed = json.loads(row["parsed_json"])
        lines[row["take_id"]].append(
            {
                "id": row["id"],
                "recv_at": parse_time(row["recv_at"]),
                "msg_type": row["msg_type"],
                "parsed": parsed,
            }
        )
    snapshots = {}
    for row in conn.execute("SELECT take_id, pulled_at, payload_json FROM aircraft_json_snapshots ORDER BY id"):
        snapshots[row["take_id"]] = json.loads(row["payload_json"])
    derived = {
        row["take_id"]: dict(row)
        for row in conn.execute("SELECT * FROM derived")
    }
    reviews = {}
    if "reviews" in profile_database(conn):
        reviews = {row["take_id"]: dict(row) for row in conn.execute("SELECT * FROM reviews")}
    return takes, lines, snapshots, derived, reviews


def resolve_wav(wav_path: str | None, db_dir: Path, wav_dir: Path | None = None) -> Path | None:
    if not wav_path:
        return None
    direct = Path(wav_path)
    if direct.is_file():
        return direct
    name = direct.name
    folders: list[Path] = []
    if wav_dir is not None:
        folders.append(Path(wav_dir))
    folders.extend(
        (
            db_dir,
            Path.cwd(),
            db_dir / "recordings",
            db_dir / "recording",
            Path.cwd() / "recordings",
            Path.cwd() / "recording",
        )
    )
    seen: set[Path] = set()
    for folder in folders:
        if folder in seen:
            continue
        seen.add(folder)
        candidate = folder / name
        if candidate.is_file():
            return candidate
    return None


def _pass_columns(numeric_fields: list[str], snapshot_keys: list[str]) -> list[str]:
    columns = [
        "take_id",
        "started_at",
        "icao24",
        "wav_path",
        "wav_resolved",
        "fence_radius_km",
        "altitude_breach_ft",
        "audio_fs",
        "audio_duration_s",
        "audio_device",
        "audio_mean",
        "audio_range",
        "filename_raw_delta_s",
        "filename_clock_offset_s",
        "queue_delay_s",
        "callsign",
        "reg",
        "icao_type",
        "category",
        "addr_non_icao",
        "manufacturer",
        "model",
        "submodel",
        "lookup_hit",
        "verdict",
        "note",
        "reviewed_at",
    ]
    columns.extend(f"snap_{key}" for key in snapshot_keys)
    columns.extend(
        [
            "sbs_t_start",
            "sbs_t_end",
            "sbs_duration_s",
            "sbs_callsign",
            "sbs_addr_non_icao",
            "sbs_msg_other",
        ]
    )
    columns.extend(f"sbs_msg_{index}" for index in range(1, 9))
    columns.extend(
        [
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
        ]
    )
    for name in numeric_fields:
        columns.extend(f"sbs_{name}_{stat}" for stat in SBS_AGG_STATS)
    columns.extend(AUDIO_COLUMNS)
    columns.extend(LABEL_COLUMNS)
    return columns


def _sql_type(value: object) -> str:
    if isinstance(value, bool):
        return "INTEGER"
    if isinstance(value, (int, np.integer)):
        return "INTEGER"
    if isinstance(value, (float, np.floating)):
        return "REAL"
    return "TEXT"


def _column_types(rows: list[dict], columns: list[str]) -> dict[str, str]:
    types: dict[str, str] = {}
    for name in columns:
        chosen = "TEXT"
        for row in rows:
            value = row.get(name)
            if value is None:
                continue
            kind = _sql_type(value)
            if kind == "REAL":
                chosen = "REAL"
                break
            if kind == "INTEGER" and chosen == "TEXT":
                chosen = "INTEGER"
        types[name] = chosen
    return types


def _adapt(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, (np.floating, float)):
        number = float(value)
        if np.isnan(number):
            return None
        return number
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (bool, int, str)):
        return value
    return str(value)


def _write_sqlite(
    path: Path,
    rows: list[dict],
    frames: list[dict],
    columns: list[str],
    progress: Progress | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        types = _column_types(rows, columns)
        declared = ", ".join(f'"{name}" {types[name]}' for name in columns)
        conn.execute(f"CREATE TABLE passes ({declared})")
        placeholders = ", ".join("?" for _ in columns)
        quoted = ", ".join(f'"{name}"' for name in columns)
        _executemany_progress(
            conn,
            f"INSERT INTO passes ({quoted}) VALUES ({placeholders})",
            [tuple(_adapt(row.get(name)) for name in columns) for row in rows],
            progress,
            "writing passes",
        )
        frame_decl = "take_id INTEGER, t_s REAL, rms REAL, band_20_200 REAL, band_200_1000 REAL, band_1k_4k REAL, band_4k_8k REAL"
        conn.execute(f"CREATE TABLE audio_frames ({frame_decl})")
        if frames:
            _executemany_progress(
                conn,
                f"INSERT INTO audio_frames ({', '.join(_FRAME_COLUMNS)}) VALUES ({', '.join('?' for _ in _FRAME_COLUMNS)})",
                [tuple(_adapt(frame[name]) for name in _FRAME_COLUMNS) for frame in frames],
                progress,
                "writing audio frames",
            )
        conn.commit()
    finally:
        conn.close()


def _executemany_progress(
    conn: sqlite3.Connection,
    sql: str,
    values: list[tuple],
    progress: Progress | None,
    title: str,
) -> None:
    total = len(values)
    if progress is not None:
        progress.update(title, 0, total, "")
    step = 5000
    for offset in range(0, total, step):
        chunk = values[offset : offset + step]
        conn.executemany(sql, chunk)
        if progress is not None:
            progress.update(title, min(offset + step, total), total, "")


def _write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({name: _adapt(row.get(name)) for name in columns})


def measure_take_wav(job: tuple) -> tuple[int, list[dict], dict]:
    """Read one wav and measure it. Top-level so a process pool can call it."""
    take_id, wav_path, started_at, queue_delay_s, slant = job
    samples, sample_rate = read_wav(wav_path)
    wav_t0 = wav_start_utc(started_at, queue_delay_s)
    frames, features = measure(samples, sample_rate, int(take_id), wav_t0, slant)
    return int(take_id), frames, features


def configured_worker_count(workers: int | None = None) -> int:
    """Requested workers, or one less than the core count."""
    if workers is None:
        return max(1, (os.cpu_count() or 2) - 1)
    return max(1, int(workers))


def wav_worker_count(job_count: int, workers: int | None = None) -> int:
    """One process per core, leaving one core free. A single wav stays in-process."""
    if job_count <= 1:
        return 1
    return max(1, min(configured_worker_count(workers), job_count))


def _measure_wavs(
    rows: list[dict],
    db_dir: Path,
    wav_dir: Path | None,
    workers: int | None,
    progress: Progress,
) -> list[dict]:
    pending: list[tuple[dict, tuple]] = []
    for row in rows:
        slant = row.pop(_TRANSIENT)
        wav = resolve_wav(row.get("wav_path"), db_dir, wav_dir)
        if wav is None:
            continue
        job = (
            int(row["take_id"]),
            str(wav),
            row.get("started_at"),
            row.get("queue_delay_s"),
            slant,
        )
        pending.append((row, job))
    if not pending:
        return []
    jobs = [job for _row, job in pending]
    worker_count = wav_worker_count(len(jobs), workers)
    title = "measuring wavs" if worker_count == 1 else f"measuring wavs  {worker_count} workers"
    progress.update(title, 0, len(jobs), "")
    measured: list[tuple[int, list[dict], dict]] = []
    if worker_count == 1:
        for done, job in enumerate(jobs, start=1):
            measured.append(measure_take_wav(job))
            progress.update(title, done, len(jobs), Path(job[1]).name)
    else:
        context = multiprocessing.get_context("spawn")
        executor = ProcessPoolExecutor(max_workers=worker_count, mp_context=context)
        failed = False
        try:
            waiting = {executor.submit(measure_take_wav, job): job for job in jobs}
            done = 0
            for future in as_completed(waiting):
                measured.append(future.result())
                done += 1
                progress.update(title, done, len(jobs), Path(waiting[future][1]).name)
        except Exception:
            failed = True
            raise
        finally:
            shutdown_executor(executor, failed=failed)
    by_take = {take_id: (take_frames, features) for take_id, take_frames, features in measured}
    frames: list[dict] = []
    for row, job in pending:
        take_frames, features = by_take[job[0]]
        row["wav_resolved"] = 1
        row.update(features)
        frames.extend(take_frames)
    return frames


def build(
    db_path: Path,
    out_dir: Path,
    fetch=None,
    wav_dir: Path | None = None,
    workers: int | None = None,
    progress: Progress | None = None,
) -> dict:
    own_progress = progress is None
    if progress is None:
        progress = Progress()
    progress.update("reading database", 0, 0, db_path.name)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        counts = profile_database(conn)
        takes, lines, snapshots, derived, reviews = _load(conn)
    finally:
        conn.close()
    progress.update("reading database", 1, 1, f"{len(takes)} takes")

    parsed_payloads = [line["parsed"] for group in lines.values() for line in group if line["parsed"]]
    numeric_fields = numeric_field_order(parsed_payloads)
    snapshot_keys = snapshot_key_order(list(snapshots.values()))
    columns = _pass_columns(numeric_fields, snapshot_keys)

    raw_deltas = [
        delta
        for take in takes
        if (delta := filename_raw_delta_s(take["started_at"], take["wav_path"])) is not None
    ]
    clock_offset = estimate_clock_offset_s(raw_deltas)
    rows = [
        build_row(
            take,
            lines.get(take["id"], []),
            snapshots.get(take["id"]),
            derived.get(take["id"]),
            reviews.get(take["id"]),
            clock_offset,
            numeric_fields,
            snapshot_keys,
        )
        for take in takes
    ]

    frames = _measure_wavs(rows, db_path.parent, wav_dir, workers, progress)

    pending_hexes = unresolved_hexes(rows)
    lookup_workers = wav_worker_count(len(pending_hexes), workers) if pending_hexes else 1
    lookup_title = (
        "looking up engine family"
        if lookup_workers == 1
        else f"looking up engine family  {lookup_workers} workers"
    )

    def _lookup_progress(done: int, total: int, hex_code: str) -> None:
        progress.update(lookup_title, done, total, hex_code)

    def _apply_progress(done: int, total: int, hex_code: str) -> None:
        progress.update("applying engine family", done, total, hex_code)

    if fetch is None:
        apply_lookups(
            rows,
            on_progress=_lookup_progress,
            on_apply=_apply_progress,
            workers=lookup_workers,
        )
    else:
        apply_lookups(
            rows,
            fetch=fetch,
            on_progress=_lookup_progress,
            on_apply=_apply_progress,
            workers=lookup_workers,
        )

    progress.update("writing pass table", 0, 1, "passes.sqlite")

    for row in rows:
        for name in columns:
            row.setdefault(name, None)

    out_dir.mkdir(parents=True, exist_ok=True)
    _write_sqlite(out_dir / "passes.sqlite", rows, frames, columns, progress)
    _write_csv(out_dir / "passes.csv", rows, columns)
    reason = training_block_reason(rows)
    report = render(rows, counts, str(db_path), datetime.now(timezone.utc))
    (out_dir / "quality_report.md").write_text(report)
    progress.update("writing pass table", 1, 1, f"{len(rows)} passes, {len(frames)} frames")
    if own_progress:
        progress.close()
    return {
        "takes": len(rows),
        "frames": len(frames),
        "columns": len(columns),
        "training_block_reason": reason,
        "report_path": str(out_dir / "quality_report.md"),
    }
