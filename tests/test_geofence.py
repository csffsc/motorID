"""SBS/geofence hardening tests. No dump1090, SDR stick, or microphone."""

from __future__ import annotations

import io
import os
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

import geofence


def msg3(
    icao: str = "ABC123",
    alt: str = "1000",
    lat: str = "42.52862",
    lon: str = "-71.34803",
    flight: str = "TEST",
) -> str:
    parts = [""] * 16
    parts[0] = "MSG"
    parts[1] = "3"
    parts[4] = icao
    parts[10] = flight
    parts[11] = alt
    parts[14] = lat
    parts[15] = lon
    return ",".join(parts)


class ParseIcaoTests(unittest.TestCase):
    def test_accepts_six_hex(self) -> None:
        self.assertEqual(geofence.parse_icao("ABC123"), "ABC123")
        self.assertEqual(geofence.parse_icao("abc123"), "ABC123")

    def test_accepts_optional_tilde(self) -> None:
        self.assertEqual(geofence.parse_icao("~a1de8d"), "A1DE8D")

    def test_rejects_non_hex_and_wrong_length(self) -> None:
        self.assertIsNone(geofence.parse_icao(""))
        self.assertIsNone(geofence.parse_icao(None))
        self.assertIsNone(geofence.parse_icao("GHIJKL"))
        self.assertIsNone(geofence.parse_icao("ABC12"))
        self.assertIsNone(geofence.parse_icao("ABC1234"))
        self.assertIsNone(geofence.parse_icao("../etc"))
        self.assertIsNone(geofence.parse_icao("ABC123;rm"))
        self.assertIsNone(geofence.parse_icao("N12345"))


class ParseAltitudeTests(unittest.TestCase):
    def test_blank_altitude_is_unknown_not_zero(self) -> None:
        self.assertIsNone(geofence.parse_altitude_ft(""))
        self.assertIsNone(geofence.parse_altitude_ft("   "))
        self.assertIsNone(geofence.parse_altitude_ft(None))
        self.assertNotEqual(geofence.parse_altitude_ft(""), 0)

    def test_explicit_zero_is_zero(self) -> None:
        self.assertEqual(geofence.parse_altitude_ft("0"), 0)

    def test_numeric_altitude(self) -> None:
        self.assertEqual(geofence.parse_altitude_ft("7500"), 7500)

    def test_non_numeric_altitude_is_unknown(self) -> None:
        self.assertIsNone(geofence.parse_altitude_ft("not-a-number"))
        self.assertIsNone(geofence.parse_altitude_ft("12ft"))


class ParseMsg3Tests(unittest.TestCase):
    def test_valid_position(self) -> None:
        msg = geofence.parse_msg3_line(msg3())
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertEqual(msg.icao, "ABC123")
        self.assertEqual(msg.altitude_ft, 1000)
        self.assertAlmostEqual(msg.lat, 42.52862)
        self.assertAlmostEqual(msg.lon, -71.34803)

    def test_blank_alt_parses_with_unknown_altitude(self) -> None:
        msg = geofence.parse_msg3_line(msg3(alt=""))
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIsNone(msg.altitude_ft)

    def test_non_numeric_alt_does_not_raise(self) -> None:
        msg = geofence.parse_msg3_line(msg3(alt="nope"))
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIsNone(msg.altitude_ft)

    def test_invalid_icao_is_dropped(self) -> None:
        self.assertIsNone(geofence.parse_msg3_line(msg3(icao="../etc")))
        self.assertIsNone(geofence.parse_msg3_line(msg3(icao="nothex")))

    def test_junk_and_non_msg3_are_dropped(self) -> None:
        self.assertIsNone(geofence.parse_msg3_line(""))
        self.assertIsNone(geofence.parse_msg3_line("hello"))
        self.assertIsNone(geofence.parse_msg3_line("MSG,1,,,ABC123,,,,,,,,,,,"))
        self.assertIsNone(geofence.parse_msg3_line(msg3(lat="", lon="")))

    def test_nonfinite_lat_lon_are_dropped(self) -> None:
        self.assertIsNone(geofence.parse_msg3_line(msg3(lat="inf")))
        self.assertIsNone(geofence.parse_msg3_line(msg3(lon="-inf")))
        self.assertIsNone(geofence.parse_msg3_line(msg3(lat="nan")))
        msg, fire = geofence.process_sbs_line(msg3(lat="inf"), geofence.VolumeDwell())
        self.assertIsNone(msg)
        self.assertFalse(fire)


