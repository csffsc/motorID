"""Read one aircraft object from a local readsb aircraft.json file.

HTTP is rejected. The returned object is the hex's dict with every key intact.
"""

from __future__ import annotations

import json
import os

DEFAULT_AIRCRAFT_JSON = "/run/readsb/aircraft.json"


def aircraft_json_path(environ=None) -> str:
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_AIRCRAFT_JSON", DEFAULT_AIRCRAFT_JSON)
    text = str(raw).strip()
    lowered = text.lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        raise ValueError("aircraft.json must be a filesystem path, not an HTTP URL")
    return text


def load_aircraft_object(path: str, icao24: str):
    """Full aircraft object for icao24, or None if the file or hex is missing."""
    if not path:
        return None
    lowered = str(path).strip().lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        raise ValueError("aircraft.json must be a filesystem path, not an HTTP URL")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        document = json.load(handle)
    aircraft = document.get("aircraft") if isinstance(document, dict) else None
    if not isinstance(aircraft, list):
        return None
    want = str(icao24).strip().lower()
    for entry in aircraft:
        if not isinstance(entry, dict):
            continue
        hex_id = str(entry.get("hex") or "").strip().lower()
        if hex_id == want:
            return dict(entry)
    return None
