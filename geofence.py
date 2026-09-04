#!/usr/bin/env python3
# dump10902/dump1090
# ./dump1090 --interactive --net
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from audiorecord_cmd import has_input_device
from sbs1 import (
    AircraftState,
    apply_update,
    haversine_km,
    in_geofence,
    is_approaching,
    parse_sbs1_line,
    update_from_readsb,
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


def _env_path(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip()


DUMP1090_HOST = os.environ.get("DUMP1090_HOST", _default_dump1090_host())
DUMP1090_PORT = int(os.environ.get("DUMP1090_PORT", "30003"))
RECORD_AUDIO = _env_flag("MOTORID_RECORD", default=sys.platform != "darwin")
MOTORID_APPROACH = _env_flag("MOTORID_APPROACH", default=False)
MOTORID_SURFACE = _env_flag("MOTORID_SURFACE", default=False)
MOTORID_JSON = _env_path("MOTORID_JSON", "/run/readsb/aircraft.json")

FENCE_CENTER_LAT = 42.52862
FENCE_CENTER_LON = -71.34803
FENCE_RADIUS_KM = 8.8
ALTITUDE_BREACH_FT = 7500
WAV_RECORDING_SECONDS = 90
DWELL_POSITIONS = 3
SOCKET_TIMEOUT_S = 30.0
RECONNECT_MIN_S = 1.0
RECONNECT_MAX_S = 30.0
LATCH_EXPIRE_S = 45.0
JSON_POLL_S = 1.0
RECORD_QUEUE_TIMEOUT_S = WAV_RECORDING_SECONDS + 10
RECORDINGS_DIR = _env_path(
    "MOTORID_RECORDINGS", os.path.join(SCRIPT_DIR, "recordings")
)
TRACKS_DIR = os.path.join(RECORDINGS_DIR, "tracks")
STOP_DIR = os.path.join(RECORDINGS_DIR, "stop")

audio_in_progress = False
audio_lock = threading.Lock()


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2)


def is_in_geofence(lat: float, lon: float) -> bool:
    return in_geofence(lat, lon, FENCE_CENTER_LAT, FENCE_CENTER_LON, FENCE_RADIUS_KM)


class LatchBook:
    def __init__(self, expire_s: float) -> None:
        self.expire_s = expire_s
        self._last_pos: dict[str, float] = {}

    def expire_stale(self, now: float) -> list[str]:
        gone = [
            icao for icao, seen in self._last_pos.items() if now - seen > self.expire_s
        ]
        for icao in gone:
            del self._last_pos[icao]
        return gone

    def is_active(self, icao: str, now: float) -> bool:
        self.expire_stale(now)
        return icao in self._last_pos

    def mark(self, icao: str, now: float) -> None:
        self._last_pos[icao] = now

    def clear(self, icao: str) -> None:
        self._last_pos.pop(icao, None)


@dataclass
class Decision:
    dist_km: float | None
    in_fence: bool
    altitude_ok: bool
    is_qualified: bool
    should_trigger: bool
    should_clear_latch: bool
    should_stop_record: bool
    approach_ok: bool


def decide(
    state: AircraftState,
    latch: LatchBook,
    cfg: dict[str, Any],
    now: float,
    had_position: bool,
) -> Decision:
    if (
        not had_position
        or state.lat is None
        or state.lon is None
    ):
        return Decision(None, False, False, False, False, False, False, True)

    dist = haversine_km(
        state.lat, state.lon, cfg["center_lat"], cfg["center_lon"]
    )
    in_fence = dist <= cfg["radius_km"]
    altitude_ok = (
        state.altitude_ft is not None and state.altitude_ft <= cfg["altitude_ft"]
    )
    surface_ok = bool(cfg.get("surface")) and bool(state.on_ground)
    is_qualified = in_fence and (altitude_ok or surface_ok)
    prev_dist = state.last_dist_km
    if cfg.get("approach"):
        approach_ok = is_approaching(
            state.lat,
            state.lon,
            cfg["center_lat"],
            cfg["center_lon"],
            prev_dist,
            state.track_deg,
        )
    else:
        approach_ok = True

    should_trigger = False
    should_clear_latch = False
    should_stop_record = False
    latched = latch.is_active(state.icao, now)

    if is_qualified:
        state.in_fence_streak += 1
        if latched:
            latch.mark(state.icao, now)
        elif state.in_fence_streak >= cfg["dwell"] and approach_ok:
            should_trigger = True
    else:
        state.in_fence_streak = 0
        if latched:
            should_clear_latch = True
            should_stop_record = True

    state.last_dist_km = dist
    return Decision(
        dist_km=dist,
        in_fence=in_fence,
        altitude_ok=altitude_ok,
        is_qualified=is_qualified,
        should_trigger=should_trigger,
        should_clear_latch=should_clear_latch,
        should_stop_record=should_stop_record,
        approach_ok=approach_ok,
    )


def append_track_jsonl(
    directory: str | os.PathLike[str],
    ts: str,
    record: dict[str, Any],
    day: str | None = None,
) -> str:
    os.makedirs(directory, exist_ok=True)
    if day is None:
        day = ts[:10].replace("-", "")
    path = os.path.join(str(directory), f"{day}.jsonl")
    payload = dict(record)
    payload.setdefault("ts", ts)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload) + "\n")
    return path


