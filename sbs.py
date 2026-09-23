"""SBS-1 line parsing and a bounded per-hex pre-roll ring.

Raw CSV is the record. A parsed dict is attached only when the line is long
enough to read; blank altitude stays blank (never coerced to 0).
"""

from __future__ import annotations

import re
from collections import deque

_ICAO_RE = re.compile(r"^(~)?([0-9A-Fa-f]{6})$")
# Callsign lives at index 10. Shorter lines are archived raw with no parse.
_MIN_PARSED_FIELDS = 11


def normalize_icao(raw: str):
    """Return (lowercase hex, addr_non_icao) or None."""
    text = str(raw or "").strip()
    match = _ICAO_RE.fullmatch(text)
    if not match:
        return None
    return match.group(2).lower(), bool(match.group(1))


def extract_icao(raw: str):
    parts = str(raw).split(",")
    if len(parts) < 5 or parts[0] != "MSG":
        return None
    return normalize_icao(parts[4])


def _field(parts, index):
    if index >= len(parts):
        return None
    text = parts[index].strip()
    return text or None


def parse_sbs(raw: str):
    """Parsed fields when the line is a usable MSG, else None.

    Blank altitude is None, not 0. Unknown MSG types still parse.
    """
    parts = str(raw).split(",")
    if len(parts) < _MIN_PARSED_FIELDS or parts[0] != "MSG":
        return None
    ident = normalize_icao(parts[4])
    if ident is None:
        return None
    icao24, addr_non_icao = ident
    msg_type = parts[1].strip()
    if not msg_type:
        return None
    return {
        "msg_type": msg_type,
        "icao24": icao24,
        "addr_non_icao": addr_non_icao,
        "callsign": _field(parts, 10),
        "altitude": _field(parts, 11),
        "ground_speed": _field(parts, 12),
        "track": _field(parts, 13),
        "lat": _field(parts, 14),
        "lon": _field(parts, 15),
        "vertical_rate": _field(parts, 16),
    }


def line_record(raw: str, recv_at: str) -> dict:
    parsed = parse_sbs(raw)
    return {
        "recv_at": recv_at,
        "raw": raw,
        "msg_type": None if parsed is None else parsed["msg_type"],
        "parsed": parsed,
    }


class SbsRing:
    """Recent SBS lines per icao24. Oldest drop when maxlen is hit. dump() clears."""

    def __init__(self, maxlen: int = 256):
        self.maxlen = maxlen
        self._lines = {}

    def push(self, icao24: str, record: dict) -> None:
        bucket = self._lines.get(icao24)
        if bucket is None:
            bucket = deque(maxlen=self.maxlen)
            self._lines[icao24] = bucket
        bucket.append(record)

    def dump(self, icao24: str):
        bucket = self._lines.pop(icao24, None)
        if bucket is None:
            return []
        return list(bucket)

    def __len__(self) -> int:
        return sum(len(bucket) for bucket in self._lines.values())
