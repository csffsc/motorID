"""Optional adsbdb registration fallback. Off unless MOTORID_ADSBDB=1.

Looks up by hex only. Does not call ?callsign= and does not keep flightroute.
The adsbdb README says that flight-route dataset may not be copied into
another database.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

_AIRCRAFT_URL = "https://api.adsbdb.com/v0/aircraft/{hex}"
_TIMEOUT_S = 3.0
_AIRCRAFT_FIELDS = (
    "type",
    "icao_type",
    "manufacturer",
    "mode_s",
    "registration",
    "registered_owner",
    "url_photo",
    "url_photo_thumbnail",
    "registered_owner_country_iso_name",
    "registered_owner_country_name",
    "registered_owner_operator_flag_code",
)


def enabled(environ=None) -> bool:
    """Default is off. MOTORID_ADSBDB=1 turns the fallback on."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_ADSBDB")
    if raw is None:
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def aircraft_url(hex_code: str) -> str:
    token = str(hex_code).strip().lower()
    return _AIRCRAFT_URL.format(hex=urllib.parse.quote(token))


def classify_response(status: int, body):
    """Hit, cached miss, or None when the body should not be cached.

    HTTP 404 and {"response":"unknown aircraft"} are cached misses.
    flightroute is dropped even if the server sent it.
    """
    if status == 404:
        return {"hit": False, "aircraft": None}
    if status is not None and int(status) >= 400:
        return None
    if isinstance(body, bytes):
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return None
    else:
        text = "" if body is None else str(body)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    response = payload.get("response")
    if response == "unknown aircraft":
        return {"hit": False, "aircraft": None}
    if not isinstance(response, dict):
        return None
    aircraft = response.get("aircraft")
    if not isinstance(aircraft, dict):
        return None
    kept = {}
    for key in _AIRCRAFT_FIELDS:
        if key in aircraft:
            kept[key] = aircraft[key]
    return {"hit": True, "aircraft": kept}


def fetch_aircraft(hex_code: str, timeout: float = _TIMEOUT_S, opener=None):
    """GET the aircraft object. opener is injectable so tests skip the network.

    Returns a classify_response dict, or None on a transport failure.
    """
    url = aircraft_url(hex_code)
    request = urllib.request.Request(url, method="GET")
    open_fn = urllib.request.urlopen if opener is None else opener
    try:
        with open_fn(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return classify_response(exc.code, body)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    return classify_response(status, body)


def enthusiast_suffix(model, adsb_type):
    """Extra token in the adsbdb type string, such as SL in A321 211SL.

    Compares alphanumeric tokens to the FAA model. An empty model or an empty
    type leaves the suffix null. Does not replace model and does not fetch.
    """
    faa = _tokens(model)
    ads = _tokens(adsb_type)
    if not faa or not ads:
        return None
    remaining = {}
    for token in faa:
        remaining[token] = remaining.get(token, 0) + 1
    extra = []
    for token in ads:
        count = remaining.get(token, 0)
        if count:
            remaining[token] = count - 1
            continue
        extra.append(token)
    if not extra:
        return None
    return " ".join(extra)


def apply_aircraft(row: dict, aircraft: dict) -> dict:
    """Fill empty reg, and manufacturer / icao_type only when those are empty.

    Does not write model from aircraft type, and does not touch callsign.
    """
    if not row.get("reg"):
        registration = _clean(aircraft.get("registration"))
        if registration:
            row["reg"] = registration
    if not row.get("manufacturer"):
        manufacturer = _clean(aircraft.get("manufacturer"))
        if manufacturer:
            row["manufacturer"] = manufacturer
    if not row.get("icao_type"):
        icao_type = _clean(aircraft.get("icao_type"))
        if icao_type:
            row["icao_type"] = icao_type
    return row


_TOKEN_RE = re.compile(r"[A-Z]+|\d+")


def _tokens(value):
    text = _clean(value)
    if text is None:
        return []
    return _TOKEN_RE.findall(text.upper())


def _clean(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None