def acquire_record_slot(
    icao: str,
    *,
    try_acquire: Callable[[], bool],
    timeout_s: float,
    interval_s: float = 0.1,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> bool:
    if try_acquire():
        return True
    printed = False
    deadline = now() + timeout_s
    while now() < deadline:
        if not printed:
            log(f"recording in progress; queuing {icao}")
            printed = True
        if try_acquire():
            return True
        sleep(interval_s)
    log(f"dropped {icao}")
    return False


def connect_with_retry(
    host: str,
    port: int,
    timeout: float,
    min_s: float,
    max_s: float,
    log: Callable[[str], None],
    sleep: Callable[[float], None],
    sock_factory: Callable[..., socket.socket] | None = None,
) -> socket.socket:
    factory = sock_factory or socket.create_connection
    backoff = min_s
    while True:
        try:
            sock = factory((host, port), timeout)
            sock.settimeout(timeout)
            log(f"Connected to {host}:{port}")
            return sock
        except OSError as exc:
            log(f"SBS1 connect failed {host}:{port}: {exc}; retry in {backoff}s")
            sleep(backoff)
            backoff = min(backoff * 2, max_s)


def run_session(
    sock: socket.socket,
    on_line: Callable[[str], None],
    on_silence: Callable[[], None],
    recv_size: int = 1024,
) -> str:
    buffer = ""
    while True:
        try:
            data = sock.recv(recv_size)
        except (TimeoutError, socket.timeout):
            on_silence()
            return "silence"
        if not data:
            return "closed"
        if isinstance(data, bytes):
            text = data.decode("utf-8", errors="ignore")
        else:
            text = data
        buffer += text
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.strip()
            if line:
                on_line(line)


def stop_path_for(icao: str) -> str:
    return os.path.join(STOP_DIR, icao)


def write_stop_file(icao: str) -> str:
    os.makedirs(STOP_DIR, exist_ok=True)
    path = stop_path_for(icao)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("stop\n")
    return path


def clear_stop_file(icao: str) -> None:
    path = stop_path_for(icao)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return None


def fence_config() -> dict[str, Any]:
    return {
        "center_lat": FENCE_CENTER_LAT,
        "center_lon": FENCE_CENTER_LON,
        "radius_km": FENCE_RADIUS_KM,
        "altitude_ft": ALTITUDE_BREACH_FT,
        "dwell": DWELL_POSITIONS,
        "approach": MOTORID_APPROACH,
        "surface": MOTORID_SURFACE,
    }


class Recorder:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.active: dict[str, threading.Thread] = {}

    def _try_acquire(self) -> bool:
        global audio_in_progress
        with audio_lock:
            if audio_in_progress:
                return False
            audio_in_progress = True
            return True

    def _release(self) -> None:
        global audio_in_progress
        with audio_lock:
            audio_in_progress = False
            print("   Audio recording finished - releasing lock")

    def start(self, state: AircraftState) -> None:
        flight = state.callsign or "N/A"
        print("GEOFENCE BREACH DETECTED!")
        print(f"   ICAO: {state.icao}, Flight: {flight}")
        if state.lat is not None and state.lon is not None:
            alt = (
                f"{state.altitude_ft}ft"
                if state.altitude_ft is not None
                else "unknown"
            )
            print(f"   Position: {state.lat:.4f}, {state.lon:.4f}, Altitude: {alt}")
        if not self.enabled:
            print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
            return
        if not has_input_device():
            print("   Skipping audio (no input device).")
            return
        print("   Initiating audio recording...")
        icao = state.icao

        def run_audio_recording() -> None:
            got_lock = acquire_record_slot(
                icao,
                try_acquire=self._try_acquire,
                timeout_s=RECORD_QUEUE_TIMEOUT_S,
            )
            if not got_lock:
                return
            try:
                clear_stop_file(icao)
                os.makedirs(STOP_DIR, exist_ok=True)
                print(f"   Recording Audio, max duration of: {WAV_RECORDING_SECONDS}")
                result = subprocess.run(
                    [
                        sys.executable,
                        AUDIORECORD_CMD,
                        "--duration",
                        str(WAV_RECORDING_SECONDS),
                        "--icao",
                        str(icao),
                        "--stop-file",
                        stop_path_for(icao),
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    print("   Audio recording completed successfully")
                    print(f"   Return code: {result.returncode}")
                    if result.stdout:
                        print(f"   STDOUT: {result.stdout}")
                    if result.stderr:
                        print(f"   STDERR: {result.stderr}")
                else:
                    print(
                        f"   ERROR: recorder exited with return code {result.returncode}"
                    )
                    if result.stdout:
                        print(f"   STDOUT: {result.stdout}")
                    if result.stderr:
                        print(f"   STDERR: {result.stderr}")
            except FileNotFoundError:
                print("   ERROR: audiorecord_cmd.py not found at specified path")
                print("   Please verify the path to audiorecord_cmd.py")
            except Exception as exc:
                print(f"   ERROR: Unexpected error occurred: {exc}")
            finally:
                clear_stop_file(icao)
                self._release()
                self.active.pop(icao, None)

        thread = threading.Thread(target=run_audio_recording, daemon=False)
        self.active[icao] = thread
        thread.start()
        print("   Audio recording thread started")

    def request_stop(self, icao: str) -> None:
        if icao in self.active:
            write_stop_file(icao)

    def shutdown(self) -> None:
        for icao in list(self.active):
            write_stop_file(icao)
        for thread in list(self.active.values()):
            thread.join(timeout=5)


class MonitorEngine:
    def __init__(self, recorder: Recorder | None = None) -> None:
        self.states: dict[str, AircraftState] = {}
        self.latch = LatchBook(LATCH_EXPIRE_S)
        self.cfg = fence_config()
        self.recorder = recorder or Recorder(RECORD_AUDIO)
        self.last_json_poll = 0.0

    def handle_line(self, line: str) -> None:
        update = parse_sbs1_line(line)
        if update is None:
            return
        state = self.states.setdefault(update.icao, AircraftState(icao=update.icao))
        apply_update(state, update, now=time.monotonic())
        had_position = update.lat is not None and update.lon is not None
        self.after_update(state, had_position)

    def after_update(self, state: AircraftState, had_position: bool) -> None:
        now = time.monotonic()
        for expired in self.latch.expire_stale(now):
            print(f"Latch expired for {expired} (no position for {LATCH_EXPIRE_S:.0f}s)")
            self.recorder.request_stop(expired)
        result = decide(state, self.latch, self.cfg, now, had_position)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if had_position and state.lat is not None and state.lon is not None:
            flight = state.callsign or "N/A"
            alt = (
                f"{state.altitude_ft}ft"
                if state.altitude_ft is not None
                else "unknown"
            )
            extras = []
            if state.gs_kt is not None:
                extras.append(f"GS: {state.gs_kt:.0f}kt")
            if state.track_deg is not None:
                extras.append(f"Track: {state.track_deg:.0f}")
            if state.vrate_fpm is not None:
                extras.append(f"VRate: {state.vrate_fpm:.0f}")
            if state.squawk:
                extras.append(f"Squawk: {state.squawk}")
            extra = (", " + ", ".join(extras)) if extras else ""
            print(
                f"[{ts}] ICAO: {state.icao}, Flight: {flight}, "
                f"Alt: {alt}, Lat: {state.lat:.4f}, Lon: {state.lon:.4f}, "
                f"Distance: {result.dist_km:.2f}km{extra}"
            )
            append_track_jsonl(
                TRACKS_DIR,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                {
                    "icao": state.icao,
                    "callsign": state.callsign,
                    "lat": state.lat,
                    "lon": state.lon,
                    "alt": state.altitude_ft,
                    "dist_km": None if result.dist_km is None else round(result.dist_km, 3),
                    "gs": state.gs_kt,
                    "track": state.track_deg,
                    "vrate": state.vrate_fpm,
                    "in_fence": result.in_fence,
                    "breach": result.should_trigger,
                    "recording": result.should_trigger and self.recorder.enabled,
                },
            )
        if result.should_trigger:
            self.latch.mark(state.icao, now)
            self.recorder.start(state)
            print(f"[{ts}] Action triggered for {state.icao}, {state.callsign or 'N/A'}")
        if result.should_clear_latch:
            self.latch.clear(state.icao)
        if result.should_stop_record:
            self.recorder.request_stop(state.icao)

    def poll_aircraft_json(self, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()
        if not os.path.isfile(MOTORID_JSON):
            return
        if now - self.last_json_poll < JSON_POLL_S:
            return
        self.last_json_poll = now
        try:
            with open(MOTORID_JSON, encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"aircraft.json read failed: {exc}")
            return
        for aircraft in doc.get("aircraft") or []:
            hex_id = str(aircraft.get("hex") or "").strip().upper()
            if not hex_id:
                continue
            state = self.states.setdefault(hex_id, AircraftState(icao=hex_id))
            update_from_readsb(state, aircraft, now)
            had_position = state.lat is not None and state.lon is not None
            self.after_update(state, had_position)

    def tick(self) -> None:
        now = time.monotonic()
        for expired in self.latch.expire_stale(now):
            print(f"Latch expired for {expired} (no position for {LATCH_EXPIRE_S:.0f}s)")
            self.recorder.request_stop(expired)
        self.poll_aircraft_json(now)

    def shutdown(self) -> None:
        self.recorder.shutdown()


def trigger_action(
    icao: str,
    flight: str,
    lat: float,
    lon: float,
    altitude: int,
) -> None:
    """Compatibility wrapper for the old trigger entry point."""
    state = AircraftState(
        icao=icao,
        callsign=None if flight == "N/A" else flight,
        lat=lat,
        lon=lon,
        altitude_ft=altitude,
    )
    Recorder(RECORD_AUDIO).start(state)


def monitor_network(
    *,
    _connect: Callable[..., socket.socket] | None = None,
    _run_session: Callable[..., str] | None = None,
) -> None:
    print("Starting dump1090/readsb monitoring...")
    print(f"Connecting to {DUMP1090_HOST}:{DUMP1090_PORT}")
    print(f"Audio recording: {'on' if RECORD_AUDIO else 'off'}")
    print(
        f"Dwell: {DWELL_POSITIONS} positions; "
        f"approach={'on' if MOTORID_APPROACH else 'off'}; "
        f"surface={'on' if MOTORID_SURFACE else 'off'}\n"
    )
    engine = MonitorEngine()

    def connect(**kwargs: Any) -> socket.socket:
        if _connect is not None:
            return _connect(**kwargs)
        return connect_with_retry(
            host=DUMP1090_HOST,
            port=DUMP1090_PORT,
            timeout=SOCKET_TIMEOUT_S,
            min_s=RECONNECT_MIN_S,
            max_s=RECONNECT_MAX_S,
            log=print,
            sleep=time.sleep,
        )

    def session(
        sock: socket.socket,
        on_line: Callable[[str], None] | None = None,
        on_silence: Callable[[], None] | None = None,
        **_kwargs: Any,
    ) -> str:
        if _run_session is not None:
            return _run_session(sock, on_line=on_line, on_silence=on_silence)
        assert on_line is not None
        assert on_silence is not None
        return run_session(sock, on_line=on_line, on_silence=on_silence)

    try:
        while True:
            sock = connect(
                host=DUMP1090_HOST,
                port=DUMP1090_PORT,
                timeout=SOCKET_TIMEOUT_S,
                min_s=RECONNECT_MIN_S,
                max_s=RECONNECT_MAX_S,
                log=print,
                sleep=time.sleep,
            )
            try:
                def on_line(line: str) -> None:
                    engine.handle_line(line)
                    engine.tick()

                reason = session(
                    sock,
                    on_line=on_line,
                    on_silence=engine.tick,
                )
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
            if reason == "closed":
                print(f"SBS1 stream closed {DUMP1090_HOST}:{DUMP1090_PORT}")
            elif reason == "silence":
                print(f"SBS1 silence {DUMP1090_HOST}:{DUMP1090_PORT}")
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
        engine.shutdown()


if __name__ == "__main__":
    monitor_network()
