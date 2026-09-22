"""Build the derived label row from SBS lines and an optional aircraft.json object.

Callsign comes from MSG,1 only. Make/model/submodel come from the type table
keyed by aircraft.json `t`. Nothing here rewrites the raw lines.
"""

from __future__ import annotations

from type_designator import lookup_type


def _addr_non_icao(icao24: str, lines) -> bool:
    needle = "~" + icao24.upper()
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


def build_derived(icao24: str, lines, snapshot, type_table: dict) -> dict:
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
    return {
        "callsign": callsign_from_msg1(lines),
        "reg": reg,
        "icao_type": icao_type,
        "category": category,
        "addr_non_icao": _addr_non_icao(icao24, lines),
        "manufacturer": looked["manufacturer"],
        "model": looked["model"],
        "submodel": looked["submodel"],
        "lookup_hit": looked["hit"],
    }
