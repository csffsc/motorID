import json
import socket
from pathlib import Path

import geofence
from geofence import (
    LatchBook,
    MonitorEngine,
    Recorder,
    acquire_record_slot,
    append_track_jsonl,
    connect_with_retry,
    decide,
    run_session,
)
from sbs1 import AircraftState, apply_update, parse_sbs1_line
from tests.test_sbs1 import sbs1


FENCE = {
    "center_lat": 42.52862,
    "center_lon": -71.34803,
    "radius_km": 8.8,
    "altitude_ft": 7500,
    "dwell": 3,
    "approach": False,
    "surface": False,
}


def _state_from(*lines: str, now: float = 1.0) -> AircraftState:
    state = AircraftState(icao="XXXXXX")
    for i, line in enumerate(lines):
        apply_update(state, parse_sbs1_line(line), now=now + i)
    return state


def test_connect_retries_then_succeeds() -> None:
    calls = {"n": 0}
    sleeps: list[float] = []

    class Ok:
        def settimeout(self, _timeout: float) -> None:
            return None

    def factory(_addr: tuple[str, int], _timeout: float) -> Ok:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionRefusedError("down")
        return Ok()

    sock = connect_with_retry(
        "localhost",
        30003,
        timeout=1,
        min_s=1,
        max_s=30,
        log=lambda _msg: None,
        sleep=sleeps.append,
        sock_factory=factory,
    )
    assert calls["n"] == 2
    assert sleeps == [1]
    assert sock is not None


def test_run_session_returns_closed_on_eof() -> None:
    class EofSock:
        def recv(self, _n: int) -> bytes:
            return b""

    lines: list[str] = []
    reason = run_session(EofSock(), on_line=lines.append, on_silence=lambda: None)
    assert reason == "closed"
    assert lines == []


def test_run_session_returns_silence_on_timeout() -> None:
    class TimeoutSock:
        def recv(self, _n: int) -> bytes:
            raise socket.timeout()

    silenced = {"n": 0}
    reason = run_session(
        TimeoutSock(),
        on_line=lambda _line: None,
        on_silence=lambda: silenced.__setitem__("n", silenced["n"] + 1),
    )
    assert reason == "silence"
    assert silenced["n"] == 1


def test_run_session_reconnect_loop_connects_twice() -> None:
    connects = {"n": 0}

    class EofSock:
        def close(self) -> None:
            return None

        def settimeout(self, _timeout: float) -> None:
            return None

    def connect(**_kwargs: object) -> EofSock:
        connects["n"] += 1
        return EofSock()

    def session(_sock: object, **_kwargs: object) -> str:
        if connects["n"] >= 2:
            raise KeyboardInterrupt
        return "closed"

    geofence.monitor_network(
        _connect=connect,
        _run_session=session,
    )
    assert connects["n"] == 2


def test_latch_expires_after_silence() -> None:
    latch = LatchBook(expire_s=45)
    latch.mark("A1DE8D", now=0.0)
    assert latch.is_active("A1DE8D", now=44.0)
    expired = latch.expire_stale(now=46.0)
    assert expired == ["A1DE8D"]
    assert not latch.is_active("A1DE8D", now=46.0)


def test_leave_fence_clears_latch_immediately() -> None:
    latch = LatchBook(expire_s=45)
    latch.mark("ABC123", now=1.0)
    far = _state_from(sbs1(icao="ABC123", alt="4000", lat="42.00000", lon="-71.00000"))
    left = decide(far, latch, FENCE, now=2.0, had_position=True)
    assert left.should_clear_latch
    assert left.should_stop_record
    assert not left.should_trigger


def test_blank_alt_cannot_qualify() -> None:
    state = _state_from(sbs1(icao="ABC123", alt="", lat="42.52862", lon="-71.34803"))
    latch = LatchBook(expire_s=45)
    result = decide(state, latch, FENCE, now=1.0, had_position=True)
    assert not result.is_qualified
    assert not result.should_trigger


def test_dwell_requires_three_positions() -> None:
    latch = LatchBook(expire_s=45)
    state = AircraftState(icao="ABC123")
    line = sbs1(icao="ABC123", alt="4000", lat="42.52862", lon="-71.34803")
    triggers = []
    for i in range(3):
        apply_update(state, parse_sbs1_line(line), now=float(i + 1))
        result = decide(state, latch, FENCE, now=float(i + 1), had_position=True)
        triggers.append(result.should_trigger)
    assert triggers == [False, False, True]


def test_two_in_fence_points_do_not_trigger() -> None:
    latch = LatchBook(expire_s=45)
    state = AircraftState(icao="ABC123")
    line = sbs1(icao="ABC123", alt="4000", lat="42.52862", lon="-71.34803")
    for i in range(2):
        apply_update(state, parse_sbs1_line(line), now=float(i + 1))
        result = decide(state, latch, FENCE, now=float(i + 1), had_position=True)
    assert not result.should_trigger
    assert state.in_fence_streak == 2


