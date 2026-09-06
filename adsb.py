"""Fused ADS-B track state, capture-volume gate, and readsb settings."""

from __future__ import annotations

import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sbs import SbsMessage, normalize_icao24, parse_icao24_arg, parse_sbs_line

EARTH_RADIUS_KM = 6371.0
KM_PER_NMI = 1.852
POSITION_STALE_S = 15.0
TRACK_TTL_S = 60.0
ALT_BARO_MAX_FT = 7500
FENCE_CENTER_LAT = 42.52862
FENCE_CENTER_LON = -71.34803
FENCE_RADIUS_KM = 8.8
DEFAULT_DISPLAY_TZ = "America/New_York"


def _env_first(env: Mapping[str, str], *names: str) -> Optional[str]:
    for name in names:
        raw = env.get(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


def default_readsb_host(platform: str = sys.platform) -> str:
    if platform == "darwin":
        return "sdrpi"
    return "localhost"


def resolve_readsb_host(
    env: Optional[Mapping[str, str]] = None,
    platform: str = sys.platform,
) -> str:
    env = os.environ if env is None else env
    return _env_first(env, "READSB_HOST", "DUMP1090_HOST") or default_readsb_host(platform)


def resolve_sbs_port(env: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if env is None else env
    raw = _env_first(env, "READSB_SBS_PORT", "DUMP1090_PORT") or "30003"
    return int(raw)


def aircraft_json_candidates(
    host: str,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[str, ...]:
    env = os.environ if env is None else env
    explicit = _env_first(env, "READSB_AIRCRAFT_JSON")
    if explicit:
        return (explicit,)
    return (
        f"http://{host}/tar1090/data/aircraft.json",
        "/run/readsb/aircraft.json",
    )


def env_flag(name: str, default: bool, env: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def resolve_display_tz(env: Optional[Mapping[str, str]] = None) -> ZoneInfo:
    env = os.environ if env is None else env
    name = _env_first(env, "MOTORID_TZ") or DEFAULT_DISPLAY_TZ
    if name.upper() == "UTC":
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_DISPLAY_TZ)


def to_display(dt: datetime, tz: Optional[ZoneInfo] = None) -> datetime:
    zone = resolve_display_tz() if tz is None else tz
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(zone)


def haversine_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1_r, lon1_r, lat2_r, lon2_r = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2_r - lat1_r
    dlon = lon2_r - lon1_r
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    )
    return EARTH_RADIUS_KM * 2 * math.asin(math.sqrt(a))


def distance_nmi(distance_km: float) -> float:
    return distance_km / KM_PER_NMI


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1_r, lon1_r, lat2_r, lon2_r = map(math.radians, [lat1, lon1, lat2, lon2])
    dlon = lon2_r - lon1_r
    x = math.sin(dlon) * math.cos(lat2_r)
    y = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(
        dlon
    )
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def is_in_geofence(
    lat: float,
    lon: float,
    center_lat: float = FENCE_CENTER_LAT,
    center_lon: float = FENCE_CENTER_LON,
    radius_km: float = FENCE_RADIUS_KM,
) -> bool:
    return haversine_distance_km(center_lat, center_lon, lat, lon) <= radius_km


def _age_s(then: Optional[datetime], now: datetime) -> Optional[float]:
    if then is None:
        return None
    return (now - then).total_seconds()


@dataclass
class Track:
    icao24: str
    addr_non_icao: bool = False
    callsign: Optional[str] = None
    alt_baro_ft: Optional[int] = None
    alt_geom_ft: Optional[int] = None
    gs_kt: Optional[float] = None
    track_deg: Optional[float] = None
    baro_rate_fpm: Optional[int] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    on_ground: Optional[bool] = None
    squawk: Optional[str] = None
    alert: Optional[bool] = None
    emergency: Optional[Any] = None
    spi: Optional[bool] = None
    category: Optional[str] = None
    reg: Optional[str] = None
    icao_type: Optional[str] = None
    rssi_dbfs: Optional[float] = None
    src: Optional[str] = None
    seen_pos_s: Optional[float] = None
    mag_heading_deg: Optional[float] = None
    msg_generated_at: Optional[datetime] = None
    last_update: Optional[datetime] = None
    last_sbs_at: Optional[datetime] = None
    last_pos_at: Optional[datetime] = None
    last_json_at: Optional[datetime] = None

    def apply_sbs(self, msg: SbsMessage, now: datetime) -> None:
        self.addr_non_icao = self.addr_non_icao or msg.addr_non_icao
        self.last_update = now
        self.last_sbs_at = now
        if msg.generated_at is not None:
            self.msg_generated_at = msg.generated_at
        if msg.callsign is not None:
            self.callsign = msg.callsign.strip() or None
        if msg.alt_baro_ft is not None:
            self.alt_baro_ft = msg.alt_baro_ft
        if msg.gs_kt is not None:
            self.gs_kt = msg.gs_kt
        if msg.track_deg is not None:
            self.track_deg = msg.track_deg
        if msg.lat is not None:
            self.lat = msg.lat
        if msg.lon is not None:
            self.lon = msg.lon
        if msg.lat is not None or msg.lon is not None:
            self.last_pos_at = now
        if msg.baro_rate_fpm is not None:
            self.baro_rate_fpm = msg.baro_rate_fpm
        if msg.squawk is not None:
            self.squawk = msg.squawk
        if msg.alert is not None:
            self.alert = msg.alert
        if msg.emergency is not None:
            self.emergency = msg.emergency
        if msg.spi is not None:
            self.spi = msg.spi
        if msg.on_ground is not None:
            self.on_ground = msg.on_ground

    def overlay_json(self, ac: Mapping[str, Any], now: datetime) -> None:
        self.last_update = now
        self.last_json_at = now
        flight = ac.get("flight")
        if isinstance(flight, str) and flight.strip():
            self.callsign = flight.strip()
        category = ac.get("category")
        if category:
            self.category = str(category)
        reg = ac.get("r")
        if reg:
            self.reg = str(reg).strip()
        icao_type = ac.get("t")
        if icao_type:
            self.icao_type = str(icao_type).strip()
        if ac.get("rssi") is not None:
            self.rssi_dbfs = float(ac["rssi"])
        src = ac.get("type")
        if src:
            self.src = str(src)
        if ac.get("seen_pos") is not None:
            self.seen_pos_s = float(ac["seen_pos"])
        if ac.get("emergency") is not None:
            self.emergency = ac["emergency"]
        if ac.get("mag_heading") is not None:
            self.mag_heading_deg = float(ac["mag_heading"])
        alt_geom = ac.get("alt_geom")
        if isinstance(alt_geom, (int, float)):
            self.alt_geom_ft = int(alt_geom)

        alt_baro = ac.get("alt_baro")
        if alt_baro == "ground":
            self.on_ground = True
        json_kinematics = _json_kinematics_win(self, ac, now)
        if json_kinematics:
            if isinstance(alt_baro, (int, float)):
                self.alt_baro_ft = int(alt_baro)
            if ac.get("gs") is not None:
                self.gs_kt = float(ac["gs"])
            if ac.get("track") is not None:
                self.track_deg = float(ac["track"])
            if ac.get("baro_rate") is not None:
                self.baro_rate_fpm = int(ac["baro_rate"])
            if ac.get("lat") is not None and ac.get("lon") is not None:
                self.lat = float(ac["lat"])
                self.lon = float(ac["lon"])
                self.last_pos_at = now
            if ac.get("squawk") is not None:
                self.squawk = str(ac["squawk"])

    def is_track_stale(self, now: datetime, ttl_s: float = TRACK_TTL_S) -> bool:
        age = _age_s(self.last_update, now)
        return age is None or age > ttl_s

    def is_position_stale(self, now: datetime, stale_s: float = POSITION_STALE_S) -> bool:
        age = _age_s(self.last_pos_at, now)
        if age is None:
            return self.seen_pos_s is None or self.seen_pos_s > stale_s
        if (
            self.seen_pos_s is not None
            and self.last_json_at is not None
            and self.last_pos_at == self.last_json_at
        ):
            age += self.seen_pos_s
        return age > stale_s


def _json_kinematics_win(track: Track, ac: Mapping[str, Any], now: datetime) -> bool:
    if ac.get("seen_pos") is None:
        return False
    json_age = float(ac["seen_pos"])
    sbs_age = _age_s(track.last_pos_at, now)
    if sbs_age is None:
        return True
    return json_age <= sbs_age


def in_capture_volume(
    track: Track,
    now: datetime,
    center_lat: float = FENCE_CENTER_LAT,
    center_lon: float = FENCE_CENTER_LON,
    radius_km: float = FENCE_RADIUS_KM,
    alt_baro_max_ft: int = ALT_BARO_MAX_FT,
    stale_s: float = POSITION_STALE_S,
) -> bool:
    if track.lat is None or track.lon is None:
        return False
    if track.alt_baro_ft is None:
        return False
    if track.on_ground is True:
        return False
    if track.is_position_stale(now, stale_s=stale_s):
        return False
    if not is_in_geofence(track.lat, track.lon, center_lat, center_lon, radius_km):
        return False
    return track.alt_baro_ft <= alt_baro_max_ft


@dataclass(frozen=True)
class GateResult:
    track: Track
    in_capture_volume: bool
    just_entered: bool
    just_exited: bool
    should_start_capture: bool


@dataclass
class CaptureSession:
    fence_lat: float = FENCE_CENTER_LAT
    fence_lon: float = FENCE_CENTER_LON
    fence_radius_km: float = FENCE_RADIUS_KM
    alt_baro_max_ft: int = ALT_BARO_MAX_FT
    stale_s: float = POSITION_STALE_S
    track_ttl_s: float = TRACK_TTL_S
    tracks: dict[str, Track] = field(default_factory=dict)
    in_volume: set[str] = field(default_factory=set)
    capture_latched: set[str] = field(default_factory=set)

    def ingest_sbs_line(self, line: str, now: Optional[datetime] = None) -> Optional[GateResult]:
        now = datetime.now() if now is None else now
        msg = parse_sbs_line(line)
        if msg is None:
            return None
        track = self.tracks.get(msg.icao24)
        if track is None:
            track = Track(icao24=msg.icao24, addr_non_icao=msg.addr_non_icao)
            self.tracks[msg.icao24] = track
        track.apply_sbs(msg, now)
        return self._evaluate(track, now)

    def ingest_aircraft_json(
        self,
        payload: Mapping[str, Any],
        now: Optional[datetime] = None,
    ) -> list[GateResult]:
        now = datetime.now() if now is None else now
        results: list[GateResult] = []
        for ac in payload.get("aircraft") or []:
            if not isinstance(ac, Mapping):
                continue
            ident = normalize_icao24(str(ac.get("hex") or ""))
            if ident is None:
                continue
            track = self.tracks.get(ident.icao24)
            if track is None:
                track = Track(icao24=ident.icao24, addr_non_icao=ident.addr_non_icao)
                self.tracks[ident.icao24] = track
            elif ident.addr_non_icao:
                track.addr_non_icao = True
            track.overlay_json(ac, now)
            results.append(self._evaluate(track, now))
        return results

    def sweep_stale(self, now: Optional[datetime] = None) -> list[GateResult]:
        now = datetime.now() if now is None else now
        results: list[GateResult] = []
        for icao24 in list(self.tracks):
            track = self.tracks[icao24]
            if track.is_track_stale(now, ttl_s=self.track_ttl_s):
                result = self._evaluate(track, now)
                results.append(result)
                del self.tracks[icao24]
            elif icao24 in self.in_volume:
                results.append(self._evaluate(track, now))
        return results

    def _evaluate(self, track: Track, now: datetime) -> GateResult:
        inside = in_capture_volume(
            track,
            now,
            center_lat=self.fence_lat,
            center_lon=self.fence_lon,
            radius_km=self.fence_radius_km,
            alt_baro_max_ft=self.alt_baro_max_ft,
            stale_s=self.stale_s,
        )
        was_inside = track.icao24 in self.in_volume
        just_entered = inside and not was_inside
        just_exited = was_inside and not inside
        should_start = False
        if inside:
            self.in_volume.add(track.icao24)
            if track.icao24 not in self.capture_latched:
                self.capture_latched.add(track.icao24)
                should_start = True
        else:
            self.in_volume.discard(track.icao24)
            self.capture_latched.discard(track.icao24)
        return GateResult(
            track=track,
            in_capture_volume=inside,
            just_entered=just_entered,
            just_exited=just_exited,
            should_start_capture=should_start,
        )


def geometry_for(track: Track) -> dict[str, Optional[float]]:
    if track.lat is None or track.lon is None:
        return {"distance_km": None, "distance_nmi": None, "bearing_deg": None}
    km = haversine_distance_km(FENCE_CENTER_LAT, FENCE_CENTER_LON, track.lat, track.lon)
    return {
        "distance_km": km,
        "distance_nmi": distance_nmi(km),
        "bearing_deg": bearing_deg(FENCE_CENTER_LAT, FENCE_CENTER_LON, track.lat, track.lon),
    }


def _json_ready(value: Any, tz: ZoneInfo) -> Any:
    if isinstance(value, datetime):
        return to_display(value, tz).isoformat()
    return value


def track_snapshot(
    track: Track,
    extra: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    tz = resolve_display_tz(env)
    geom = geometry_for(track)
    payload = {key: _json_ready(val, tz) for key, val in asdict(track).items()}
    payload.update(geom)
    payload.update(
        {
            "fence_center_lat": FENCE_CENTER_LAT,
            "fence_center_lon": FENCE_CENTER_LON,
            "fence_radius_km": FENCE_RADIUS_KM,
            "alt_baro_max_ft": ALT_BARO_MAX_FT,
            "display_tz": getattr(tz, "key", str(tz)),
        }
    )
    if extra:
        converted: dict[str, Any] = {}
        for key, val in extra.items():
            converted[key] = _json_ready(val, tz)
        payload.update(converted)
    return payload


def format_log_ts(
    dt: Optional[datetime] = None,
    env: Optional[Mapping[str, str]] = None,
    tz: Optional[ZoneInfo] = None,
) -> str:
    zone = resolve_display_tz(env) if tz is None else tz
    if dt is None:
        dt = datetime.now(timezone.utc)
    local = to_display(dt, zone)
    if getattr(zone, "key", None) == "UTC":
        return local.strftime("%Y-%m-%d %H:%M:%S")
    return local.strftime("%Y-%m-%d %H:%M:%S %Z")


def format_track_line(
    track: Track,
    now: Optional[datetime] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    now = datetime.now(timezone.utc) if now is None else now
    stamp = track.msg_generated_at or now
    geom = geometry_for(track)
    callsign = track.callsign or "N/A"
    alt = "unknown" if track.alt_baro_ft is None else str(track.alt_baro_ft)
    lat = "unknown" if track.lat is None else f"{track.lat:.4f}"
    lon = "unknown" if track.lon is None else f"{track.lon:.4f}"
    if geom["distance_km"] is None:
        dist = "unknown"
    else:
        dist = f"{geom['distance_km']:.2f}km ({geom['distance_nmi']:.2f}nmi)"
    brg = "unknown" if geom["bearing_deg"] is None else f"{geom['bearing_deg']:.0f}deg"
    extras: list[str] = []
    if track.gs_kt is not None:
        extras.append(f"gs {track.gs_kt:.1f}kt")
    if track.track_deg is not None:
        extras.append(f"track {track.track_deg:.1f}")
    if track.baro_rate_fpm is not None:
        extras.append(f"vs {track.baro_rate_fpm}fpm")
    if track.category:
        extras.append(f"cat {track.category}")
    if track.reg:
        extras.append(f"reg {track.reg}")
    if track.icao_type:
        extras.append(f"type {track.icao_type}")
    extra = f", {', '.join(extras)}" if extras else ""
    return (
        f"[{format_log_ts(stamp, env=env)}] icao24: {track.icao24} "
        f"Callsign: {callsign} AltBaro: {alt}ft Lat: {lat} Lon: {lon} "
        f"Dist: {dist} Brg: {brg}{extra}"
    )


def utc_slug(now: Optional[datetime] = None) -> str:
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def local_slug(
    now: Optional[datetime] = None,
    env: Optional[Mapping[str, str]] = None,
    tz: Optional[ZoneInfo] = None,
) -> str:
    zone = resolve_display_tz(env) if tz is None else tz
    if getattr(zone, "key", None) == "UTC":
        return utc_slug(now)
    now = datetime.now(timezone.utc) if now is None else now
    local = to_display(now, zone)
    return local.strftime("%Y%m%dT%H%M%S%Z")


def default_recording_filename(
    icao24: Optional[str],
    now: Optional[datetime] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    if icao24:
        return f"recording_{icao24}_{local_slug(now, env=env)}.wav"
    return "recording.wav"


def resolve_recorder_icao24(icao24: Optional[str], icao: Optional[str]) -> Optional[str]:
    raw = icao24 if icao24 is not None else icao
    return parse_icao24_arg(raw)


def update_sidecar_audio_stats(
    path: str,
    mean_val: float,
    range_val: float,
    wav_name: str,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload["wav"] = wav_name
    payload["audio_mean"] = mean_val
    payload["audio_range"] = range_val
    payload["audio_saved_at"] = to_display(
        datetime.now(timezone.utc),
        resolve_display_tz(env),
    ).isoformat()
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