class InVolumeTests(unittest.TestCase):
    def test_center_low_is_in_volume(self) -> None:
        self.assertTrue(
            geofence.is_in_volume(geofence.FENCE_CENTER_LAT, geofence.FENCE_CENTER_LON, 1000)
        )

    def test_blank_altitude_is_not_in_volume(self) -> None:
        self.assertFalse(
            geofence.is_in_volume(geofence.FENCE_CENTER_LAT, geofence.FENCE_CENTER_LON, None)
        )

    def test_high_altitude_is_not_in_volume(self) -> None:
        self.assertFalse(
            geofence.is_in_volume(geofence.FENCE_CENTER_LAT, geofence.FENCE_CENTER_LON, 8000)
        )

    def test_far_point_is_not_in_volume(self) -> None:
        self.assertFalse(geofence.is_in_volume(0.0, 0.0, 1000))

    def test_haversine_rejects_nonfinite(self) -> None:
        with self.assertRaises(ValueError):
            geofence.haversine_distance(float("inf"), 0.0, 0.0, 0.0)


class DwellTests(unittest.TestCase):
    def test_requires_three_in_volume_updates(self) -> None:
        dwell = geofence.VolumeDwell(required=3)
        icao = "ABC123"
        self.assertFalse(dwell.note(icao, True))
        self.assertFalse(dwell.note(icao, True))
        self.assertTrue(dwell.note(icao, True))

    def test_does_not_fire_again_until_leave_and_reenter(self) -> None:
        dwell = geofence.VolumeDwell(required=3)
        icao = "ABC123"
        dwell.note(icao, True)
        dwell.note(icao, True)
        self.assertTrue(dwell.note(icao, True))
        self.assertFalse(dwell.note(icao, True))
        dwell.note(icao, False)
        self.assertFalse(dwell.note(icao, True))
        self.assertFalse(dwell.note(icao, True))
        self.assertTrue(dwell.note(icao, True))

    def test_unknown_altitude_does_not_count_as_dwell(self) -> None:
        dwell = geofence.VolumeDwell(required=3)
        line_ok = msg3(alt="1000")
        line_blank = msg3(alt="")
        fired = []
        for line in (line_ok, line_ok, line_blank, line_ok):
            msg, should_fire = geofence.process_sbs_line(line, dwell)
            self.assertIsNotNone(msg)
            fired.append(should_fire)
        self.assertEqual(fired, [False, False, False, False])

    def test_third_in_volume_position_fires(self) -> None:
        dwell = geofence.VolumeDwell(required=3)
        for i in range(2):
            msg, should_fire = geofence.process_sbs_line(msg3(), dwell)
            self.assertIsNotNone(msg)
            self.assertFalse(should_fire)
        msg, should_fire = geofence.process_sbs_line(msg3(), dwell)
        self.assertIsNotNone(msg)
        self.assertTrue(should_fire)

    def test_invalid_icao_never_fires(self) -> None:
        dwell = geofence.VolumeDwell(required=3)
        for _ in range(5):
            msg, should_fire = geofence.process_sbs_line(msg3(icao="nothex"), dwell)
            self.assertIsNone(msg)
            self.assertFalse(should_fire)


