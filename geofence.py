#!/usr/bin/env python3
# dump10902/dump1090
# ./dump1090 --interactive --net
from __future__ import annotations

import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Literal, Never

from aircraft_json import aircraft_json_path, load_aircraft_object
from audio_device import device_spec_from_cli_and_env
from catalog import Catalog, audio_fields_from_stdout, resolve_db_path
from faa_registry import resolve_faa_db_path
from pass_tracker import (
    TAKE_SECONDS,
    ActionKind,
    Fix,
    PassTracker,
    TrackerAction,
    haversine_km,
)
from sbs import SbsRing, extract_icao, line_record
from site_config import CENTER_LAT as FENCE_CENTER_LAT
from site_config import CENTER_LON as FENCE_CENTER_LON
from take_metrics import closest_metrics, point_metrics
from type_designator import load_type_table

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUDIORECORD_CMD = os.path.join(SCRIPT_DIR, "audiorecord_cmd.py")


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

# Catalog gate. The mic uses pass_tracker (8.8 km track, CPA inside 4 km).
# The center is config.yaml, imported above.
FENCE_RADIUS_KM = 4.0
ALTITUDE_BREACH_FT = 10000
WAV_RECORDING_SECONDS = 90

# Global flag to track if audio recording is in progress
audio_in_progress = False
audio_lock = threading.Lock()

MessageKind = Literal["position", "velocity"]


def assert_never(value: Never) -> None:
    raise RuntimeError(f"unhandled value: {value!r}")


@dataclass(frozen=True)
class SbsMessage:
    kind: MessageKind
    icao: str
    callsign: str
    alt_ft: float | None
    lat: float | None
    lon: float | None
    groundspeed_kt: float | None
    track_deg: float | None


