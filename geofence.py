#!/usr/bin/env python3
# dump10902/dump1090
# ./dump1090 --interactive --net
"""SBS-1 geofence monitor. Treat the dump1090/readsb stream as untrusted telemetry."""

from __future__ import annotations

import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional, Protocol

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUDIORECORD_CMD = os.path.join(SCRIPT_DIR, "audiorecord_cmd.py")

ICAO_RE = re.compile(r"^~?([0-9A-Fa-f]{6})$")
DWELL_POSITIONS = 3
SBS_BUFFER_MAX = 64 * 1024
DURATION_MIN = 1
DURATION_MAX = 120
RECONNECT_MIN_S = 1.0
RECONNECT_MAX_S = 30.0
RECORDER_TIMEOUT_SLACK_S = 15


def _default_dump1090_host() -> str:
    if sys.platform == "darwin":
        return "sdrpi"
    return "localhost"


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


DUMP1090_HOST = os.environ.get("DUMP1090_HOST", _default_dump1090_host())
DUMP1090_PORT = int(os.environ.get("DUMP1090_PORT", "30003"))
# Linux field box has the stick and mic. macOS is for watching the stream.
RECORD_AUDIO = _env_flag("MOTORID_RECORD", default=sys.platform != "darwin")

#42.518000, -71.108000
FENCE_CENTER_LAT = 42.52862
FENCE_CENTER_LON = -71.34803
FENCE_RADIUS_KM = 8.8
ALTITUDE_BREACH_FT = 7500
WAV_RECORDING_SECONDS = 90

ConnectFn = Callable[[str, int], "SbsTransport"]
SleepFn = Callable[[float], None]
StartRecordingFn = Callable[[str], None]


class SbsTransport(Protocol):
    def recv(self, n: int) -> bytes: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Msg3:
    icao: str
    flight: str
    altitude_ft: Optional[int]
    lat: float
    lon: float


class VolumeDwell:
    """Count consecutive in-volume position updates per ICAO. Fire once per visit."""

    def __init__(self, required: int = DWELL_POSITIONS) -> None:
        self.required = required
        self._counts: dict[str, int] = {}
        self._fired: set[str] = set()

    def note(self, icao: str, in_volume: bool) -> bool:
        if not in_volume:
            self._counts.pop(icao, None)
            self._fired.discard(icao)
            return False
        if icao in self._fired:
            return False
        self._counts[icao] = self._counts.get(icao, 0) + 1
        if self._counts[icao] >= self.required:
            self._fired.add(icao)
            return True
        return False

    def unfire(self, icao: str) -> None:
        """Allow another in-volume update to retry after a busy drop (no thread queue)."""
        self._fired.discard(icao)
        if self._counts.get(icao, 0) >= self.required:
            self._counts[icao] = max(self.required - 1, 0)


class RecordingGate:
    """One recording at a time. Additional breaches are dropped, not queued."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_progress = False

    def try_acquire(self) -> bool:
        with self._lock:
            if self._in_progress:
                return False
            self._in_progress = True
            return True

    def release(self) -> None:
        with self._lock:
            self._in_progress = False

    def in_progress(self) -> bool:
        with self._lock:
            return self._in_progress


_recording_gate = RecordingGate()


def parse_icao(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    match = ICAO_RE.fullmatch(str(raw).strip())
    if match is None:
        return None
    return match.group(1).upper()


def parse_altitude_ft(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        return None


def parse_msg3_line(line: str) -> Optional[Msg3]:
    text = line.strip()
    if not text:
        return None
    parts = text.split(",")
    if len(parts) < 16 or parts[0] != "MSG" or parts[1] != "3":
        return None
    icao = parse_icao(parts[4])
    if icao is None:
        return None
    try:
        lat = float(parts[14])
        lon = float(parts[15])
    except (ValueError, IndexError, OverflowError):
        return None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None
    altitude_ft = parse_altitude_ft(parts[11] if len(parts) > 11 else "")
    flight = parts[10].strip() if len(parts) > 10 else ""
    return Msg3(
        icao=icao,
        flight=flight or "N/A",
        altitude_ft=altitude_ft,
        lat=lat,
        lon=lon,
    )


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two points in kilometers"""
    if not all(math.isfinite(v) for v in (lat1, lon1, lat2, lon2)):
        raise ValueError("non-finite coordinate")
    R = 6371
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    c = 2 * math.asin(math.sqrt(a))
    return R * c