def test_append_track_jsonl_writes_one_object(tmp_path: Path) -> None:
    path = append_track_jsonl(
        tmp_path,
        ts="2026-09-04T06:57:09",
        record={
            "ts": "2026-09-04T06:57:09",
            "icao": "A1DE8D",
            "callsign": None,
            "lat": 42.492,
            "lon": -71.3083,
            "alt": 9525,
            "dist_km": 5.22,
            "gs": None,
            "track": None,
            "vrate": None,
            "in_fence": True,
            "breach": False,
            "recording": False,
        },
        day="20260904",
    )
    lines = Path(path).read_text().strip().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["icao"] == "A1DE8D"
    assert payload["alt"] == 9525


def test_queue_prints_and_drops_when_lock_held() -> None:
    logs: list[str] = []
    clock = {"t": 0.0}

    def now() -> float:
        return clock["t"]

    def sleep(seconds: float) -> None:
        clock["t"] += seconds

    acquired = acquire_record_slot(
        icao="SECND1",
        try_acquire=lambda: False,
        timeout_s=1.0,
        interval_s=0.5,
        now=now,
        sleep=sleep,
        log=logs.append,
    )
    assert acquired is False
    assert any("queuing SECND1" in line for line in logs)
    assert any("dropped SECND1" in line for line in logs)


def test_queue_acquires_when_free() -> None:
    acquired = acquire_record_slot(
        icao="ABC123",
        try_acquire=lambda: True,
        timeout_s=1.0,
        interval_s=0.1,
        now=lambda: 0.0,
        sleep=lambda _s: None,
        log=lambda _m: None,
    )
    assert acquired is True


def test_approach_filter_skips_outbound() -> None:
    cfg = dict(FENCE)
    cfg["approach"] = True
    cfg["dwell"] = 1
    latch = LatchBook(expire_s=45)
    state = AircraftState(
        icao="ABC123",
        lat=42.5016,
        lon=-71.34803,
        altitude_ft=4000,
        track_deg=180.0,
        last_dist_km=1.0,
        in_fence_streak=0,
    )
    result = decide(state, latch, cfg, now=1.0, had_position=True)
    assert result.is_qualified
    assert not result.approach_ok
    assert not result.should_trigger


def test_approach_filter_allows_inbound() -> None:
    cfg = dict(FENCE)
    cfg["approach"] = True
    cfg["dwell"] = 1
    latch = LatchBook(expire_s=45)
    state = AircraftState(
        icao="ABC123",
        lat=42.50,
        lon=-71.34803,
        altitude_ft=4000,
        last_dist_km=5.0,
        in_fence_streak=0,
    )
    result = decide(state, latch, cfg, now=1.0, had_position=True)
    assert result.should_trigger


def test_surface_qualifies_without_altitude() -> None:
    cfg = dict(FENCE)
    cfg["surface"] = True
    cfg["dwell"] = 1
    latch = LatchBook(expire_s=45)
    state = AircraftState(
        icao="HEL001",
        lat=42.52862,
        lon=-71.34803,
        altitude_ft=None,
        on_ground=True,
    )
    result = decide(state, latch, cfg, now=1.0, had_position=True)
    assert result.is_qualified
    assert result.should_trigger


def test_poll_aircraft_json_upserts_state(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "aircraft.json"
    path.write_text(
        json.dumps(
            {
                "aircraft": [
                    {
                        "hex": "a1de8d",
                        "flight": "N123AB",
                        "lat": 42.52862,
                        "lon": -71.34803,
                        "alt_baro": 3500,
                        "gs": 180,
                        "track": 45,
                        "baro_rate": -256,
                        "squawk": "1200",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(geofence, "MOTORID_JSON", str(path))
    monkeypatch.setattr(geofence, "TRACKS_DIR", str(tmp_path / "tracks"))
    engine = MonitorEngine(recorder=Recorder(enabled=False))
    engine.last_json_poll = -10
    engine.poll_aircraft_json(now=10.0)
    state = engine.states["A1DE8D"]
    assert state.callsign == "N123AB"
    assert state.altitude_ft == 3500
    assert state.gs_kt == 180
    assert state.squawk == "1200"
    tracks = list((tmp_path / "tracks").glob("*.jsonl"))
    assert len(tracks) == 1


def test_surface_off_does_not_qualify_ground_without_alt() -> None:
    latch = LatchBook(expire_s=45)
    state = AircraftState(
        icao="HEL001",
        lat=42.52862,
        lon=-71.34803,
        altitude_ft=None,
        on_ground=True,
    )
    result = decide(state, latch, FENCE, now=1.0, had_position=True)
    assert not result.is_qualified
