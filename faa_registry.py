"""Offline FAA releasable-aircraft index. Hex is the key.

Build reads MASTER.txt, ACFTREF.txt, and ENGINE.txt out of the nightly zip.
It does not download that zip, and it does not read DOCINDEX.txt as the
installed motor. A missing index file is a lookup miss, not an error.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sqlite3
import sys
import zipfile

from adsbdb import enabled as adsbdb_enabled
from adsbdb import fetch_aircraft

_MASTER = "MASTER.txt"
_ACFTREF = "ACFTREF.txt"
_ENGINE = "ENGINE.txt"

_MASTER_FIELDS = (
    "N-NUMBER",
    "SERIAL NUMBER",
    "MFR MDL CODE",
    "ENG MFR MDL",
    "YEAR MFR",
    "STATUS CODE",
    "MODE S CODE HEX",
)
_ACFTREF_FIELDS = (
    "CODE",
    "MFR",
    "MODEL",
    "NO-ENG",
    "NO-SEATS",
    "AC-WEIGHT",
    "TC-DATA-SHEET",
    "TC-DATA-HOLDER",
)
_ENGINE_FIELDS = ("CODE", "MFR", "MODEL", "TYPE", "HORSEPOWER", "THRUST")

# ardata.pdf ENGINE.TYPE. The set is exactly these codes; anything else keeps
# the raw code and is not given a made-up name.
_ENGINE_TYPE_LABELS = {
    "1": "reciprocating",
    "2": "turbo-prop",
    "3": "turbo-shaft",
    "4": "turbo-jet",
    "5": "turbo-fan",
    "6": "ramjet",
    "7": "2 cycle",
    "8": "4 cycle",
    "9": "unknown",
    "10": "electric",
    "11": "rotary",
}
_HP_TYPES = frozenset({"1", "2", "3", "7", "8"})
_THRUST_TYPES = frozenset({"4", "5", "6"})

if set(_ENGINE_TYPE_LABELS) != {str(code) for code in range(1, 12)}:
    raise RuntimeError("ENGINE.TYPE map must be exactly ardata.pdf codes 1-11")

_SCHEMA = """
CREATE TABLE faa_aircraft (
    mode_s_hex TEXT PRIMARY KEY,
    n_number TEXT,
    serial_number TEXT,
    mfr_mdl_code TEXT,
    eng_mfr_mdl TEXT,
    year_mfr TEXT,
    status_code TEXT,
    mfr TEXT,
    model TEXT,
    no_eng INTEGER,
    no_seats INTEGER,
    ac_weight TEXT,
    tc_data_sheet TEXT,
    tc_data_holder TEXT,
    engine_mfr TEXT,
    engine_model TEXT,
    engine_type_code TEXT,
    horsepower INTEGER,
    thrust_lb INTEGER
)
"""

_INSERT = """
INSERT INTO faa_aircraft (
    mode_s_hex, n_number, serial_number, mfr_mdl_code, eng_mfr_mdl, year_mfr,
    status_code, mfr, model, no_eng, no_seats, ac_weight, tc_data_sheet,
    tc_data_holder, engine_mfr, engine_model, engine_type_code, horsepower,
    thrust_lb
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def faa_db_destination(environ=None, cwd=None) -> str:
    """Where build writes. MOTORID_FAA_DB when set, otherwise faa_registry.sqlite in cwd."""
    env = os.environ if environ is None else environ
    base = os.getcwd() if cwd is None else cwd
    raw = env.get("MOTORID_FAA_DB")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    return os.path.join(base, "faa_registry.sqlite")


# Same folder as catalog.DATA_RECORDING_DIR. Kept here so this module does not
# import catalog while catalog imports lookup from here.
SSD_FAA_DB = "/mnt/ssd/motorID_data/faa_registry.sqlite"


def resolve_faa_db_path(environ=None, cwd=None, ssd_path=None) -> str:
    """Index to open. The configured file when it exists, otherwise the SSD copy, then cwd.

    The geofence unit sets MOTORID_FAA_DB. A shell does not inherit that, so an
    unset variable still opens the SSD index when that file is connected. A
    missing file means that disk is not mounted, so lookup uses the working
    directory. ssd_path is the candidate to stat; tests pass a temporary file.
    """
    env = os.environ if environ is None else environ
    base = os.getcwd() if cwd is None else cwd
    fallback = os.path.join(base, "faa_registry.sqlite")
    raw = env.get("MOTORID_FAA_DB")
    if raw is not None and str(raw).strip():
        chosen = str(raw).strip()
        if os.path.isfile(chosen):
            return chosen
        return fallback
    ssd = SSD_FAA_DB if ssd_path is None else ssd_path
    if ssd and os.path.isfile(ssd):
        return ssd
    return fallback


def decode_engine_type(code):
    """Return (label, code) for ardata.pdf types 1-11.

    Unknown codes return (None, raw code). Empty input returns (None, None).
    The raw code is not replaced with an invented label.
    """
    text = _text(code)
    if text is None:
        return None, None
    key = str(int(text)) if text.isdigit() else text
    label = _ENGINE_TYPE_LABELS.get(key)
    if label is None:
        return None, key
    return label, key


def build(zip_path: str, db_path: str) -> int:
    """Load the three FAA files into sqlite, one row per hex. Replaces db_path."""
    rows = _joined_rows(zip_path)
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN")
        conn.execute("DROP TABLE IF EXISTS faa_aircraft")
        conn.execute(_SCHEMA)
        conn.executemany(_INSERT, rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return len(rows)


def lookup(db_path, icao24):
    """Joined record for this hex, or None if the index or the hex is absent.

    Hex match is case-insensitive. Does not create db_path.
    """
    if not db_path or not os.path.isfile(db_path):
        return None
    hex_code = _text(icao24)
    if hex_code is None:
        return None
    hex_code = hex_code.lower()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = None
    try:
        row = conn.execute(
            "SELECT * FROM faa_aircraft WHERE mode_s_hex = ?",
            (hex_code,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return _record(row)


def backfill(catalog, type_table: dict) -> tuple[int, int]:
    """Rewrite derived rows from the local FAA index and cached adsbdb data.

    Does not call the network. Uses recompute_derived, which is cache-only.
    Returns (takes rewritten, registry hits).
    """
    count = 0
    hits = 0
    for take_id in catalog.take_ids():
        row = catalog.recompute_derived(take_id, type_table)
        catalog.upsert_derived(take_id, row)
        count += 1
        if row.get("registry_hit"):
            hits += 1
    return count, hits


def backfill_photos(catalog, fetch) -> tuple[int, int]:
    """Fetch one adsbdb aircraft record per stable hex. Return (fetched, skipped).

    A dict outcome is cached, including an authoritative miss. None is a
    transient failure and is not stored, so a later run can retry that hex.
    """
    fetched = 0
    skipped = 0
    for hex_code in catalog.stable_icao_hexes():
        if catalog.has_adsbdb_cache(hex_code):
            skipped += 1
            continue
        outcome = fetch(hex_code)
        if not isinstance(outcome, dict):
            continue
        catalog._adsbdb_store(hex_code, outcome)
        fetched += 1
    return fetched, skipped


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build the offline FAA registry index")
    sub = parser.add_subparsers(dest="command", required=True)
    build_cmd = sub.add_parser("build", help="Load ReleasableAircraft.zip into sqlite")
    build_cmd.add_argument("zip_path")
    build_cmd.add_argument("--db", dest="db_path", default=None)
    backfill_cmd = sub.add_parser(
        "backfill",
        help="Rewrite derived rows from the local FAA index",
    )
    backfill_cmd.add_argument(
        "--photos",
        action="store_true",
        help="Cache one adsbdb aircraft record per stable hex when MOTORID_ADSBDB=1",
    )
    args = parser.parse_args(argv)
    if args.command == "build":
        return _cmd_build(args)
    if args.command == "backfill":
        return _cmd_backfill(args)
    print(f"faa_registry: unknown command {args.command}", file=sys.stderr)
    return 2


def _cmd_build(args) -> int:
    db_path = args.db_path or faa_db_destination()
    try:
        count = build(args.zip_path, db_path)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"faa_registry: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {count} aircraft to {db_path}")
    return 0


def _cmd_backfill(args) -> int:
    # catalog imports faa_registry.lookup, so Catalog is imported here to avoid a cycle at load.
    from catalog import Catalog, resolve_db_path
    from type_designator import load_type_table

    index = resolve_faa_db_path()
    catalog_path = resolve_db_path()
    if not os.path.isfile(index):
        print(f"faa index missing: {index}", file=sys.stderr)
        print(
            "Backfill did not rewrite takes. "
            "Set MOTORID_FAA_DB to the SSD index, or put faa_registry.sqlite in this directory.",
            file=sys.stderr,
        )
        return 1
    print(f"faa index: {index}")
    print(f"catalog: {catalog_path}")
    catalog = Catalog(catalog_path, faa_db_path=index)
    try:
        if args.photos:
            if not adsbdb_enabled():
                print("photos skipped; MOTORID_ADSBDB is off")
            else:
                fetched, skipped = backfill_photos(catalog, fetch_aircraft)
                print(f"fetched {fetched} aircraft, skipped {skipped}")
        count, hits = backfill(catalog, load_type_table())
    finally:
        catalog.close()
    hit_word = "registry hit" if hits == 1 else "registry hits"
    print(f"rewrote {count} takes, {hits} {hit_word}")
    return 0


def _joined_rows(zip_path: str):
    if not os.path.isfile(zip_path):
        raise OSError(f"zip not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"not a zip file: {zip_path}")
    with zipfile.ZipFile(zip_path) as archive:
        master = _table(archive, _MASTER, _MASTER_FIELDS)
        aircraft = _by_code(archive, _ACFTREF, _ACFTREF_FIELDS)
        engines = _by_code(archive, _ENGINE, _ENGINE_FIELDS)
    by_hex = {}
    for item in master:
        hex_code = _text(item.get("MODE S CODE HEX"))
        if hex_code is None:
            continue
        by_hex[hex_code.lower()] = item
    rows = []
    for hex_code, item in by_hex.items():
        craft = aircraft.get(item.get("MFR MDL CODE") or "", {})
        engine = engines.get(item.get("ENG MFR MDL") or "", {})
        _, type_code = decode_engine_type(engine.get("TYPE"))
        rows.append(
            (
                hex_code,
                _text(item.get("N-NUMBER")),
                _text(item.get("SERIAL NUMBER")),
                _text(item.get("MFR MDL CODE")),
                _text(item.get("ENG MFR MDL")),
                _text(item.get("YEAR MFR")),
                _text(item.get("STATUS CODE")),
                _text(craft.get("MFR")),
                _text(craft.get("MODEL")),
                _count(craft.get("NO-ENG")),
                _count(craft.get("NO-SEATS")),
                _text(craft.get("AC-WEIGHT")),
                _text(craft.get("TC-DATA-SHEET")),
                _text(craft.get("TC-DATA-HOLDER")),
                _text(engine.get("MFR")),
                _text(engine.get("MODEL")),
                type_code,
                _measure(engine.get("HORSEPOWER"), type_code in _HP_TYPES),
                _measure(engine.get("THRUST"), type_code in _THRUST_TYPES),
            )
        )
    return rows


def _record(row) -> dict:
    n_number = row["n_number"]
    type_code = row["engine_type_code"]
    label, raw = decode_engine_type(type_code)
    if label is None:
        engine_type = raw
    else:
        engine_type = label
    return {
        "mode_s_hex": row["mode_s_hex"],
        "n_number": n_number,
        "reg": None if not n_number else "N" + n_number,
        "serial_number": row["serial_number"],
        "mfr_mdl_code": row["mfr_mdl_code"],
        "eng_mfr_mdl": row["eng_mfr_mdl"],
        "year_mfr": row["year_mfr"],
        "status_code": row["status_code"],
        "mfr": row["mfr"],
        "model": row["model"],
        "no_eng": row["no_eng"],
        "no_seats": row["no_seats"],
        "ac_weight": row["ac_weight"],
        "tc_data_sheet": row["tc_data_sheet"],
        "tc_data_holder": row["tc_data_holder"],
        "engine_mfr": row["engine_mfr"],
        "engine_model": row["engine_model"],
        "engine_type_code": type_code,
        "engine_type": engine_type,
        "horsepower": row["horsepower"],
        "thrust_lb": row["thrust_lb"],
    }


def _by_code(archive, filename: str, fields):
    found = {}
    for item in _table(archive, filename, fields):
        code = item.get("CODE") or ""
        if code:
            found[code] = item
    return found


def _table(archive, filename: str, fields):
    text = _member_text(archive, filename)
    rows = _csv_rows(text)
    if not rows:
        raise ValueError(f"{filename} has no header row")
    header = rows[0]
    if header and header[0].startswith("\ufeff"):
        header[0] = header[0].lstrip("\ufeff")
    index = {}
    for pos, name in enumerate(header):
        if name and name not in index:
            index[name] = pos
    missing = [name for name in fields if name not in index]
    if missing:
        raise ValueError(f"{filename} missing columns: {', '.join(missing)}")
    parsed = []
    for row in rows[1:]:
        parsed.append({name: _cell(row, index, name) for name in fields})
    return parsed


def _member_text(archive, filename: str) -> str:
    target = filename.lower()
    for info in archive.infolist():
        if info.is_dir():
            continue
        if os.path.basename(info.filename).lower() != target:
            continue
        return _decode(archive.read(info))
    raise ValueError(f"{filename} not in zip")


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _csv_rows(text: str):
    reader = csv.reader(io.StringIO(text))
    rows = []
    for row in reader:
        stripped = [cell.strip() for cell in row]
        if any(stripped):
            rows.append(stripped)
    return rows


def _cell(row, index, name: str) -> str:
    pos = index[name]
    if pos >= len(row):
        return ""
    return row[pos]


def _text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _count(value):
    text = _text(value)
    if text is None or not text.isdigit():
        return None
    return int(text)


def _measure(value, keep: bool):
    if not keep:
        return None
    number = _count(value)
    if number is None or number == 0:
        return None
    return number


if __name__ == "__main__":
    raise SystemExit(main())