def is_in_geofence(lat: float, lon: float) -> bool:
    distance = haversine_distance(FENCE_CENTER_LAT, FENCE_CENTER_LON, lat, lon)
    return distance <= FENCE_RADIUS_KM


def is_in_volume(lat: float, lon: float, altitude_ft: Optional[int]) -> bool:
    if altitude_ft is None:
        return False
    return is_in_geofence(lat, lon) and altitude_ft <= ALTITUDE_BREACH_FT


def process_sbs_line(line: str, dwell: VolumeDwell) -> tuple[Optional[Msg3], bool]:
    msg = parse_msg3_line(line)
    if msg is None:
        return None, False
    return msg, dwell.note(msg.icao, is_in_volume(msg.lat, msg.lon, msg.altitude_ft))


def feed_sbs_buffer(
    buffer: str, data: str, max_size: int = SBS_BUFFER_MAX
) -> tuple[str, list[str], bool]:
    """Append SBS bytes, return complete lines. Reset the incomplete remainder if it exceeds max_size."""
    combined = buffer + data
    lines: list[str] = []
    while "\n" in combined:
        line, combined = combined.split("\n", 1)
        line = line.strip()
        if line:
            lines.append(line)
    if len(combined) > max_size:
        return "", lines, True
    return combined, lines, False


