"""Hex to type and engine family via the Virtual Radar standing data."""

from __future__ import annotations

import csv
import io
import json
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from faa_registry import lookup as lookup_faa
from faa_registry import resolve_faa_db_path
from motorid_features.executors import shutdown_executor

_AIRCRAFT_URL = (
    "https://raw.githubusercontent.com/vradarserver/standing-data/main/"
    "aircraft/schema-01/{shard}"
)
_MODEL_URL = (
    "https://raw.githubusercontent.com/vradarserver/standing-data/main/"
    "model-type/schema-01/{letter}.csv"
)
_ADSBDB_URL = "https://api.adsbdb.com/v0/aircraft/{icao}"

_ENGINE_FAMILY = {
    "J": "jet",
    "P": "piston",
    "T": "turboprop",
}
# FAA ENGINE.TYPE codes mapped onto the letters engine_family already understands.
_FAA_ENGINE_CODE = {
    "1": "P",
    "2": "T",
    "3": "T",
    "4": "J",
    "5": "J",
    "6": "J",
    "7": "P",
    "8": "P",
    "11": "P",
}


def engine_family(engine_code: str | None, species_code: str | None) -> str | None:
    species = (species_code or "").strip().upper()
    if species in {"H", "G"}:
        return "helicopter"
    return _ENGINE_FAMILY.get((engine_code or "").strip().upper())


def _faa_engine_family(engine_type_code: object) -> str | None:
    text = str(engine_type_code or "").strip()
    if text.isdigit():
        text = str(int(text))
    letter = _FAA_ENGINE_CODE.get(text)
    if letter is None:
        return None
    return engine_family(letter, None)


def aircraft_shard(icao24: str) -> str:
    hex_code = icao24.strip().upper()
    return f"{hex_code[0]}/{hex_code[0:2]}/{hex_code[0:3]}.csv"


def _rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def fetch_text(url: str, timeout: float = 20.0) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "motorid-pass-builder"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, ""


def _active_model(rows: list[dict[str, str]], type_code: str) -> dict[str, str] | None:
    matches = [row for row in rows if (row.get("ICAO") or "").upper() == type_code.upper()]
    if not matches:
        return None
    active = [row for row in matches if (row.get("IsActive") or "") == "1"]
    return active[0] if active else matches[0]


def _aircraft_row(rows: list[dict[str, str]], icao24: str) -> dict[str, str] | None:
    target = icao24.strip().upper()
    for row in rows:
        if (row.get("ICAO") or "").upper() == target:
            return row
    return None


def unresolved_hexes(rows: list[dict]) -> list[str]:
    """Hexes that still need a family lookup, in first-seen order."""
    hexes: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if row.get("label_resolved"):
            continue
        text = str(row.get("icao24") or "")
        key = text.strip().upper()
        if key in seen:
            continue
        seen.add(key)
        hexes.append(text)
    return hexes


def _store_fetch(
    url: str,
    fetch,
    cache: dict[str, str],
    statuses: dict[str, int],
    lock: threading.Lock | None,
) -> tuple[str, int | None]:
    """Return the cached body and the HTTP status when this call stores it."""
    if lock is None:
        if url in cache:
            return cache[url], None
        status, body = fetch(url)
        stored = body if status == 200 else ""
        cache[url] = stored
        statuses[url] = status
        return stored, status
    with lock:
        if url in cache:
            return cache[url], None
    status, body = fetch(url)
    stored = body if status == 200 else ""
    with lock:
        if url in cache:
            return cache[url], None
        cache[url] = stored
        statuses[url] = status
        return stored, status


def _store_success(
    url: str,
    fetch,
    cache: dict[str, str],
    lock: threading.Lock | None,
) -> tuple[str | None, int | None]:
    """Cache an HTTP 200 body. A non-200 response is not stored, so a later run retries.

    A cache hit returns (body, None). A fresh 200 returns (body, 200).
    A non-200 returns (None, status).
    """
    if lock is None:
        if url in cache:
            return cache[url], None
        status, body = fetch(url)
        if status == 200:
            cache[url] = body
            return body, status
        return None, status
    with lock:
        if url in cache:
            return cache[url], None
    status, body = fetch(url)
    if status != 200:
        return None, status
    with lock:
        if url in cache:
            return cache[url], None
        cache[url] = body
        return body, status


def _directory_miss_error(
    standing_body: str | None,
    standing_status: int | None,
    adsb_body: str | None,
    adsb_status: int | None,
) -> str:
    """Confirmed misses use the directory text. A failed download keeps its HTTP status."""
    if standing_body is not None and adsb_body is not None:
        return "hex not in standing data or adsbdb"
    if standing_body is None and standing_status is not None:
        return f"standing data HTTP {standing_status}"
    if adsb_body is None and adsb_status is not None:
        return f"adsbdb HTTP {adsb_status}"
    return "hex not in standing data or adsbdb"