class BufferTests(unittest.TestCase):
    def test_extracts_complete_lines_and_keeps_remainder(self) -> None:
        buf, lines, overflow = geofence.feed_sbs_buffer("", "a\nb\npartial")
        self.assertEqual(lines, ["a", "b"])
        self.assertEqual(buf, "partial")
        self.assertFalse(overflow)

    def test_incomplete_buffer_over_cap_resets(self) -> None:
        buf, lines, overflow = geofence.feed_sbs_buffer(
            "", "x" * (geofence.SBS_BUFFER_MAX + 1), max_size=geofence.SBS_BUFFER_MAX
        )
        self.assertTrue(overflow)
        self.assertEqual(buf, "")
        self.assertEqual(lines, [])

    def test_complete_lines_are_kept_when_remainder_overflows(self) -> None:
        payload = "hello\n" + ("x" * (geofence.SBS_BUFFER_MAX + 1))
        buf, lines, overflow = geofence.feed_sbs_buffer(
            "", payload, max_size=geofence.SBS_BUFFER_MAX
        )
        self.assertEqual(lines, ["hello"])
        self.assertTrue(overflow)
        self.assertEqual(buf, "")

    def test_buffer_at_cap_without_newline_is_allowed(self) -> None:
        buf, lines, overflow = geofence.feed_sbs_buffer(
            "", "x" * geofence.SBS_BUFFER_MAX, max_size=geofence.SBS_BUFFER_MAX
        )
        self.assertFalse(overflow)
        self.assertEqual(len(buf), geofence.SBS_BUFFER_MAX)
        self.assertEqual(lines, [])


class RecordingGateTests(unittest.TestCase):
    def test_second_acquire_fails_until_release(self) -> None:
        gate = geofence.RecordingGate()
        self.assertTrue(gate.try_acquire())
        self.assertFalse(gate.try_acquire())
        gate.release()
        self.assertTrue(gate.try_acquire())

    def test_trigger_drops_when_recording(self) -> None:
        started: list[str] = []
        gate = geofence.RecordingGate()
        self.assertTrue(gate.try_acquire())

        def start(icao: str) -> None:
            started.append(icao)

        dropped = geofence.trigger_action(
            "ABC123",
            "TEST",
            geofence.FENCE_CENTER_LAT,
            geofence.FENCE_CENTER_LON,
            1000,
            record_audio=True,
            gate=gate,
            start_recording=start,
        )
        self.assertIsNone(dropped)
        self.assertEqual(started, [])

    def test_drop_does_not_start_a_thread(self) -> None:
        gate = geofence.RecordingGate()
        gate.try_acquire()
        before = threading.active_count()
        geofence.trigger_action(
            "ABC123",
            "TEST",
            geofence.FENCE_CENTER_LAT,
            geofence.FENCE_CENTER_LON,
            1000,
            record_audio=True,
            gate=gate,
            start_recording=lambda icao: None,
        )
        self.assertEqual(threading.active_count(), before)

    def test_trigger_starts_once_and_releases(self) -> None:
        started: list[str] = []
        gate = geofence.RecordingGate()
        release = threading.Event()

        def start(icao: str) -> None:
            started.append(icao)
            release.wait(timeout=2)

        thread = geofence.trigger_action(
            "ABC123",
            "TEST",
            geofence.FENCE_CENTER_LAT,
            geofence.FENCE_CENTER_LON,
            1000,
            record_audio=True,
            gate=gate,
            start_recording=start,
        )
        self.assertIsNotNone(thread)
        self.assertTrue(gate.in_progress())
        release.set()
        assert thread is not None
        thread.join(timeout=2)
        self.assertFalse(gate.in_progress())
        self.assertEqual(started, ["ABC123"])

    def test_dropped_icao_retries_after_gate_releases(self) -> None:
        started: list[str] = []
        dwell = geofence.VolumeDwell(required=3)
        gate = geofence.RecordingGate()
        self.assertTrue(gate.try_acquire())

        def start(icao: str) -> None:
            started.append(icao)

        for _ in range(3):
            msg, fire = geofence.process_sbs_line(msg3(icao="BBB222"), dwell)
            self.assertIsNotNone(msg)
            assert msg is not None
            geofence._handle_msg(msg, fire, True, gate, start, dwell)
        self.assertEqual(started, [])
        gate.release()
        msg, fire = geofence.process_sbs_line(msg3(icao="BBB222"), dwell)
        self.assertIsNotNone(msg)
        assert msg is not None
        geofence._handle_msg(msg, fire, True, gate, start, dwell)
        deadline = time.time() + 2
        while not started and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(started, ["BBB222"])


class FakeSocket:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.closed = False

    def recv(self, _n: int) -> bytes:
        if not self.chunks:
            return b""
        return self.chunks.pop(0)

    def close(self) -> None:
        self.closed = True


