#!/usr/bin/env python3
# dump10902/dump1090
# ./dump1090 --interactive --net
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Never

from pass_tracker import (
    TAKE_SECONDS,
    ActionKind,
    Fix,
    PassTracker,
    TrackerAction,
    haversine_km,
)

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


class TakeRecorder:
    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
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
            [
                sys.executable,
                AUDIORECORD_CMD,
                "--duration",
                str(int(TAKE_SECONDS)),
                "--icao",
                icao,
            ],
            stdin=subprocess.DEVNULL,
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

    def reap(self) -> str | None:
        if self.proc is None or self.proc.poll() is None:
            return None
        icao = self.icao
        code = self.proc.returncode
        if code not in (0, -signal.SIGINT, 130):
            print(f"   Recorder exited with code {code}")
        self.proc = None
        self.icao = None
        self._signaled = False
        return icao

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


def service(tracker: PassTracker, recorder: TakeRecorder, now: float) -> None:
    for action in tracker.poll(now):
        apply_action(action, tracker, recorder)
    finished = recorder.reap()
    if finished is not None:
        tracker.note_recording_ended(finished)
        print(f"   Audio recording finished for {finished}")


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


def monitor_network() -> None:
    tracker = PassTracker()
    recorder = TakeRecorder()

    print("Starting dump1090/readsb monitoring...")
    print(f"Connecting to {DUMP1090_HOST}:{DUMP1090_PORT}")
    print(f"Audio recording: {'on' if RECORD_AUDIO else 'off'}\n")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.connect((DUMP1090_HOST, DUMP1090_PORT))
    sock.settimeout(1.0)

    buffer = ""
    try:
        while True:
            try:
                data = sock.recv(1024)
            except TimeoutError:
                service(tracker, recorder, time.time())
                continue
            if not data:
                break
            buffer += data.decode("utf-8", errors="ignore")

            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                now = time.time()
                _handle_line(tracker, recorder, line, now)
                service(tracker, recorder, now)
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
    except Exception as exc:
        print(f"Error in monitoring: {exc}")
    finally:
        recorder.shutdown()
        sock.close()


if __name__ == "__main__":
    monitor_network()