def _cached_rows(
    url: str,
    body: str | None,
    parsed: dict[str, list[dict[str, str]]] | None,
    lock: threading.Lock | None,
) -> list[dict[str, str]]:
    """Parse a downloaded CSV once. The stamp pass must not parse it again per take."""
    if not body:
        return []
    if parsed is None:
        return _rows(body)
    if lock is None:
        cached = parsed.get(url)
        if cached is None:
            cached = _rows(body)
            parsed[url] = cached
        return cached
    with lock:
        cached = parsed.get(url)
    if cached is not None:
        return cached
    fresh = _rows(body)
    with lock:
        parsed.setdefault(url, fresh)
        return parsed[url]


def _faa_record(
    hex_code: str,
    faa_cache: dict[str, dict | None] | None,
    lock: threading.Lock | None,
) -> dict | None:
    """Open the FAA index once per hex. The stamp pass repeats every take."""
    key = hex_code.strip().upper()
    if faa_cache is not None:
        if lock is None:
            if key in faa_cache:
                return faa_cache[key]
        else:
            with lock:
                if key in faa_cache:
                    return faa_cache[key]
    record = lookup_faa(resolve_faa_db_path(), key)
    if faa_cache is None:
        return record
    if lock is None:
        faa_cache[key] = record
        return record
    with lock:
        faa_cache.setdefault(key, record)
        return faa_cache[key]


def _apply_faa_hit(
    result: dict[str, object],
    hex_code: str,
    faa_cache: dict[str, dict | None] | None = None,
    lock: threading.Lock | None = None,
) -> bool:
    """Fill a directory miss from the local FAA index. A missing file or hex leaves the error."""
    record = _faa_record(hex_code, faa_cache, lock)
    if not record:
        return False
    family = _faa_engine_family(record.get("engine_type_code"))
    if family is None:
        return False
    registration = record.get("reg")
    manufacturer = record.get("mfr")
    model = record.get("model")
    result["lookup_registration"] = registration or None
    result["lookup_manufacturer"] = str(manufacturer).strip() if manufacturer else None
    result["lookup_model"] = str(model).strip() if model else None
    result["lookup_engine_code"] = record.get("engine_type_code")
    result["engine_family"] = family
    result["label_resolved"] = 1
    result["lookup_error"] = None
    return True


def _note_model_http_error(
    url: str,
    fetched_status: int | None,
    statuses: dict[str, int],
    reported: set[str],
    result: dict[str, object],
) -> None:
    """The first row to need a failed model table records the HTTP status.

    Later rows for that same URL keep the older "not in model table" error.
    A warm cache still follows that row order.
    """
    if fetched_status is not None:
        if fetched_status != 200 and result["lookup_error"] is None:
            result["lookup_error"] = f"model type HTTP {fetched_status}"
        reported.add(url)
        return
    status = statuses.get(url)
    if status is None or url in reported:
        return
    reported.add(url)
    if status != 200 and result["lookup_error"] is None:
        result["lookup_error"] = f"model type HTTP {status}"


