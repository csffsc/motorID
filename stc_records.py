"""Offline STC index and Form 337 import. Hex is the key.

build-drs reads a local DRS STC zip. It does not download that zip.
import-337 reads text you already saved, grouped by N-number. It does not
rewrite sbs_lines or derived.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from datetime import datetime, timezone

from catalog import resolve_db_path
from faa_registry import resolve_faa_db_path

_STC_RE = re.compile(
    r"\b(?:SA|ST|SR)\d+[A-Z]{0,3}(?:-[A-Z0-9]{1,4})?\b",
    re.IGNORECASE,
)
_NUMBER_HEADERS = ("stcnumber", "documentnumber", "number")
_HOLDER_HEADERS = ("stcholder", "holder")
_TITLE_HEADERS = ("title", "stctitle", "description")

_INDEX_SCHEMA = """
CREATE TABLE stc_certificates (
    stc_number TEXT PRIMARY KEY,
    holder TEXT,
    title TEXT
)
"""

_AIRFRAME_SCHEMA = """
CREATE TABLE IF NOT EXISTS airframe_stcs (
    hex TEXT NOT NULL,
    stc_number TEXT NOT NULL,
    title TEXT,
    holder TEXT,
    source_name TEXT,
    parsed_at TEXT NOT NULL,
    PRIMARY KEY (hex, stc_number)
)
"""

_INSERT_INDEX = """
INSERT INTO stc_certificates (stc_number, holder, title)
VALUES (?, ?, ?)
"""

_INSERT_AIRFRAME = """
INSERT INTO airframe_stcs (hex, stc_number, title, holder, source_name, parsed_at)
VALUES (?, ?, ?, ?, ?, ?)
"""


def resolve_stc_db_path(environ=None, cwd=None) -> str:
    """MOTORID_STC_DB if set, otherwise stc_index.sqlite in cwd."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_STC_DB")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    base = os.getcwd() if cwd is None else cwd
    return os.path.join(base, "stc_index.sqlite")


def stc_numbers(text: str):
    """STC numbers in text. A document id that is not SA/ST/SR plus digits is ignored."""
    found = []
    seen = set()
    for match in _STC_RE.findall(text or ""):
        number = match.upper()
        if number in seen:
            continue
        seen.add(number)
        found.append(number)
    return found