class MonitorNetworkTests(unittest.TestCase):
    def test_initial_connect_failure_exits_nonzero(self) -> None:
        def boom(_host: str, _port: int) -> object:
            raise ConnectionRefusedError("Connection refused")

        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            rc = geofence.monitor_network(
                host="127.0.0.1",
                port=30003,
                connect_fn=boom,
                sleep_fn=lambda _s: None,
                record_audio=False,
            )
        self.assertEqual(rc, 1)
        self.assertIn("127.0.0.1:30003", stderr.getvalue())

    def test_reconnects_after_peer_closes(self) -> None:
        connects = {"n": 0}

        def connect(_host: str, _port: int) -> FakeSocket:
            connects["n"] += 1
            return FakeSocket([b""])

        def sleep(_s: float) -> None:
            if connects["n"] >= 2:
                raise KeyboardInterrupt

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=connect,
            sleep_fn=sleep,
            record_audio=False,
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(connects["n"], 2)

    def test_overflow_closes_and_reconnects(self) -> None:
        connects = {"n": 0}

        def connect(_host: str, _port: int) -> FakeSocket:
            connects["n"] += 1
            if connects["n"] == 1:
                return FakeSocket([b"x" * (geofence.SBS_BUFFER_MAX + 1)])
            return FakeSocket([b""])

        def sleep(_s: float) -> None:
            if connects["n"] >= 2:
                raise KeyboardInterrupt

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=connect,
            sleep_fn=sleep,
            record_audio=False,
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(connects["n"], 2)

    def test_three_in_volume_positions_start_recording_once(self) -> None:
        started: list[str] = []
        line = (msg3() + "\n").encode("utf-8")
        sock = FakeSocket([line, line, line, line])
        gate = geofence.RecordingGate()

        def connect(_host: str, _port: int) -> FakeSocket:
            return sock

        def sleep(_s: float) -> None:
            raise KeyboardInterrupt

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=connect,
            sleep_fn=sleep,
            record_audio=True,
            start_recording=lambda icao: started.append(icao),
            gate=gate,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(started, ["ABC123"])

    def test_nonfinite_lat_does_not_kill_monitor(self) -> None:
        started: list[str] = []
        bad = (msg3(lat="inf") + "\n").encode("utf-8")
        sock = FakeSocket([bad, b""])
        gate = geofence.RecordingGate()

        def connect(_host: str, _port: int) -> FakeSocket:
            return sock

        def sleep(_s: float) -> None:
            raise KeyboardInterrupt

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=connect,
            sleep_fn=sleep,
            record_audio=True,
            start_recording=lambda icao: started.append(icao),
            gate=gate,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(started, [])

    def test_run_audiorecord_argv_is_duration_90_and_hex_icao(self) -> None:
        with patch("geofence.subprocess.run") as run:
            run.return_value = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            geofence._run_audiorecord("abc123")
        argv = run.call_args[0][0]
        self.assertEqual(argv[1], geofence.AUDIORECORD_CMD)
        self.assertEqual(argv[2:6], ["--duration", "90", "--icao", "ABC123"])

    def test_geofence_duration_constant_is_ninety(self) -> None:
        self.assertEqual(geofence.WAV_RECORDING_SECONDS, 90)
        self.assertGreaterEqual(90, geofence.DURATION_MIN)
        self.assertLessEqual(90, geofence.DURATION_MAX)

    def test_run_audiorecord_refuses_non_hex_icao(self) -> None:
        with patch("geofence.subprocess.run") as run:
            geofence._run_audiorecord("../etc")
        run.assert_not_called()

    def test_run_audiorecord_prints_child_streams(self) -> None:
        with patch("geofence.subprocess.run") as run:
            run.return_value = type("R", (), {"returncode": 0, "stdout": "out", "stderr": "err"})()
            geofence._run_audiorecord("ABC123")
        run.assert_called_once()

    def test_reconnects_after_oserror_on_open_socket(self) -> None:
        connects = {"n": 0}

        class ResetSocket:
            def recv(self, _n: int) -> bytes:
                raise OSError("connection reset")

            def close(self) -> None:
                raise OSError("already closed")

        def connect(_host: str, _port: int) -> object:
            connects["n"] += 1
            if connects["n"] == 1:
                return ResetSocket()
            return FakeSocket([b""])

        def sleep(_s: float) -> None:
            if connects["n"] >= 2:
                raise KeyboardInterrupt

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=connect,
            sleep_fn=sleep,
            record_audio=False,
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(connects["n"], 2)

    def test_keyboard_interrupt_during_recv_exits_zero(self) -> None:
        class InterruptSocket:
            def recv(self, _n: int) -> bytes:
                raise KeyboardInterrupt

            def close(self) -> None:
                return None

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=lambda _h, _p: InterruptSocket(),
            sleep_fn=lambda _s: None,
            record_audio=False,
        )
        self.assertEqual(rc, 0)

    def test_per_line_exception_does_not_kill_monitor(self) -> None:
        class BoomDwell(geofence.VolumeDwell):
            def note(self, icao: str, in_volume: bool) -> bool:
                raise RuntimeError("dwell boom")

        sock = FakeSocket([(msg3() + "\n").encode("utf-8"), b""])

        def sleep(_s: float) -> None:
            raise KeyboardInterrupt

        rc = geofence.monitor_network(
            host="127.0.0.1",
            port=30003,
            connect_fn=lambda _h, _p: sock,
            sleep_fn=sleep,
            record_audio=False,
            dwell=BoomDwell(),
        )
        self.assertEqual(rc, 0)


