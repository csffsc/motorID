"""Hex to type and engine family via the Virtual Radar standing data."""

from __future__ import annotations

import csv
import io
import json
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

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


def engine_family(engine_code: str | None, species_code: str | None) -> str | None:
    species = (species_code or "").strip().upper()
    if species in {"H", "G"}:
        return "helicopter"
    return _ENGINE_FAMILY.get((engine_code or "").strip().upper())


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
    shard_body, _shard_status = _store_fetch(shard_url, fetch, cache, statuses, lock)
    aircraft = _aircraft_row(_rows(shard_body), hex_code) if shard_body else None
    if aircraft is None:
        adsb_url = _ADSBDB_URL.format(icao=hex_code.lower())
        adsb_body, _adsb_status = _store_fetch(adsb_url, fetch, cache, statuses, lock)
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
        result["lookup_error"] = "hex not in standing data or adsbdb"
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
    model = _active_model(_rows(model_body), type_code) if model_body else None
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
) -> None:
    for row in rows:
        found = lookup_one(
            str(row.get("icao24") or ""),
            fetch,
            cache,
            statuses=statuses,
            reported=reported,
        )
        row.update(found)


def apply_lookups(
    rows: list[dict],
    fetch=fetch_text,
    on_progress=None,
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
    hexes = unresolved_hexes(rows)
    worker_count = 1 if not hexes or workers is None else max(1, min(int(workers), len(hexes)))
    if worker_count > 1:
        lock = threading.Lock()

        def warm(hex_code: str) -> str:
            lookup_one(hex_code, fetch, cache, lock=lock, statuses=statuses)
            return hex_code.strip().upper()

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            waiting = [executor.submit(warm, hex_code) for hex_code in hexes]
            done = 0
            total = len(hexes)
            for future in as_completed(waiting):
                hex_code = future.result()
                done += 1
                if on_progress is not None:
                    on_progress(done, total, hex_code)
        _stamp_lookups(rows, fetch, cache, statuses, reported)
        return

    total = len(rows)
    for index, row in enumerate(rows, start=1):
        found = lookup_one(
            str(row.get("icao24") or ""),
            fetch,
            cache,
            statuses=statuses,
            reported=reported,
        )
        row.update(found)
        if on_progress is not None:
            on_progress(index, total, str(row.get("icao24") or ""))
