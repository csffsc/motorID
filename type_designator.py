"""ICAO type-designator table. Derived labels only; never a source of stream rows."""

from __future__ import annotations

import json
import os

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TYPE_TABLE = os.path.join(SCRIPT_DIR, "data", "icao_type_designators.json")


def load_type_table(path: str = DEFAULT_TYPE_TABLE) -> dict:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("type table must be a JSON object keyed by designator")
    return data


def lookup_type(icao_type, table: dict) -> dict:
    """manufacturer / model / submodel, or all-null on a miss. Does not invent a model."""
    empty = {
        "manufacturer": None,
        "model": None,
        "submodel": None,
        "hit": False,
    }
    if icao_type is None:
        return empty
    key = str(icao_type).strip().upper()
    if not key:
        return empty
    entry = table.get(key)
    if not isinstance(entry, dict):
        return empty
    return {
        "manufacturer": entry.get("manufacturer"),
        "model": entry.get("model"),
        "submodel": entry.get("submodel"),
        "hit": True,
    }
