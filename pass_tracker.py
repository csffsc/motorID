"""Decide when a 90s take should start and stop.

The mic opens about 45s before closest approach, and only when that
approach falls inside 4 km. Fence entry by itself does not record.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Never

from site_config import CENTER_LAT as FENCE_CENTER_LAT
from site_config import CENTER_LON as FENCE_CENTER_LON
TRACK_RADIUS_KM = 8.8
RECORD_CPA_MAX_KM = 4.0
ALTITUDE_BREACH_FT = 7500
ARM_LEAD_S = 45.0
TAKE_SECONDS = 90.0
OVERHEAD_KM = 1.0
LOITER_GS_MPS = 10.0
LOITER_RANGE_RATE_MPS = 2.0
COOLING_HYSTERESIS_KM = 0.6
LOITER_RELEASE_KM = 4.6
MIN_FIXES = 3
MIN_SPAN_S = 2.0
VELOCITY_WINDOW_S = 8.0
MAX_GS_KT = 600.0
MSG4_MAX_AGE_S = 5.0
DROP_RANGE_KM = 15.0
KNOT_MPS = 0.514444
METERS_PER_DEG_LAT = 111_320.0


def _assert_never(value: Never) -> None:
    raise RuntimeError(f"unhandled value: {value!r}")


class ActionKind(Enum):
    START = "start"
    STOP = "stop"


class Phase(Enum):
    WATCHING = "watching"
    RECORDING = "recording"
    COOLING = "cooling"


@dataclass(frozen=True)
class Fix:
    icao: str
    t: float
    lat: float
    lon: float
    alt_ft: float


@dataclass(frozen=True)
class TrackerAction:
    kind: ActionKind
    icao: str
    reason: str


@dataclass(frozen=True)
class _Cpa:
    seconds: float
    miss_km: float


@dataclass
class _Sample:
    t: float
    lat: float
    lon: float
    alt_ft: float
    range_km: float


@dataclass
class _Aircraft:
    samples: deque[_Sample] = field(default_factory=deque)
    phase: Phase = Phase.WATCHING
    range_min: float | None = None
    recording_started_t: float | None = None
    loiter_suppress: bool = False
    msg4: tuple[float, float, float] | None = None

    def add(self, sample: _Sample) -> None:
        self.samples.append(sample)
        cutoff = sample.t - 30.0
        while self.samples and self.samples[0].t < cutoff:
            self.samples.popleft()


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    p1, l1, p2, l2 = (math.radians(v) for v in (lat1, lon1, lat2, lon2))
    dlat = p2 - p1
    dlon = l2 - l1
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


class PassTracker:
    def __init__(
        self,
        center_lat: float = FENCE_CENTER_LAT,
        center_lon: float = FENCE_CENTER_LON,
    ) -> None:
        self.center_lat = center_lat
        self.center_lon = center_lon
        self.aircraft: dict[str, _Aircraft] = {}
        self.active_icao: str | None = None

    def note_velocity(
        self,
        icao: str,
        t: float,
        gs_kt: float | None,
        track_deg: float | None,
    ) -> None:
        if gs_kt is None or track_deg is None:
            return
        if gs_kt < 0 or gs_kt > MAX_GS_KT:
            return
        gs_mps = gs_kt * KNOT_MPS
        rad = math.radians(track_deg)
        aircraft = self.aircraft.setdefault(icao, _Aircraft())
        aircraft.msg4 = (gs_mps * math.sin(rad), gs_mps * math.cos(rad), t)

    def update(self, fix: Fix) -> list[TrackerAction]:
        range_km = haversine_km(self.center_lat, self.center_lon, fix.lat, fix.lon)
        if range_km > DROP_RANGE_KM and fix.icao != self.active_icao:
            self.aircraft.pop(fix.icao, None)
            return []

        aircraft = self.aircraft.setdefault(fix.icao, _Aircraft())
        aircraft.add(
            _Sample(
                t=fix.t,
                lat=fix.lat,
                lon=fix.lon,
                alt_ft=fix.alt_ft,
                range_km=range_km,
            )
        )
        self._prune(fix.t)

        if self.active_icao == fix.icao and aircraft.phase is Phase.RECORDING:
            if aircraft.range_min is None or range_km < aircraft.range_min:
                aircraft.range_min = range_km
            reason = self._stop_reason(aircraft, fix.t, range_km, fix.alt_ft)
            if reason is None:
                return []
            return [self._stop(fix.icao, reason)]

        if aircraft.phase is Phase.COOLING:
            self._release(aircraft, range_km)
            if aircraft.phase is Phase.COOLING:
                return []

        if aircraft.phase is Phase.WATCHING:
            if self.active_icao is not None:
                return []
            reason = self._arm_reason(aircraft, fix.t, range_km, fix.alt_ft)
            if reason is None:
                return []
            return [self._start(fix.icao, fix.t, range_km, reason)]

        if aircraft.phase is Phase.RECORDING:
            return []
        _assert_never(aircraft.phase)

    def poll(self, now: float) -> list[TrackerAction]:
        icao = self.active_icao
        if icao is None:
            return []
        aircraft = self.aircraft.get(icao)
        if aircraft is None or aircraft.phase is not Phase.RECORDING:
            return []
        if aircraft.recording_started_t is None:
            return []
        if now - aircraft.recording_started_t < TAKE_SECONDS:
            return []
        return [self._stop(icao, "cap")]

    def note_recording_ended(self, icao: str) -> None:
        if self.active_icao != icao:
            return
        self.active_icao = None
        aircraft = self.aircraft.get(icao)
        if aircraft is not None and aircraft.phase is Phase.RECORDING:
            aircraft.phase = Phase.COOLING

    def _start(self, icao: str, t: float, range_km: float, reason: str) -> TrackerAction:
        aircraft = self.aircraft[icao]
        aircraft.phase = Phase.RECORDING
        aircraft.recording_started_t = t
        aircraft.range_min = range_km
        aircraft.loiter_suppress = reason == "loiter"
        self.active_icao = icao
        return TrackerAction(ActionKind.START, icao, reason)

    def _stop(self, icao: str, reason: str) -> TrackerAction:
        aircraft = self.aircraft[icao]
        aircraft.phase = Phase.COOLING
        aircraft.recording_started_t = None
        return TrackerAction(ActionKind.STOP, icao, reason)

    def _release(self, aircraft: _Aircraft, range_km: float) -> None:
        if aircraft.loiter_suppress:
            if range_km > LOITER_RELEASE_KM:
                aircraft.phase = Phase.WATCHING
                aircraft.loiter_suppress = False
                aircraft.range_min = None
            return
        if aircraft.range_min is not None and range_km >= aircraft.range_min + COOLING_HYSTERESIS_KM:
            aircraft.phase = Phase.WATCHING
            aircraft.range_min = None

    def _stop_reason(
        self,
        aircraft: _Aircraft,
        t: float,
        range_km: float,
        alt_ft: float,
    ) -> str | None:
        if alt_ft > ALTITUDE_BREACH_FT:
            return "climb"
        if range_km > TRACK_RADIUS_KM:
            return "left-fence"
        started = aircraft.recording_started_t
        if started is not None and t - started >= TAKE_SECONDS:
            return "cap"
        return None

    def _arm_reason(
        self,
        aircraft: _Aircraft,
        t: float,
        range_km: float,
        alt_ft: float,
    ) -> str | None:
        if alt_ft > ALTITUDE_BREACH_FT or range_km > TRACK_RADIUS_KM:
            return None
        trusted = self._trusted(aircraft, t)
        if trusted and self._is_loiter(aircraft, t, range_km):
            return "loiter"
        if range_km <= OVERHEAD_KM:
            return "overhead"
        if not trusted:
            return None
        cpa = self._cpa(aircraft, t)
        if cpa is None:
            return None
        if 0.0 < cpa.seconds <= ARM_LEAD_S + 1e-3 and cpa.miss_km <= RECORD_CPA_MAX_KM:
            return "cpa"
        return None

    def _is_loiter(self, aircraft: _Aircraft, t: float, range_km: float) -> bool:
        if range_km > RECORD_CPA_MAX_KM:
            return False
        velocity = self._velocity(aircraft, t)
        if velocity is None:
            return False
        if math.hypot(*velocity) >= LOITER_GS_MPS:
            return False
        rate = self._range_rate(aircraft, t)
        if rate is None or abs(rate) > LOITER_RANGE_RATE_MPS:
            return False
        return True

    def _trusted(self, aircraft: _Aircraft, now: float) -> bool:
        if len(aircraft.samples) < MIN_FIXES:
            return False
        return now - aircraft.samples[0].t >= MIN_SPAN_S

    def _cpa(self, aircraft: _Aircraft, now: float) -> _Cpa | None:
        velocity = self._velocity(aircraft, now)
        if velocity is None or not aircraft.samples:
            return None
        ve, vn = velocity
        speed2 = ve * ve + vn * vn
        if speed2 < 1.0:
            return None
        newest = aircraft.samples[-1]
        pe, pn = self._offset_m(newest.lat, newest.lon)
        t_star = -(pe * ve + pn * vn) / speed2
        closest_e = pe + ve * t_star
        closest_n = pn + vn * t_star
        return _Cpa(t_star, math.hypot(closest_e, closest_n) / 1000.0)

    def _velocity(self, aircraft: _Aircraft, now: float) -> tuple[float, float] | None:
        if aircraft.msg4 is not None:
            ve, vn, seen_at = aircraft.msg4
            if now - seen_at <= MSG4_MAX_AGE_S:
                return (ve, vn)
        return self._velocity_from_track(aircraft, now)

    def _velocity_from_track(
        self,
        aircraft: _Aircraft,
        now: float,
    ) -> tuple[float, float] | None:
        baseline = self._baseline(aircraft, now)
        if baseline is None or not aircraft.samples:
            return None
        newest = aircraft.samples[-1]
        dt = newest.t - baseline.t
        if dt <= 0:
            return None
        be, bn = self._offset_m(baseline.lat, baseline.lon)
        pe, pn = self._offset_m(newest.lat, newest.lon)
        ve = (pe - be) / dt
        vn = (pn - bn) / dt
        if math.hypot(ve, vn) > MAX_GS_KT * KNOT_MPS:
            return None
        return (ve, vn)

    def _range_rate(self, aircraft: _Aircraft, now: float) -> float | None:
        baseline = self._baseline(aircraft, now)
        if baseline is None or not aircraft.samples:
            return None
        newest = aircraft.samples[-1]
        dt = newest.t - baseline.t
        if dt <= 0:
            return None
        return (newest.range_km - baseline.range_km) * 1000.0 / dt

    def _baseline(self, aircraft: _Aircraft, now: float) -> _Sample | None:
        for sample in aircraft.samples:
            age = now - sample.t
            if age > VELOCITY_WINDOW_S:
                continue
            if age >= MIN_SPAN_S:
                return sample
        return None

    def _offset_m(self, lat: float, lon: float) -> tuple[float, float]:
        north = (lat - self.center_lat) * METERS_PER_DEG_LAT
        east = (lon - self.center_lon) * METERS_PER_DEG_LAT * math.cos(
            math.radians(self.center_lat)
        )
        return (east, north)

    def _prune(self, now: float) -> None:
        if len(self.aircraft) < 200:
            return
        stale = [
            icao
            for icao, aircraft in self.aircraft.items()
            if icao != self.active_icao
            and aircraft.phase is Phase.WATCHING
            and aircraft.samples
            and now - aircraft.samples[-1].t > 600
        ]
        for icao in stale:
            del self.aircraft[icao]
