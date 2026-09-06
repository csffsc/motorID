#!/usr/bin/env python3
"""Monitor a readsb SBS-1 stream and start audio capture in the geofence cylinder."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from adsb import (
    ALT_BARO_MAX_FT,
    FENCE_CENTER_LAT,
    FENCE_CENTER_LON,
    FENCE_RADIUS_KM,
    CaptureSession,
    GateResult,
    Track,
    aircraft_json_candidates,
    env_flag,
    format_log_ts,
    format_track_line,
    resolve_display_tz,
    is_in_geofence,
    resolve_readsb_host,
    resolve_sbs_port,
    local_slug,
    track_snapshot,
)
from aircraft_json import AircraftJsonPoller

# Cylinder helper kept under this name for the locked nomenclature.
is_in_geofence = is_in_geofence

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUDIORECORD_CMD = os.path.join(SCRIPT_DIR, "audiorecord_cmd.py")

READSB_HOST = resolve_readsb_host()
READSB_SBS_PORT = resolve_sbs_port()
READSB_AIRCRAFT_JSON_CANDIDATES = aircraft_json_candidates(READSB_HOST)
RECORD_AUDIO = env_flag("MOTORID_RECORD", default=sys.platform != "darwin")
WAV_RECORDING_SECONDS = 90

audio_in_progress = False
audio_lock = threading.Lock()


def write_sidecar(path: str, track: Track, extra: Optional[dict] = None) -> None:
    payload = track_snapshot(track, extra)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def start_capture(track: Track) -> str:
    print("CAPTURE ENTER")
    print(
        f"   icao24: {track.icao24} Callsign: {track.callsign or 'N/A'} "
        f"AltBaro: {track.alt_baro_ft}ft"
    )
    if track.lat is not None and track.lon is not None:
        print(f"   Position: {track.lat:.4f}, {track.lon:.4f}")
    stamp = local_slug()
    stem = f"recording_{track.icao24}_{stamp}"
    wav_name = f"{stem}.wav"
    sidecar_name = f"{stem}.json"
    write_sidecar(
        sidecar_name,
        track,
        extra={
            "wav": wav_name,
            "capture_started_at": datetime.now(timezone.utc),
        },
    )
    print(f"   Sidecar: {sidecar_name}")
    if not RECORD_AUDIO:
        print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
        return sidecar_name
    print("   Initiating audio recording...")

    def run_audio_recording() -> None:
        global audio_in_progress
        while True:
            with audio_lock:
                if not audio_in_progress:
                    audio_in_progress = True
                    print("   Audio recording started - acquiring lock")
                    break
            time.sleep(0.1)
        try:
            print(f"   Recording audio, duration of: {WAV_RECORDING_SECONDS}")
            result = subprocess.run(
                [
                    sys.executable,
                    AUDIORECORD_CMD,
                    "--duration",
                    str(WAV_RECORDING_SECONDS),
                    "--icao24",
                    track.icao24,
                    "--filename",
                    wav_name,
                    "--sidecar",
                    sidecar_name,
                ],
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
            print(f"   ERROR: subprocess failed with return code {exc.returncode}")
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

    audio_thread = threading.Thread(target=run_audio_recording)
    audio_thread.daemon = True
    audio_thread.start()
    print("   Audio recording thread started")
    return sidecar_name


def handle_gate(result: GateResult, timestamp: str, print_track: bool) -> None:
    track = result.track
    if print_track and track.lat is not None and track.lon is not None:
        print(format_track_line(track))
    if result.should_start_capture:
        start_capture(track)
        print(f"[{timestamp}] Capture started for {track.icao24}, {track.callsign or 'N/A'}")
    elif result.just_exited:
        print(f"[{timestamp}] Capture volume exit for {track.icao24}")


def monitor_network() -> None:
    session = CaptureSession(
        fence_lat=FENCE_CENTER_LAT,
        fence_lon=FENCE_CENTER_LON,
        fence_radius_km=FENCE_RADIUS_KM,
        alt_baro_max_ft=ALT_BARO_MAX_FT,
    )
    poller = AircraftJsonPoller(READSB_AIRCRAFT_JSON_CANDIDATES)
    poller.start()

    print("Starting readsb/dump1090 monitoring...")
    print(f"Connecting to {READSB_HOST}:{READSB_SBS_PORT}")
    print(f"aircraft.json candidates: {', '.join(READSB_AIRCRAFT_JSON_CANDIDATES)}")
    print(f"Audio recording: {'on' if RECORD_AUDIO else 'off'}")
    print(f"Display timezone: {getattr(resolve_display_tz(), 'key', 'America/New_York')}\n")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.connect((READSB_HOST, READSB_SBS_PORT))
    sock.settimeout(1.0)

    buffer = ""
    last_json_id = None
    last_sweep = time.monotonic()
    try:
        while True:
            try:
                chunk = sock.recv(1024)
            except socket.timeout:
                chunk = None
            if chunk == b"":
                break
            if chunk:
                buffer += chunk.decode("utf-8", errors="ignore")

            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                now = datetime.now(timezone.utc)
                result = session.ingest_sbs_line(line, now=now)
                if result is None:
                    continue
                timestamp = format_log_ts(now)
                handle_gate(result, timestamp, print_track=True)

            payload = poller.latest()
            payload_id = id(payload) if payload is not None else None
            if payload is not None and payload_id != last_json_id:
                last_json_id = payload_id
                now = datetime.now(timezone.utc)
                timestamp = format_log_ts(now)
                for result in session.ingest_aircraft_json(payload, now=now):
                    handle_gate(result, timestamp, print_track=False)

            if time.monotonic() - last_sweep >= 1.0:
                last_sweep = time.monotonic()
                now = datetime.now(timezone.utc)
                timestamp = format_log_ts(now)
                for result in session.sweep_stale(now=now):
                    handle_gate(result, timestamp, print_track=False)
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
    except Exception as exc:
        print(f"Error in monitoring: {exc}")
    finally:
        poller.stop()
        sock.close()


if __name__ == "__main__":
    monitor_network()
