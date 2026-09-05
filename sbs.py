"""SBS-1 / BaseStation line parser and ICAO24 helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

ICAO24_RE = re.compile(r"^~?([0-9A-Fa-f]{6})$")

_GEN_FORMATS = (
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
)


@dataclass(frozen=True)
class Icao24:
    icao24: str
    addr_non_icao: bool


@dataclass(frozen=True)
class SbsMessage:
    message_type: str
    transmission_type: Optional[int]
    icao24: str
    addr_non_icao: bool
    generated_at: Optional[datetime]
    callsign: Optional[str]
    alt_baro_ft: Optional[int]
    gs_kt: Optional[float]
    track_deg: Optional[float]
    lat: Optional[float]
    lon: Optional[float]
    baro_rate_fpm: Optional[int]
    squawk: Optional[str]
    alert: Optional[bool]
    emergency: Optional[bool]
    spi: Optional[bool]
    on_ground: Optional[bool]
    raw: str


def normalize_icao24(raw: Optional[str]) -> Optional[Icao24]:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    match = ICAO24_RE.fullmatch(text)
    if match is None:
        return None
    return Icao24(icao24=match.group(1).lower(), addr_non_icao=text.startswith("~"))


def parse_icao24_arg(raw: Optional[str]) -> Optional[str]:
    """CLI helper: empty is None; invalid raises ValueError."""
    if raw is None:
        return None
    if not raw.strip():
        return None
    parsed = normalize_icao24(raw)
    if parsed is None:
        raise ValueError(
            "icao24 must be a 24-bit Mode S address: 6 hex digits, optional leading ~"
        )
    return parsed.icao24


def _opt_text(value: str) -> Optional[str]:
    text = value.strip()
    return text or None


def _opt_int(value: str) -> Optional[int]:
    text = value.strip()
    if not text:
        return None
    return int(float(text))


def _opt_float(value: str) -> Optional[float]:
    text = value.strip()
    if not text:
        return None
    return float(text)


def _opt_bool(value: str) -> Optional[bool]:
    text = value.strip()
    if not text:
        return None
    if text in ("1", "-1", "true", "True"):
        return True
    if text in ("0", "false", "False"):
        return False
    return None


def parse_generated_at(date_s: str, time_s: str) -> Optional[datetime]:
    date_s = date_s.strip()
    time_s = time_s.strip()
    if not date_s or not time_s:
        return None
    combined = f"{date_s} {time_s}"
    for fmt in _GEN_FORMATS:
        try:
            return datetime.strptime(combined, fmt)
        except ValueError:
            continue
    return None


def parse_sbs_line(line: str) -> Optional[SbsMessage]:
    text = line.strip()
    if not text:
        return None
    parts = text.split(",")
    if len(parts) < 5:
        return None
    if len(parts) < 22:
        parts = parts + [""] * (22 - len(parts))

    message_type = parts[0].strip()
    if message_type != "MSG":
        return None

    ident = normalize_icao24(parts[4])
    if ident is None:
        return None

    transmission_type = _opt_int(parts[1])
    return SbsMessage(
        message_type=message_type,
        transmission_type=transmission_type,
        icao24=ident.icao24,
        addr_non_icao=ident.addr_non_icao,
        generated_at=parse_generated_at(parts[6], parts[7]),
        callsign=_opt_text(parts[10]),
        alt_baro_ft=_opt_int(parts[11]),
        gs_kt=_opt_float(parts[12]),
        track_deg=_opt_float(parts[13]),
        lat=_opt_float(parts[14]),
        lon=_opt_float(parts[15]),
        baro_rate_fpm=_opt_int(parts[16]),
        squawk=_opt_text(parts[17]),
        alert=_opt_bool(parts[18]),
        emergency=_opt_bool(parts[19]),
        spi=_opt_bool(parts[20]),
        on_ground=_opt_bool(parts[21]),
        raw=text,
    )