def lookup_one(
    icao24: str,
    fetch,
    cache: dict[str, str],
    *,
    lock: threading.Lock | None = None,
    statuses: dict[str, int] | None = None,
    reported: set[str] | None = None,
    parsed: dict[str, list[dict[str, str]]] | None = None,
    faa_cache: dict[str, dict | None] | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "lookup_registration": None,
        "lookup_icao_type": None,
        "lookup_manufacturer": None,
        "lookup_model": None,
        "lookup_operator": None,
        "lookup_engine_code": None,
        "lookup_species": None,
        "engine_family": None,
        "label_resolved": 0,
        "lookup_error": None,
    }
    if statuses is None:
        statuses = {}
    if reported is None:
        reported = set()
    hex_code = (icao24 or "").strip().upper()
    if len(hex_code) < 3:
        result["lookup_error"] = "icao24 too short"
        return result
    shard = aircraft_shard(hex_code)
    shard_url = _AIRCRAFT_URL.format(shard=shard)
    shard_body, shard_status = _store_success(shard_url, fetch, cache, lock)
    aircraft = (
        _aircraft_row(_cached_rows(shard_url, shard_body, parsed, lock), hex_code) if shard_body else None
    )
    adsb_body: str | None = None
    adsb_status: int | None = None
    if aircraft is None:
        adsb_url = _ADSBDB_URL.format(icao=hex_code.lower())
        adsb_body, adsb_status = _store_success(adsb_url, fetch, cache, lock)
        aircraft_json: dict = {}
        if adsb_body:
            try:
                payload = json.loads(adsb_body)
                aircraft_json = payload.get("response", {}).get("aircraft", {}) or {}
            except json.JSONDecodeError:
                aircraft_json = {}
        if aircraft_json:
            aircraft = {
                "Registration": aircraft_json.get("registration") or "",
                "ModelICAO": aircraft_json.get("icao_type") or "",
                "Manufacturer": aircraft_json.get("manufacturer") or "",
                "Model": aircraft_json.get("type") or "",
                "Operator": aircraft_json.get("registered_owner") or "",
            }
    if aircraft is None:
        result["lookup_error"] = _directory_miss_error(shard_body, shard_status, adsb_body, adsb_status)
        _apply_faa_hit(result, hex_code, faa_cache, lock)
        return result
    type_code = (aircraft.get("ModelICAO") or "").strip()
    result["lookup_registration"] = (aircraft.get("Registration") or "").strip() or None
    result["lookup_icao_type"] = type_code or None
    result["lookup_manufacturer"] = (aircraft.get("Manufacturer") or "").strip() or None
    result["lookup_model"] = (aircraft.get("Model") or "").strip() or None
    result["lookup_operator"] = (aircraft.get("Operator") or "").strip() or None
    if not type_code:
        result["lookup_error"] = "no ICAO type code"
        return result
    letter = type_code[0].upper()
    model_url = _MODEL_URL.format(letter=letter)
    model_body, fetched_status = _store_fetch(model_url, fetch, cache, statuses, lock)
    _note_model_http_error(model_url, fetched_status, statuses, reported, result)
    model = _active_model(_cached_rows(model_url, model_body, parsed, lock), type_code) if model_body else None
    if model is None:
        if result["lookup_error"] is None:
            result["lookup_error"] = f"type {type_code} not in model table"
        return result
    engine_code = (model.get("EngineTypeCode") or "").strip() or None
    species = (model.get("SpeciesCode") or "").strip() or None
    result["lookup_engine_code"] = engine_code
    result["lookup_species"] = species
    family = engine_family(engine_code, species)
    result["engine_family"] = family
    if family is None:
        result["lookup_error"] = f"unmapped engine {engine_code or ''} species {species or ''}".strip()
        return result
    result["label_resolved"] = 1
    result["lookup_error"] = None
    return result


def _stamp_lookups(
    rows: list[dict],
    fetch,
    cache: dict[str, str],
    statuses: dict[str, int],
    reported: set[str],
    parsed: dict[str, list[dict[str, str]]],
    faa_cache: dict[str, dict | None],
    on_apply=None,
) -> None:
    total = len(rows)
    for index, row in enumerate(rows, start=1):
        found = lookup_one(
            str(row.get("icao24") or ""),
            fetch,
            cache,
            statuses=statuses,
            reported=reported,
            parsed=parsed,
            faa_cache=faa_cache,
        )
        row.update(found)
        if on_apply is not None:
            on_apply(index, total, str(row.get("icao24") or ""))


def apply_lookups(
    rows: list[dict],
    fetch=fetch_text,
    on_progress=None,
    on_apply=None,
    workers: int | None = None,
) -> None:
    """Look up each row. `workers` above 1 fetches unresolved hexes on threads first.

    The thread pool finishes before results are written, in row order, so a
    parallel run matches the serial lookup. Progress events may finish out of
    order; row fields do not depend on that order.
    """
    cache: dict[str, str] = {}
    statuses: dict[str, int] = {}
    reported: set[str] = set()
    parsed: dict[str, list[dict[str, str]]] = {}
    faa_cache: dict[str, dict | None] = {}
    hexes = unresolved_hexes(rows)
    worker_count = 1 if not hexes or workers is None else max(1, min(int(workers), len(hexes)))
    if worker_count > 1:
        lock = threading.Lock()

        def warm(hex_code: str) -> str:
            lookup_one(
                hex_code,
                fetch,
                cache,
                lock=lock,
                statuses=statuses,
                parsed=parsed,
                faa_cache=faa_cache,
            )
            return hex_code.strip().upper()

        executor = ThreadPoolExecutor(max_workers=worker_count)
        failed = False
        try:
            waiting = [executor.submit(warm, hex_code) for hex_code in hexes]
            done = 0
            total = len(hexes)
            for future in as_completed(waiting):
                hex_code = future.result()
                done += 1
                if on_progress is not None:
                    on_progress(done, total, hex_code)
        except Exception:
            failed = True
            raise
        finally:
            shutdown_executor(executor, failed=failed)
        _stamp_lookups(rows, fetch, cache, statuses, reported, parsed, faa_cache, on_apply)
        return

    total = len(rows)
    for index, row in enumerate(rows, start=1):
        found = lookup_one(
            str(row.get("icao24") or ""),
            fetch,
            cache,
            statuses=statuses,
            reported=reported,
            parsed=parsed,
            faa_cache=faa_cache,
        )
        row.update(found)
        if on_progress is not None:
            on_progress(index, total, str(row.get("icao24") or ""))
