#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import socket
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

from audiorecord_cmd import SessionRecorder
from config import GeofenceSettings, MotoridConfig, load_config


class Recorder(Protocol):
    def start(self, filename: str, sample_rate_hz: int) -> None:
        ...

    def stop(self) -> bool:
        ...


@dataclass(frozen=True)
class Position:
    icao24: str
    callsign: str
    alt_baro_ft: float | None
    lat: float
    lon: float


@dataclass
class FlightRecord:
    icao24: str
    callsign: str
    first_packet_at: datetime

    def to_json(self) -> dict[str, str]:
        return {
            "icao24": self.icao24,
            "callsign": self.callsign,
            "first_packet_at": self.first_packet_at.isoformat(),
        }


class CaptureSession:
    def __init__(
        self,
        *,
        idle_seconds: int,
        output_dir: Path,
        record_enabled: bool,
        sample_rate_hz: int,
        recorder: Recorder | None = None,
        uuid_factory: Callable[[], str] | None = None,
        monotonic: Callable[[], float] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.idle_seconds = idle_seconds
        self.output_dir = Path(output_dir)
        self.record_enabled = record_enabled
        self.sample_rate_hz = sample_rate_hz
        self.recorder = recorder
        self._uuid_factory = uuid_factory or (lambda: str(uuid.uuid4()))
        self._monotonic = monotonic or time.monotonic
        self._now = now or (lambda: datetime.now().astimezone())
        self.uuid: str | None = None
        self.deadline_mono: float | None = None
        self.started_at: datetime | None = None
        self.ended_at: datetime | None = None
        self.flights: list[FlightRecord] = []

    @property
    def is_open(self) -> bool:
        return self.uuid is not None

    def capture_enter(self, icao24: str, callsign: str, packet_at: datetime) -> None:
        if not self.is_open:
            self._open()
        assert self.uuid is not None
        self.flights.append(
            FlightRecord(icao24=icao24, callsign=callsign, first_packet_at=packet_at)
        )
        self.deadline_mono = self._monotonic() + self.idle_seconds
        self._write_sidecar()

    def maybe_expire(self) -> None:
        if not self.is_open or self.deadline_mono is None:
            return
        if self._monotonic() >= self.deadline_mono:
            self.close()

    def close(self) -> None:
        if not self.is_open:
            return
        self.ended_at = self._now()
        self._write_sidecar()
        if self.record_enabled and self.recorder is not None:
            self.recorder.stop()
        self.uuid = None
        self.deadline_mono = None
        self.flights = []
        self.started_at = None

    def _open(self) -> None:
        self.uuid = self._uuid_factory()
        self.started_at = self._now()
        self.ended_at = None
        self.flights = []
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if self.record_enabled and self.recorder is not None:
            wav_path = self.output_dir / f"{self.uuid}.wav"
            try:
                self.recorder.start(str(wav_path), self.sample_rate_hz)
            except RuntimeError as exc:
                print(f"   Skipping audio: {exc}")
        print(f"   Capture session {self.uuid}")

    def _write_sidecar(self) -> None:
        if self.uuid is None or self.started_at is None:
            return
        payload = {
            "uuid": self.uuid,
            "started_at": self.started_at.isoformat(),
            "ended_at": None if self.ended_at is None else self.ended_at.isoformat(),
            "idle_seconds": self.idle_seconds,
            "flights": [flight.to_json() for flight in self.flights],
        }
        path = self.output_dir / f"{self.uuid}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


class FenceMonitor:
    def __init__(
        self,
        config: MotoridConfig,
        recorder: Recorder | None = None,
        uuid_factory: Callable[[], str] | None = None,
        monotonic: Callable[[], float] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        if recorder is None:
            recorder = SessionRecorder()
        self.session = CaptureSession(
            idle_seconds=config.record.idle_seconds,
            output_dir=Path(config.record.output_dir),
            record_enabled=config.record.enabled,
            sample_rate_hz=config.record.sample_rate_hz,
            recorder=recorder,
            uuid_factory=uuid_factory,
            monotonic=monotonic,
            now=now,
        )
        self._latched: set[str] = set()
        self._now = now or (lambda: datetime.now().astimezone())

    def handle_line(self, line: str) -> None:
        pos = parse_msg3(line)
        if pos is not None:
            received_at = self._now()
            distance = haversine_distance(
                pos.lat,
                pos.lon,
                self.config.geofence.lat,
                self.config.geofence.lon,
            )
            alt_disp = "N/A" if pos.alt_baro_ft is None else f"{pos.alt_baro_ft:g}ft"
            print(
                f"[{received_at.strftime('%Y-%m-%d %H:%M:%S')}] "
                f"ICAO: {pos.icao24}, Flight: {pos.callsign}, Alt: {alt_disp}, "
                f"Lat: {pos.lat:.4f}, Lon: {pos.lon:.4f}, Distance: {distance:.2f}km"
            )
            if in_capture_volume(pos, self.config.geofence):
                if pos.icao24 not in self._latched:
                    self._latched.add(pos.icao24)
                    print(f"CAPTURE ENTER {pos.icao24} {pos.callsign}")
                    self.session.capture_enter(pos.icao24, pos.callsign, received_at)
            elif self._known_outside_volume(pos):
                self._latched.discard(pos.icao24)
        self.tick()

    def tick(self) -> None:
        self.session.maybe_expire()

    def shutdown(self) -> None:
        self.session.close()

    def _known_outside_volume(self, pos: Position) -> bool:
        settings = self.config.geofence
        if not in_geofence(pos.lat, pos.lon, settings):
            return True
        if pos.alt_baro_ft is not None and pos.alt_baro_ft > settings.alt_baro_max_ft:
            return True
        return False


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius_km = 6371.0
    lat1_r, lon1_r, lat2_r, lon2_r = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2_r - lat1_r
    dlon = lon2_r - lon1_r
    arc = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    )
    return radius_km * 2 * math.asin(math.sqrt(arc))


def in_geofence(lat: float, lon: float, settings: GeofenceSettings) -> bool:
    return haversine_distance(lat, lon, settings.lat, settings.lon) <= settings.radius_km


def in_capture_volume(pos: Position, settings: GeofenceSettings) -> bool:
    if pos.alt_baro_ft is None:
        return False
    if pos.alt_baro_ft > settings.alt_baro_max_ft:
        return False
    return in_geofence(pos.lat, pos.lon, settings)


def parse_msg3(line: str) -> Position | None:
    parts = line.split(",")
    if len(parts) < 16:
        return None
    if parts[0] != "MSG" or parts[1] != "3":
        return None
    icao24 = parts[4].strip()
    if not icao24:
        return None
    callsign = parts[10].strip() or "N/A"
    alt_raw = parts[11].strip()
    try:
        lat = float(parts[14])
        lon = float(parts[15])
        if alt_raw == "":
            alt: float | None = None
        else:
            alt = float(alt_raw)
    except ValueError:
        return None
    return Position(
        icao24=icao24,
        callsign=callsign,
        alt_baro_ft=alt,
        lat=lat,
        lon=lon,
    )


def monitor_network(config: MotoridConfig) -> int:
    host = config.readsb.host
    port = config.readsb.port
    print("Starting dump1090/readsb monitoring...")
    print(f"Connecting to {host}:{port}")
    print(f"Audio recording: {'on' if config.record.enabled else 'off'}")
    print(f"Idle seconds: {config.record.idle_seconds}\n")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.connect((host, port))
    except OSError as exc:
        print(f"Could not connect to {host}:{port}: {exc}")
        return 1

    sock.settimeout(1.0)
    monitor = FenceMonitor(config)
    buffer = ""
    try:
        while True:
            try:
                data = sock.recv(1024).decode("utf-8", errors="ignore")
            except socket.timeout:
                monitor.tick()
                continue
            if not data:
                print("Connection closed by readsb/dump1090.")
                break
            buffer += data
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if line:
                    monitor.handle_line(line)
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
    finally:
        monitor.shutdown()
        sock.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        config = load_config(argv)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    return monitor_network(config)


if __name__ == "__main__":
    raise SystemExit(main())
