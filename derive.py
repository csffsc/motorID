"""Build the derived label row from SBS lines and an optional aircraft.json object.

Callsign comes from MSG,1 only. Make/model/submodel come from the type table
keyed by aircraft.json `t`, unless an FAA registry record supplies MFR/MODEL
and the N-number. icao_type stays the ADS-B type code. enthusiast_type starts
null; the catalog fills it from a cached adsbdb type when that string adds a
token the FAA model does not have. Nothing here rewrites the raw lines.
"""

from __future__ import annotations

from type_designator import lookup_type


def address_is_non_icao(icao24: str, lines) -> bool:
    needle = "~" + str(icao24).upper()
    for record in lines:
        raw = str(record.get("raw") or "")
        if needle in raw.upper():
            return True
        parsed = record.get("parsed") or {}
        if parsed.get("addr_non_icao"):
            return True
    return False


def callsign_from_msg1(lines):
    for record in lines:
        parsed = record.get("parsed") or {}
        if str(parsed.get("msg_type")) == "1":
            callsign = parsed.get("callsign")
            if callsign:
                return str(callsign).strip() or None
    return None


def build_derived(icao24: str, lines, snapshot, type_table: dict, registry=None) -> dict:
    payload = None
    if snapshot is not None:
        payload = snapshot.get("payload") if "payload" in snapshot else snapshot
        if not isinstance(payload, dict):
            payload = None
    icao_type = None
    reg = None
    category = None
    if payload:
        if payload.get("t"):
            icao_type = str(payload["t"]).strip() or None
        if payload.get("r"):
            reg = str(payload["r"]).strip() or None
        if payload.get("category"):
            category = str(payload["category"]).strip() or None
    looked = lookup_type(icao_type, type_table)
    manufacturer = looked["manufacturer"]
    model = looked["model"]
    if registry:
        faa_mfr = _clean(registry.get("mfr"))
        faa_model = _clean(registry.get("model"))
        faa_reg = _clean(registry.get("reg"))
        if faa_mfr:
            manufacturer = faa_mfr
        if faa_model:
            model = faa_model
        if faa_reg:
            reg = faa_reg
    row = {
        "callsign": callsign_from_msg1(lines),
        "reg": reg,
        "icao_type": icao_type,
        "category": category,
        "addr_non_icao": address_is_non_icao(icao24, lines),
        "manufacturer": manufacturer,
        "model": model,
        "enthusiast_type": None,
        "submodel": looked["submodel"],
        "lookup_hit": looked["hit"],
        "serial_number": None,
        "year_mfr": None,
        "n_engines": None,
        "tc_data_sheet": None,
        "tc_data_holder": None,
        "faa_status": None,
        "engine_manufacturer": None,
        "engine_model": None,
        "engine_type": None,
        "engine_horsepower": None,
        "engine_thrust_lb": None,
        "registry_hit": False,
    }
    if registry:
        row["registry_hit"] = True
        row["serial_number"] = _clean(registry.get("serial_number"))
        row["year_mfr"] = _clean(registry.get("year_mfr"))
        row["n_engines"] = registry.get("no_eng")
        row["tc_data_sheet"] = _clean(registry.get("tc_data_sheet"))
        row["tc_data_holder"] = _clean(registry.get("tc_data_holder"))
        row["faa_status"] = _clean(registry.get("status_code"))
        row["engine_manufacturer"] = _clean(registry.get("engine_mfr"))
        row["engine_model"] = _clean(registry.get("engine_model"))
        row["engine_type"] = _clean(registry.get("engine_type"))
        row["engine_horsepower"] = registry.get("horsepower")
        row["engine_thrust_lb"] = registry.get("thrust_lb")
    return row


def _clean(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None