class TriggerActionTests(unittest.TestCase):
    def test_skips_audio_when_record_flag_off(self) -> None:
        started: list[str] = []
        thread = geofence.trigger_action(
            "ABC123",
            "TEST",
            geofence.FENCE_CENTER_LAT,
            geofence.FENCE_CENTER_LON,
            None,
            record_audio=False,
            gate=geofence.RecordingGate(),
            start_recording=lambda icao: started.append(icao),
        )
        self.assertIsNone(thread)
        self.assertEqual(started, [])

    def _assert_gate_released_after(self, start) -> None:
        gate = geofence.RecordingGate()
        thread = geofence.trigger_action(
            "ABC123",
            "TEST",
            geofence.FENCE_CENTER_LAT,
            geofence.FENCE_CENTER_LON,
            1000,
            record_audio=True,
            gate=gate,
            start_recording=start,
        )
        self.assertIsNotNone(thread)
        assert thread is not None
        thread.join(timeout=2)
        self.assertFalse(gate.in_progress())

    def test_timeout_releases_gate(self) -> None:
        def start(_icao: str) -> None:
            raise subprocess.TimeoutExpired(cmd="audiorecord", timeout=1)

        self._assert_gate_released_after(start)

    def test_called_process_error_releases_gate(self) -> None:
        def start(_icao: str) -> None:
            raise subprocess.CalledProcessError(1, "audiorecord", output="out", stderr="err")

        self._assert_gate_released_after(start)

    def test_missing_recorder_releases_gate(self) -> None:
        def start(_icao: str) -> None:
            raise FileNotFoundError("audiorecord_cmd.py")

        self._assert_gate_released_after(start)

    def test_unexpected_error_releases_gate(self) -> None:
        def start(_icao: str) -> None:
            raise RuntimeError("boom")

        self._assert_gate_released_after(start)


class ConfigHelperTests(unittest.TestCase):
    def test_default_host_is_sdrpi_on_darwin(self) -> None:
        with patch.object(geofence.sys, "platform", "darwin"):
            self.assertEqual(geofence._default_dump1090_host(), "sdrpi")
        with patch.object(geofence.sys, "platform", "linux"):
            self.assertEqual(geofence._default_dump1090_host(), "localhost")

    def test_env_flag_reads_truthy_and_falsey(self) -> None:
        self.assertTrue(geofence._env_flag("MOTORID_MISSING_FLAG_XYZ", True))
        with patch.dict(os.environ, {"MOTORID_TEST_FLAG": "yes"}):
            self.assertTrue(geofence._env_flag("MOTORID_TEST_FLAG", False))
        with patch.dict(os.environ, {"MOTORID_TEST_FLAG": "no"}):
            self.assertFalse(geofence._env_flag("MOTORID_TEST_FLAG", True))


if __name__ == "__main__":
    unittest.main()