def build_drs(zip_path: str, db_path: str) -> int:
    """Load certificate number, holder, and title into sqlite. Replaces db_path."""
    rows = _index_rows(zip_path)
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN")
        conn.execute("DROP TABLE IF EXISTS stc_certificates")
        conn.execute(_INDEX_SCHEMA)
        conn.executemany(_INSERT_INDEX, rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return len(rows)


def lookup(db_path, stc_number):
    """Title and holder for this number, or None if the index or the number is absent.

    Does not create db_path. Match is case-insensitive.
    """
    if not db_path or not os.path.isfile(db_path):
        return None
    number = _normalize_number(stc_number)
    if number is None:
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = None
    try:
        row = conn.execute(
            "SELECT stc_number, holder, title FROM stc_certificates WHERE stc_number = ?",
            (number,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return {
        "stc_number": row["stc_number"],
        "holder": row["holder"],
        "title": row["title"],
    }


def import_337(
    directory: str,
    catalog_path: str,
    stc_db_path: str,
    read_pdf=None,
    faa_db_path=None,
) -> dict:
    """Store STC numbers for tails that already have a take, keyed by hex.

    directory holds one folder per N-number (`N382DN/*.txt`). A .pdf is converted
    with pdftotext when that program is on PATH. A file that is not text and has
    no pdftotext is counted and skipped. Does not rewrite sbs_lines or derived.
    """
    if not os.path.isdir(directory):
        raise OSError(f"directory not found: {directory}")
    if not os.path.isfile(catalog_path):
        raise OSError(f"catalog not found: {catalog_path}")
    reader = _pdftotext if read_pdf is None else read_pdf
    faa_path = resolve_faa_db_path() if faa_db_path is None else faa_db_path
    parsed_at = datetime.now(timezone.utc).isoformat()
    by_hex = {}
    skipped = 0
    unmatched = 0
    conn = sqlite3.connect(catalog_path)
    try:
        conn.execute(_AIRFRAME_SCHEMA)
        for folder_name, folder_path in _tail_dirs(directory):
            hexes = _recorded_hexes(conn, folder_name, faa_path)
            if not hexes:
                unmatched += 1
                continue
            numbers, readable, skipped_here = _parse_folder(directory, folder_path, reader)
            skipped += skipped_here
            if not readable:
                continue
            for hex_code in hexes:
                bucket = by_hex.setdefault(hex_code, {})
                for number, source_name in numbers:
                    if number in bucket:
                        continue
                    indexed = lookup(stc_db_path, number)
                    title = None if indexed is None else indexed["title"]
                    holder = None if indexed is None else indexed["holder"]
                    bucket[number] = (title, holder, source_name)
        stored = _replace_airframe_rows(conn, by_hex, parsed_at)
    finally:
        conn.close()
    return {
        "stored": stored,
        "tails": len(by_hex),
        "skipped": skipped,
        "unmatched": unmatched,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Index DRS STC titles and import Form 337 numbers")
    sub = parser.add_subparsers(dest="command", required=True)
    build_cmd = sub.add_parser("build-drs", help="Load a local DRS STC zip into sqlite")
    build_cmd.add_argument("zip_path")
    build_cmd.add_argument("--db", dest="db_path", default=None)
    import_cmd = sub.add_parser("import-337", help="Read saved 337 text and store STC numbers by hex")
    import_cmd.add_argument("directory")
    import_cmd.add_argument("--catalog", dest="catalog_path", default=None)
    import_cmd.add_argument("--stc-db", dest="stc_db_path", default=None)
    args = parser.parse_args(argv)
    try:
        if args.command == "build-drs":
            db_path = args.db_path or resolve_stc_db_path()
            count = build_drs(args.zip_path, db_path)
            print(f"wrote {count} stc rows to {db_path}")
        elif args.command == "import-337":
            catalog_path = args.catalog_path or resolve_db_path()
            stc_db_path = args.stc_db_path or resolve_stc_db_path()
            result = import_337(args.directory, catalog_path, stc_db_path)
            print(
                f"stored {result['stored']} stc numbers for {result['tails']} tails, "
                f"skipped {result['skipped']} unreadable files"
            )
        else:
            raise ValueError(f"unknown command: {args.command}")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"stc_records: {exc}", file=sys.stderr)
        return 1
    return 0


def _index_rows(zip_path: str):
    if not os.path.isfile(zip_path):
        raise OSError(f"zip not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"not a zip file: {zip_path}")
    found = {}
    with zipfile.ZipFile(zip_path) as archive:
        members = [
            info
            for info in archive.infolist()
            if not info.is_dir() and not os.path.basename(info.filename).startswith(".")
        ]
        parsed_any = False
        for info in members:
            text = _decode(archive.read(info))
            rows = _csv_records(text)
            if not rows:
                continue
            parsed_any = True
            for item in rows:
                number = item["number"]
                if number is None:
                    continue
                current = found.get(number)
                if current is None:
                    found[number] = (item["holder"], item["title"])
                elif not current[1] and item["title"]:
                    found[number] = (item["holder"] or current[0], item["title"])
        if not parsed_any:
            raise ValueError("no STC table in zip")
    if not found:
        raise ValueError("no STC table in zip")
    return [(number, holder, title) for number, (holder, title) in found.items()]


def _csv_records(text: str):
    rows = _csv_rows(text)
    if not rows:
        return []
    header = rows[0]
    if header and header[0].startswith("\ufeff"):
        header[0] = header[0].lstrip("\ufeff")
    index = {}
    for pos, name in enumerate(header):
        key = _header_key(name)
        if key and key not in index:
            index[key] = pos
    number_key = _first_header(index, _NUMBER_HEADERS)
    if number_key is None:
        return []
    holder_key = _first_header(index, _HOLDER_HEADERS)
    title_key = _title_header(index)
    description_key = index.get("description") if title_key != "description" else None
    parsed = []
    for row in rows[1:]:
        title = None if title_key is None else _text(_cell(row, index, title_key))
        if title is None and description_key is not None:
            title = _text(_cell(row, index, description_key))
        parsed.append(
            {
                "number": _normalize_number(_cell(row, index, number_key)),
                "holder": None if holder_key is None else _text(_cell(row, index, holder_key)),
                "title": title,
            }
        )
    return parsed


def _first_header(index, names):
    for name in names:
        if name in index:
            return name
    return None


def _title_header(index):
    for name in _TITLE_HEADERS:
        if name in index:
            return name
    return None


def _tail_dirs(directory: str):
    names = []
    for name in os.listdir(directory):
        if name.startswith("."):
            continue
        path = os.path.join(directory, name)
        if os.path.isdir(path):
            names.append((name, path))
    names.sort()
    return names


def _replace_airframe_rows(conn, by_hex, parsed_at: str) -> int:
    stored = 0
    try:
        conn.execute("BEGIN")
        for hex_code, bucket in by_hex.items():
            conn.execute("DELETE FROM airframe_stcs WHERE hex = ?", (hex_code,))
            for number, (title, holder, source_name) in bucket.items():
                conn.execute(
                    _INSERT_AIRFRAME,
                    (hex_code, number, title, holder, source_name, parsed_at),
                )
                stored += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stored


def _recorded_hexes(conn, folder_name: str, faa_db_path):
    keys = _reg_keys(folder_name)
    if not keys:
        return []
    found = set(_hexes_for_reg(conn, keys))
    found.update(_hexes_from_faa(conn, keys, faa_db_path))
    return sorted(found)


def _hexes_for_reg(conn, keys):
    placeholders = ", ".join("?" for _ in keys)
    rows = conn.execute(
        f"""
        SELECT DISTINCT lower(takes.icao24) AS hex
        FROM takes
        JOIN derived ON derived.take_id = takes.id
        WHERE upper(derived.reg) IN ({placeholders})
          AND derived.addr_non_icao = 0
        """,
        tuple(sorted(keys)),
    ).fetchall()
    return [row[0] for row in rows if row[0]]


def _hexes_from_faa(conn, keys, faa_db_path):
    if not faa_db_path or not os.path.isfile(faa_db_path):
        return []
    bare = sorted({key[1:] if key.startswith("N") else key for key in keys})
    faa = sqlite3.connect(faa_db_path)
    try:
        placeholders = ", ".join("?" for _ in bare)
        try:
            rows = faa.execute(
                f"""
                SELECT lower(mode_s_hex)
                FROM faa_aircraft
                WHERE upper(n_number) IN ({placeholders})
                """,
                tuple(bare),
            ).fetchall()
        except sqlite3.Error:
            return []
    finally:
        faa.close()
    hexes = [row[0] for row in rows if row[0]]
    if not hexes:
        return []
    placeholders = ", ".join("?" for _ in hexes)
    recorded = conn.execute(
        f"""
        SELECT DISTINCT lower(takes.icao24)
        FROM takes
        JOIN derived ON derived.take_id = takes.id
        WHERE lower(takes.icao24) IN ({placeholders})
          AND derived.addr_non_icao = 0
        """,
        tuple(hexes),
    ).fetchall()
    return [row[0] for row in recorded if row[0]]


def _reg_keys(folder_name: str):
    text = str(folder_name).strip().upper()
    if not text:
        return set()
    keys = {text}
    if text.startswith("N") and len(text) > 1:
        keys.add(text[1:])
    else:
        keys.add("N" + text)
    return keys


def _parse_folder(root: str, folder: str, read_pdf):
    numbers = []
    seen = set()
    readable = False
    skipped = 0
    for path in _iter_files(folder):
        text = _read_file(path, read_pdf)
        if text is None:
            skipped += 1
            continue
        readable = True
        source_name = os.path.relpath(path, root).replace(os.sep, "/")
        for number in stc_numbers(text):
            if number in seen:
                continue
            seen.add(number)
            numbers.append((number, source_name))
    return numbers, readable, skipped


def _iter_files(folder: str):
    found = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            found.append(os.path.join(dirpath, filename))
    return found


def _read_file(path: str, read_pdf):
    if os.path.splitext(path)[1].lower() == ".pdf":
        return read_pdf(path)
    return _read_text(path)


def _read_text(path: str):
    with open(path, "rb") as handle:
        raw = handle.read()
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _pdftotext(path: str):
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "-q", "-layout", path, "-"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _normalize_number(value):
    text = _text(value)
    if text is None:
        return None
    match = _STC_RE.search(text)
    if match is None:
        return None
    return match.group(0).upper()


def _header_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name).lower())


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


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


if __name__ == "__main__":
    raise SystemExit(main())