def _float_or_none(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_sbs_line(line: str) -> SbsMessage | None:
    parts = line.strip().split(",")
    if len(parts) < 16 or parts[0] != "MSG":
        return None
    icao = parts[4].strip()
    if not icao:
        return None
    callsign = parts[10].strip()
    transmission = parts[1]
    if transmission == "3":
        lat = _float_or_none(parts[14])
        lon = _float_or_none(parts[15])
        if lat is None or lon is None:
            return None
        return SbsMessage(
            kind="position",
            icao=icao,
            callsign=callsign,
            alt_ft=_float_or_none(parts[11]),
            lat=lat,
            lon=lon,
            groundspeed_kt=None,
            track_deg=None,
        )
    if transmission == "4":
        return SbsMessage(
            kind="velocity",
            icao=icao,
            callsign=callsign,
            alt_ft=None,
            lat=None,
            lon=None,
            groundspeed_kt=_float_or_none(parts[12]),
            track_deg=_float_or_none(parts[13]),
        )
    return None


def actions_for_message(
    tracker: PassTracker,
    message: SbsMessage,
    now: float,
) -> list[TrackerAction]:
    kind = message.kind
    if kind == "position":
        if message.lat is None or message.lon is None:
            return tracker.poll(now)
        alt_ft = 0.0 if message.alt_ft is None else message.alt_ft
        actions = tracker.update(
            Fix(
                icao=message.icao,
                t=now,
                lat=message.lat,
                lon=message.lon,
                alt_ft=alt_ft,
            )
        )
        actions.extend(tracker.poll(now))
        return actions
    if kind == "velocity":
        tracker.note_velocity(
            message.icao,
            now,
            message.groundspeed_kt,
            message.track_deg,
        )
        return tracker.poll(now)
    assert_never(kind)


def audio_device_arg(environ=None):
    """MOTORID_AUDIO_DEVICE: index or name substring. Blank/unset means auto."""
    if environ is None:
        environ = os.environ
    return device_spec_from_cli_and_env(None, environ)


def build_audiorecord_cmd(icao, duration=WAV_RECORDING_SECONDS, device=None):
    cmd = [
        sys.executable,
        AUDIORECORD_CMD,
        "--duration",
        str(duration),
        "--icao",
        str(icao),
    ]
    if device is not None and str(device).strip() != "":
        cmd.extend(["--device", str(device)])
    return cmd


def haversine_distance(lat1, lon1, lat2, lon2):
    """Calculate distance between two points in kilometers"""
    radius = 6371
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    c = 2 * math.asin(math.sqrt(a))
    return radius * c


def is_in_geofence(lat, lon, radius_km=None):
    distance = haversine_distance(FENCE_CENTER_LAT, FENCE_CENTER_LON, lat, lon)
    limit = FENCE_RADIUS_KM if radius_km is None else radius_km
    return distance <= limit


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _position_from_parsed(parsed):
    """MSG,3 lat/lon/alt for the gate. Blank altitude is 0 only for the gate."""
    if not parsed or str(parsed.get("msg_type")) != "3":
        return None
    if not parsed.get("lat") or not parsed.get("lon"):
        return None
    try:
        lat = float(parsed["lat"])
        lon = float(parsed["lon"])
        altitude = int(parsed["altitude"]) if parsed.get("altitude") else 0
    except (TypeError, ValueError):
        return None
    return lat, lon, altitude


def _catalog_icao(icao: str) -> str:
    text = str(icao).strip()
    if text.startswith("~"):
        text = text[1:]
    return text.lower()


class TakeRecorder:
    def __init__(self) -> None:
        self.proc: subprocess.Popen[str] | None = None
        self.icao: str | None = None
        self._signaled = False

    def busy(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, icao: str) -> bool:
        if self.busy():
            return False
        self.reap()
        if not RECORD_AUDIO:
            return False
        self.proc = subprocess.Popen(
            build_audiorecord_cmd(
                _catalog_icao(icao),
                int(TAKE_SECONDS),
                audio_device_arg(),
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.icao = icao
        self._signaled = False
        return True

    def signal_stop(self) -> bool:
        if not self.busy() or self.proc is None:
            return False
        if not self._signaled:
            self._signaled = True
            self.proc.send_signal(signal.SIGINT)
        return True

    def reap(self) -> tuple[str, str] | None:
        if self.proc is None or self.proc.poll() is None:
            return None
        icao = self.icao or ""
        code = self.proc.returncode
        stdout = ""
        if self.proc.stdout is not None:
            stdout = self.proc.stdout.read() or ""
        if code not in (0, -signal.SIGINT, 130):
            print(f"   Recorder exited with code {code}")
        self.proc = None
        self.icao = None
        self._signaled = False
        return icao, stdout

    def shutdown(self) -> None:
        if self.signal_stop() and self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                self.proc.wait(timeout=2)
        self.reap()


def apply_action(
    action: TrackerAction,
    tracker: PassTracker,
    recorder: TakeRecorder,
) -> None:
    kind = action.kind
    if kind is ActionKind.START:
        print("🚨 GEOFENCE BREACH DETECTED!")
        print(f"   ICAO: {action.icao} ({action.reason})")
        if not RECORD_AUDIO:
            print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
            tracker.note_recording_ended(action.icao)
            return
        print(f"   Recording Audio, duration of: {int(TAKE_SECONDS)}")
        try:
            launched = recorder.start(action.icao)
        except OSError as exc:
            print(f"   ERROR: could not start recorder: {exc}")
            tracker.note_recording_ended(action.icao)
            return
        if not launched:
            tracker.note_recording_ended(action.icao)
        return
    if kind is ActionKind.STOP:
        # The recorder's own duration cap saves a normal take. SIGINT is for
        # leaving early; sending it as the cap expires can interrupt the save.
        if action.reason == "cap":
            if not recorder.busy():
                tracker.note_recording_ended(action.icao)
            return
        print(f"   Stopping take for {action.icao} ({action.reason})")
        if not recorder.signal_stop():
            tracker.note_recording_ended(action.icao)
        return
    assert_never(kind)


def service(
    tracker: PassTracker,
    recorder: TakeRecorder,
    now: float,
    on_finished: Callable[[str, str], None] | None = None,
) -> None:
    for action in tracker.poll(now):
        apply_action(action, tracker, recorder)
    finished = recorder.reap()
    if finished is None:
        return
    icao, stdout = finished
    tracker.note_recording_ended(icao)
    print(f"   Audio recording finished for {icao}")
    if stdout.strip():
        print(stdout.rstrip())
    if on_finished is not None:
        on_finished(icao, stdout)


class CaptureSession:
    """Archive every SBS line for a hex onto a take, then optionally record audio.

    The gate is still the first in-volume MSG,3. Lines keep landing on the open
    take after the aircraft leaves, until the take is closed (WAV end, or the
    same window when recording is off).
    """

    def __init__(
        self,
        catalog: Catalog,
        ring: SbsRing = None,
        aircraft_path: str = None,
        type_table: dict = None,
        record_audio: bool = None,
        fence_radius_km: float = None,
        altitude_breach_ft: int = None,
        recording_seconds: int = None,
        hold_open: bool = False,
    ):
        self.catalog = catalog
        self.ring = ring if ring is not None else SbsRing()
        self.aircraft_path = aircraft_path
        self.type_table = type_table if type_table is not None else {}
        self.record_audio = RECORD_AUDIO if record_audio is None else record_audio
        self.fence_radius_km = FENCE_RADIUS_KM if fence_radius_km is None else fence_radius_km
        self.altitude_breach_ft = (
            ALTITUDE_BREACH_FT if altitude_breach_ft is None else altitude_breach_ft
        )
        self.recording_seconds = (
            WAV_RECORDING_SECONDS if recording_seconds is None else recording_seconds
        )
        self.hold_open = hold_open
        self.latched = set()
        self.open_takes = {}
        self.threads = []
        self._lock = threading.Lock()

    def ingest(self, raw: str, recv_at: str = None):
        text = str(raw).strip()
        if not text:
            return None
        recv_at = recv_at or _utc_now()
        ident = extract_icao(text)
        record = line_record(text, recv_at)
        icao24 = None if ident is None else ident[0]
        position = _position_from_parsed(record["parsed"])
        breach_edge = False
        flight = "N/A"
        lat = lon = altitude = None
        if position is not None and icao24 is not None:
            lat, lon, altitude = position
            parsed = record["parsed"] or {}
            flight = parsed.get("callsign") or "N/A"
            distance = haversine_distance(lat, lon, FENCE_CENTER_LAT, FENCE_CENTER_LON)
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(
                f"[{timestamp}] ICAO: {icao24.upper()}, Flight: {flight}, Alt: {altitude}ft, "
                f"Lat: {lat:.4f}, Lon: {lon:.4f}, Distance: {distance:.2f}km"
            )
            inside = distance <= self.fence_radius_km and altitude <= self.altitude_breach_ft
            if inside and icao24 not in self.latched:
                breach_edge = True
                self.latched.add(icao24)
            elif not inside:
                self.latched.discard(icao24)

        take_id = None
        with self._lock:
            if breach_edge:
                self._close_unlocked(icao24)
                self.ring.push(icao24, record)
                take_id = self._open_unlocked(icao24, recv_at)
            elif icao24 and icao24 in self.open_takes:
                take_id = self.open_takes[icao24]
                self.catalog.insert_sbs_lines(take_id, [record])
                self.catalog.refresh_derived(take_id, self.type_table)
            elif icao24:
                self.ring.push(icao24, record)

        if take_id is not None and not breach_edge:
            metrics = point_metrics(
                record.get("parsed"),
                FENCE_CENTER_LAT,
                FENCE_CENTER_LON,
            )
            if metrics is not None:
                self.catalog.record_closest_metrics(take_id, metrics)

        if breach_edge and take_id is not None:
            self._on_breach(icao24, flight, lat, lon, altitude, take_id)
        return take_id

    def close_take(self, icao24: str, take_id: int = None) -> None:
        """Drop the open take for this hex. A stale id does not close a newer take."""
        with self._lock:
            if take_id is not None and self.open_takes.get(icao24) != take_id:
                return
            self._close_unlocked(icao24)

    def _close_unlocked(self, icao24: str) -> None:
        self.open_takes.pop(icao24, None)

    def _open_unlocked(self, icao24: str, recv_at: str) -> int:
        pre_roll = self.ring.dump(icao24)
        take_id = self.catalog.open_take(
            icao24,
            recv_at,
            self.fence_radius_km,
            self.altitude_breach_ft,
        )
        self.catalog.insert_sbs_lines(take_id, pre_roll)
        metrics = closest_metrics(
            pre_roll,
            FENCE_CENTER_LAT,
            FENCE_CENTER_LON,
        )
        if metrics is not None:
            self.catalog.record_closest_metrics(take_id, metrics)
        if self.aircraft_path:
            payload = load_aircraft_object(self.aircraft_path, icao24)
            if payload is not None:
                self.catalog.insert_snapshot(take_id, payload, recv_at)
        self.catalog.refresh_derived(take_id, self.type_table)
        self.open_takes[icao24] = take_id
        return take_id

    def _on_breach(self, icao24, flight, lat, lon, altitude, take_id) -> None:
        print("🚨 GEOFENCE BREACH DETECTED!")
        print(f"   ICAO: {icao24.upper()}, Flight: {flight}")
        print(f"   Position: {lat:.4f}, {lon:.4f}, Altitude: {altitude}ft")
        print(f"   Take: {take_id}")
        if self.hold_open:
            print("   Audio waits for closest approach.")
            return
        if not self.record_audio:
            print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
            timer = threading.Timer(
                self.recording_seconds,
                lambda hex_id=icao24, tid=take_id: self.close_take(hex_id, tid),
            )
            timer.daemon = True
            timer.start()
        else:
            print("   Initiating audio recording...")
            thread = trigger_action(
                icao24,
                flight,
                lat,
                lon,
                altitude,
                on_done=lambda result, hex_id=icao24, tid=take_id: self._on_recorded(
                    hex_id, tid, result
                ),
                announce=False,
                duration=self.recording_seconds,
            )
            if thread is not None:
                self.threads.append(thread)
        print(f"   Action triggered for {icao24.upper()}, {flight}")

    def _on_recorded(self, icao24: str, take_id: int, result) -> None:
        stdout = ""
        if result is not None:
            stdout = getattr(result, "stdout", "") or ""
        fields = audio_fields_from_stdout(
            stdout,
            audio_device_arg(),
            self.recording_seconds,
        )
        if fields["wav_path"]:
            self.catalog.patch_audio(
                take_id,
                fields["wav_path"],
                fields["audio_fs"],
                fields["audio_duration_s"],
                fields["audio_device"],
                fields["audio_mean"],
                fields["audio_range"],
            )
        self.catalog.refresh_derived(take_id, self.type_table)
        self.close_take(icao24, take_id)

    def attach_recording(self, icao: str, stdout: str) -> None:
        """Patch a closest-approach WAV onto the open catalog take, then close it."""
        key = _catalog_icao(icao)
        take_id = self.open_takes.get(key)
        if take_id is None:
            return
        fields = audio_fields_from_stdout(stdout, audio_device_arg(), int(TAKE_SECONDS))
        if fields["wav_path"]:
            self.catalog.patch_audio(
                take_id,
                fields["wav_path"],
                fields["audio_fs"],
                fields["audio_duration_s"],
                fields["audio_device"],
                fields["audio_mean"],
                fields["audio_range"],
            )
            self.catalog.refresh_derived(take_id, self.type_table)
        self.close_take(key, take_id)


def trigger_action(icao, flight, lat, lon, altitude, on_done=None, announce=True, duration=None):
    if announce:
        print("🚨 GEOFENCE BREACH DETECTED!")
        print(f"   ICAO: {icao}, Flight: {flight}")
        print(f"   Position: {lat:.4f}, {lon:.4f}, Altitude: {altitude}ft")
    if not RECORD_AUDIO:
        if announce:
            print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
        return None
    if announce:
        print("   Initiating audio recording...")

    def run_audio_recording():
        global audio_in_progress
        result = None

        while True:
            with audio_lock:
                if not audio_in_progress:
                    audio_in_progress = True
                    print("   Audio recording started - acquiring lock")
                    break
            time.sleep(0.1)

        try:
            record_for = WAV_RECORDING_SECONDS if duration is None else duration
            print(f"   Recording Audio, duration of: {record_for}")
            result = subprocess.run(
                build_audiorecord_cmd(
                    icao,
                    record_for,
                    audio_device_arg(),
                ),
                check=True,
                capture_output=True,
                text=True,
            )

            print("   Audio recording completed successfully")
            print(f"   Return code: {result.returncode}")
            if result.stdout:
                print(f"   STDOUT: {result.stdout}")
            if result.stderr:
                print(f"   STDERR: {result.stderr}")

        except subprocess.CalledProcessError as exc:
            result = exc
            print(f"   ERROR: subprocess failed with return code {exc.returncode}")
            if exc.stdout:
                print(f"   STDOUT: {exc.stdout}")
            print(f"   Error output: {exc.stderr}")
        except FileNotFoundError:
            print("   ERROR: audiorecord_cmd.py not found at specified path")
            print("   Please verify the path to audiorecord_cmd.py")
        except Exception as exc:
            print(f"   ERROR: Unexpected error occurred: {exc}")
        finally:
            with audio_lock:
                audio_in_progress = False
                print("   Audio recording finished - releasing lock")
            if on_done is not None:
                on_done(result)

    audio_thread = threading.Thread(target=run_audio_recording)
    audio_thread.daemon = True
    audio_thread.start()
    print("   Audio recording thread started")
    return audio_thread


def _handle_line(
    tracker: PassTracker,
    recorder: TakeRecorder,
    line: str,
    now: float,
) -> None:
    message = parse_sbs_line(line)
    if message is None:
        return
    if message.kind == "position" and message.lat is not None and message.lon is not None:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        distance = haversine_km(
            message.lat,
            message.lon,
            tracker.center_lat,
            tracker.center_lon,
        )
        flight = message.callsign or "N/A"
        alt = int(message.alt_ft) if message.alt_ft is not None else 0
        print(
            f"[{timestamp}] ICAO: {message.icao}, Flight: {flight}, Alt: {alt}ft, "
            f"Lat: {message.lat:.4f}, Lon: {message.lon:.4f}, Distance: {distance:.2f}km"
        )
    for action in actions_for_message(tracker, message, now):
        apply_action(action, tracker, recorder)


def _feed_line(
    session: CaptureSession,
    tracker: PassTracker,
    recorder: TakeRecorder,
    line: str,
    now: float,
) -> None:
    session.ingest(line)
    message = parse_sbs_line(line)
    if message is None:
        return
    for action in actions_for_message(tracker, message, now):
        apply_action(action, tracker, recorder)


def _close_departed(session: CaptureSession, recorder: TakeRecorder) -> None:
    """Drop catalog takes that have left the gate while the mic is free."""
    if recorder.busy():
        return
    for icao24 in list(session.open_takes):
        if icao24 not in session.latched:
            session.close_take(icao24)


def _sigterm_as_interrupt(_signum, _frame):
    """systemctl stop sends SIGTERM. Treat it like Ctrl+C so cleanup runs."""
    raise KeyboardInterrupt


def monitor_network() -> int:
    """Run until stopped. 0 is a clean stop; anything else asks systemd to restart."""
    faa_db = resolve_faa_db_path()
    catalog = Catalog(resolve_db_path(), faa_db_path=faa_db)
    sock = None
    recorder = TakeRecorder()
    exit_code = 0
    try:
        try:
            json_path = aircraft_json_path()
        except ValueError as exc:
            print(f"Error: {exc}")
            return 0
        try:
            type_table = load_type_table()
        except OSError as exc:
            print(f"Type table unavailable ({exc}); derived make/model will be empty.")
            type_table = {}
        session = CaptureSession(
            catalog,
            aircraft_path=json_path,
            type_table=type_table,
            record_audio=False,
            hold_open=True,
        )
        tracker = PassTracker()

        def on_finished(icao: str, stdout: str) -> None:
            session.attach_recording(icao, stdout)

        print("Starting dump1090/readsb monitoring...")
        print(f"Connecting to {DUMP1090_HOST}:{DUMP1090_PORT}")
        print(f"Catalog gate: {FENCE_RADIUS_KM} km, ≤ {ALTITUDE_BREACH_FT} ft")
        print(f"Catalog: {catalog.path}")
        if os.path.isfile(faa_db):
            print(f"FAA index: {faa_db}")
        else:
            print(f"FAA index: none at {faa_db} (recording continues)")
        print(f"Audio recording: {'on' if RECORD_AUDIO else 'off'}")
        device = audio_device_arg()
        if device:
            print(f"Audio device: {device} (MOTORID_AUDIO_DEVICE)")
        else:
            print("Audio device: auto (prefer USB capture)")
        print()

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect((DUMP1090_HOST, DUMP1090_PORT))
        sock.settimeout(1.0)

        buffer = ""
        while True:
            try:
                data = sock.recv(1024)
            except TimeoutError:
                service(tracker, recorder, time.time(), on_finished)
                continue
            if not data:
                print("SBS stream closed.")
                exit_code = 1
                break
            buffer += data.decode("utf-8", errors="ignore")

            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                now = time.time()
                _feed_line(session, tracker, recorder, line, now)
                service(tracker, recorder, now, on_finished)
                _close_departed(session, recorder)
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
        exit_code = 0
    except Exception as exc:
        print(f"Error in monitoring: {exc}")
        exit_code = 1
    finally:
        recorder.shutdown()
        if sock is not None:
            sock.close()
        catalog.close()
    return exit_code


def main() -> int:
    signal.signal(signal.SIGTERM, _sigterm_as_interrupt)
    return monitor_network()


if __name__ == "__main__":
    raise SystemExit(main())
