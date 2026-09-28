"""Hex to type and engine family via the Virtual Radar standing data."""

import csv
import io
import json
import urllib.error
import urllib.request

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


def lookup_one(
    icao24: str,
    fetch,
    cache: dict[str, str],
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
    hex_code = (icao24 or "").strip().upper()
    if len(hex_code) < 3:
        result["lookup_error"] = "icao24 too short"
        return result
    shard = aircraft_shard(hex_code)
    shard_url = _AIRCRAFT_URL.format(shard=shard)
    if shard_url not in cache:
        status, body = fetch(shard_url)
        cache[shard_url] = body if status == 200 else ""
    aircraft = _aircraft_row(_rows(cache[shard_url]), hex_code) if cache[shard_url] else None
    if aircraft is None:
        adsb_url = _ADSBDB_URL.format(icao=hex_code.lower())
        if adsb_url not in cache:
            status, body = fetch(adsb_url)
            cache[adsb_url] = body if status == 200 else ""
        aircraft_json: dict = {}
        if cache[adsb_url]:
            try:
                payload = json.loads(cache[adsb_url])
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
    if model_url not in cache:
        status, body = fetch(model_url)
        cache[model_url] = body if status == 200 else ""
        if status != 200 and result["lookup_error"] is None:
            result["lookup_error"] = f"model type HTTP {status}"
    model = _active_model(_rows(cache[model_url]), type_code) if cache[model_url] else None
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


def apply_lookups(rows: list[dict], fetch=fetch_text, on_progress=None) -> None:
    cache: dict[str, str] = {}
    total = len(rows)
    for index, row in enumerate(rows, start=1):
        found = lookup_one(str(row.get("icao24") or ""), fetch, cache)
        row.update(found)
        if on_progress is not None:
            on_progress(index, total, str(row.get("icao24") or ""))