def _run_audiorecord(icao: str) -> None:
    parsed = parse_icao(icao)
    if parsed is None:
        print(f"   ERROR: refusing recorder; ICAO is not 6 hex: {icao!r}")
        return
    result = subprocess.run(
        [
            sys.executable,
            AUDIORECORD_CMD,
            "--duration",
            str(WAV_RECORDING_SECONDS),
            "--icao",
            parsed,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=WAV_RECORDING_SECONDS + RECORDER_TIMEOUT_SLACK_S,
    )
    print("   Audio recording completed successfully")
    print(f"   Return code: {result.returncode}")
    if result.stdout:
        print(f"   STDOUT: {result.stdout}")
    if result.stderr:
        print(f"   STDERR: {result.stderr}")


def trigger_action(
    icao: str,
    flight: str,
    lat: float,
    lon: float,
    altitude: Optional[int],
    record_audio: Optional[bool] = None,
    gate: Optional[RecordingGate] = None,
    start_recording: Optional[StartRecordingFn] = None,
) -> Optional[threading.Thread]:
    if record_audio is None:
        record_audio = RECORD_AUDIO
    if gate is None:
        gate = _recording_gate
    if start_recording is None:
        start_recording = _run_audiorecord

    alt_text = "unknown" if altitude is None else f"{altitude}ft"
    print("GEOFENCE BREACH DETECTED!")
    print(f"   ICAO: {icao}, Flight: {flight}")
    print(f"   Position: {lat:.4f}, {lon:.4f}, Altitude: {alt_text}")
    if not record_audio:
        print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
        return None
    if not gate.try_acquire():
        print(f"   Dropping breach for {icao}: recording already in progress")
        return None
    print("   Initiating audio recording...")

    def run_audio_recording() -> None:
        try:
            print(f"   Recording Audio, duration of: {WAV_RECORDING_SECONDS}")
            start_recording(icao)
        except subprocess.TimeoutExpired:
            print("   ERROR: recorder timed out; releasing lock")
        except subprocess.CalledProcessError as e:
            print(f"   ERROR: subprocess failed with return code {e.returncode}")
            if e.stdout:
                print(f"   Error stdout: {e.stdout}")
            print(f"   Error output: {e.stderr}")
        except FileNotFoundError:
            print("   ERROR: audiorecord_cmd.py not found at specified path")
            print("   Please verify the path to audiorecord_cmd.py")
        except Exception as e:
            print(f"   ERROR: Unexpected error occurred: {e}")
        finally:
            gate.release()
            print("   Audio recording finished - releasing lock")

    audio_thread = threading.Thread(target=run_audio_recording)
    audio_thread.daemon = True
    print("   Audio recording thread started")
    audio_thread.start()
    return audio_thread


def _default_connect(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(10.0)
    sock.connect((host, port))
    sock.settimeout(None)
    return sock


def _handle_msg(
    msg: Msg3,
    should_fire: bool,
    record_audio: bool,
    gate: RecordingGate,
    start_recording: Optional[StartRecordingFn],
    dwell: Optional[VolumeDwell] = None,
) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    alt_text = "unknown" if msg.altitude_ft is None else f"{msg.altitude_ft}ft"
    distance = haversine_distance(msg.lat, msg.lon, FENCE_CENTER_LAT, FENCE_CENTER_LON)
    print(
        f"[{timestamp}] ICAO: {msg.icao}, Flight: {msg.flight}, "
        f"Alt: {alt_text}, Lat: {msg.lat:.4f}, Lon: {msg.lon:.4f}, "
        f"Distance: {distance:.2f}km"
    )
    if not should_fire:
        return
    thread = trigger_action(
        msg.icao,
        msg.flight,
        msg.lat,
        msg.lon,
        msg.altitude_ft,
        record_audio=record_audio,
        gate=gate,
        start_recording=start_recording,
    )
    if record_audio and thread is None:
        if dwell is not None:
            dwell.unfire(msg.icao)
        return
    print(f"[{timestamp}] Action triggered for {msg.icao}, {msg.flight}")


def _consume_sbs(
    sock: SbsTransport,
    dwell: VolumeDwell,
    record_audio: bool,
    gate: RecordingGate,
    start_recording: Optional[StartRecordingFn],
) -> str:
    buffer = ""
    while True:
        data = sock.recv(1024)
        if not data:
            return "closed"
        text = data.decode("utf-8", errors="ignore")
        buffer, lines, overflow = feed_sbs_buffer(buffer, text, SBS_BUFFER_MAX)
        for line in lines:
            try:
                msg, should_fire = process_sbs_line(line, dwell)
                if msg is None:
                    continue
                _handle_msg(msg, should_fire, record_audio, gate, start_recording, dwell)
            except Exception as exc:
                print(f"ERROR: skipping SBS line: {exc}")
        if overflow:
            print("SBS line buffer exceeded 64 KiB without a newline; dropping connection")
            return "overflow"


def monitor_network(
    host: Optional[str] = None,
    port: Optional[int] = None,
    connect_fn: Optional[ConnectFn] = None,
    sleep_fn: Optional[SleepFn] = None,
    record_audio: Optional[bool] = None,
    start_recording: Optional[StartRecordingFn] = None,
    dwell: Optional[VolumeDwell] = None,
    gate: Optional[RecordingGate] = None,
) -> int:
    if host is None:
        host = DUMP1090_HOST
    if port is None:
        port = DUMP1090_PORT
    if connect_fn is None:
        connect_fn = _default_connect
    if sleep_fn is None:
        sleep_fn = time.sleep
    if record_audio is None:
        record_audio = RECORD_AUDIO
    if dwell is None:
        dwell = VolumeDwell(required=DWELL_POSITIONS)
    if gate is None:
        gate = _recording_gate

    print("Starting dump1090/readsb monitoring...")
    print("SBS is untrusted telemetry (no ADS-B authentication).")
    print(
        f"Audio recording: {'on' if record_audio else 'off'}; "
        f"dwell {DWELL_POSITIONS} in-volume positions; drop if busy\n"
    )

    connected_once = False
    backoff = RECONNECT_MIN_S
    while True:
        sock = None
        try:
            print(f"Connecting to {host}:{port}")
            sock = connect_fn(host, port)
            connected_once = True
            backoff = RECONNECT_MIN_S
            print(f"Connected to {host}:{port}")
            reason = _consume_sbs(sock, dwell, record_audio, gate, start_recording)
            print(f"SBS connection ended ({reason})")
        except KeyboardInterrupt:
            print("\nMonitoring stopped by user.")
            return 0
        except OSError as exc:
            if not connected_once:
                print(
                    f"ERROR: could not connect to dump1090/readsb SBS at {host}:{port}: {exc}\n"
                    "Is the decoder running and listening? On the Pi bind SBS to 127.0.0.1:30003.",
                    file=sys.stderr,
                )
                return 1
            print(f"SBS connection error: {exc}")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        try:
            print(f"Reconnecting in {backoff:.0f}s...")
            sleep_fn(backoff)
        except KeyboardInterrupt:
            print("\nMonitoring stopped by user.")
            return 0
        backoff = min(backoff * 2, RECONNECT_MAX_S)


if __name__ == "__main__":
    sys.exit(monitor_network())
