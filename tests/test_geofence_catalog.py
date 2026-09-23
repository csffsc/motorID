import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from io import StringIO
from unittest.mock import patch

import geofence
from catalog import Catalog
from sbs import SbsRing

from tests.sbs_lines import (
    EDGE_LAT,
    EDGE_LON,
    FAR_LAT,
    FAR_LON,
    INSIDE_ALT,
    INSIDE_LAT,
    INSIDE_LON,
    msg1,
    msg3,
    msg4,
    msg_unknown,
)

TYPE_TABLE = {
    "B738": {"manufacturer": "BOEING", "model": "737-800", "submodel": "737-800"},
}


class SessionCase(unittest.TestCase):
    def setUp(self):
        geofence.audio_in_progress = False
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))
        self.aircraft_path = None

    def tearDown(self):
        geofence.audio_in_progress = False
        self.catalog.close()
        self._dir.cleanup()

    def session(
        self,
        record_audio=False,
        ring=None,
        recording_seconds=10**6,
        on_take_closed=None,
    ):
        return geofence.CaptureSession(
            self.catalog,
            ring=ring,
            aircraft_path=self.aircraft_path,
            type_table=TYPE_TABLE,
            record_audio=record_audio,
            fence_radius_km=4.0,
            altitude_breach_ft=10000,
            recording_seconds=recording_seconds,
            on_take_closed=on_take_closed,
        )

    def written(self, path, payload):
        self.aircraft_path = path
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)


class GateTests(SessionCase):
    def test_module_fence_is_4km_and_10000ft(self):
        self.assertEqual(geofence.FENCE_RADIUS_KM, 4.0)
        self.assertEqual(geofence.ALTITUDE_BREACH_FT, 10000)

    def test_ac90a8_inside_opens_take_edge_and_far_do_not(self):
        session = self.session()
        with patch("sys.stdout", StringIO()):
            inside = session.ingest(msg3(alt=9600, lat=INSIDE_LAT, lon=INSIDE_LON))
            edge = session.ingest(msg3(icao="A12F75", alt=10000, lat=EDGE_LAT, lon=EDGE_LON))
            far = session.ingest(msg3(icao="A12AE4", alt=7500, lat=FAR_LAT, lon=FAR_LON))
        self.assertIsNotNone(inside)
        self.assertIsNone(edge)
        self.assertIsNone(far)
        self.assertEqual(self.catalog.take_count(), 1)
        take = self.catalog.take(inside)
        self.assertEqual(take["icao24"], "ac90a8")
        self.assertEqual(take["fence_radius_km"], 4.0)
        self.assertEqual(take["altitude_breach_ft"], 10000)
        distance_inside = geofence.haversine_distance(
            INSIDE_LAT, INSIDE_LON, geofence.FENCE_CENTER_LAT, geofence.FENCE_CENTER_LON
        )
        distance_edge = geofence.haversine_distance(
            EDGE_LAT, EDGE_LON, geofence.FENCE_CENTER_LAT, geofence.FENCE_CENTER_LON
        )
        distance_far = geofence.haversine_distance(
            FAR_LAT, FAR_LON, geofence.FENCE_CENTER_LAT, geofence.FENCE_CENTER_LON
        )
        self.assertLess(distance_inside, 4.0)
        self.assertGreater(distance_edge, 4.0)
        self.assertGreater(distance_far, 4.0)
        self.assertLess(distance_far, 6.0)

    def test_reentry_opens_a_second_take_and_lines_do_not_mix(self):
        session = self.session()
        with patch("sys.stdout", StringIO()):
            first = session.ingest(msg3(alt=INSIDE_ALT))
            session.ingest(msg3(alt=12000, lat=INSIDE_LAT, lon=INSIDE_LON))
            second = session.ingest(msg3(alt=9000))
        self.assertNotEqual(first, second)
        first_raws = [row["raw"] for row in self.catalog.sbs_lines(first)]
        second_raws = [row["raw"] for row in self.catalog.sbs_lines(second)]
        self.assertIn(msg3(alt=INSIDE_ALT), first_raws)
        self.assertIn(msg3(alt=12000, lat=INSIDE_LAT, lon=INSIDE_LON), first_raws)
        self.assertNotIn(msg3(alt=9000), first_raws)
        self.assertEqual(second_raws, [msg3(alt=9000)])
        self.assertNotIn(msg3(alt=INSIDE_ALT), second_raws)

    def test_stale_close_does_not_drop_the_reentry_take(self):
        session = self.session()
        with patch("sys.stdout", StringIO()):
            first = session.ingest(msg3(alt=INSIDE_ALT))
            session.ingest(msg3(alt=12000, lat=INSIDE_LAT, lon=INSIDE_LON))
            second = session.ingest(msg3(alt=9000))
            session.close_take("ac90a8", first)
            session.ingest(msg1(callsign="STILL"))
        self.assertEqual(session.open_takes["ac90a8"], second)
        raws = [row["raw"] for row in self.catalog.sbs_lines(second)]
        self.assertIn(msg1(callsign="STILL"), raws)
        self.assertNotIn(msg1(callsign="STILL"), [row["raw"] for row in self.catalog.sbs_lines(first)])


class ArchiveTests(SessionCase):
    def test_preroll_msg1_msg4_and_unknown_land_on_the_take(self):
        session = self.session()
        other = msg1(icao="A12AE4", callsign="OTHER")
        short = "MSG,3,,,AC90A8"
        blank = msg3(alt="", lat=FAR_LAT, lon=FAR_LON)
        with patch("sys.stdout", StringIO()):
            session.ingest(msg1())
            session.ingest(msg4())
            session.ingest(msg_unknown())
            session.ingest(other)
            session.ingest(short)
            session.ingest(blank)
            session.ingest("this is not sbs")
            take_id = session.ingest(msg3())
        raws = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.assertEqual(raws[0], msg1())
        self.assertIn(msg4(), raws)
        self.assertIn(msg_unknown(), raws)
        self.assertIn(short, raws)
        self.assertIn(blank, raws)
        self.assertIn(msg3(), raws)
        self.assertNotIn(other, raws)
        self.assertNotIn("this is not sbs", raws)
        by_raw = {row["raw"]: row for row in self.catalog.sbs_lines(take_id)}
        self.assertEqual(by_raw[msg_unknown()]["msg_type"], "9")
        self.assertIsNotNone(by_raw[msg_unknown()]["parsed"])
        self.assertIsNone(by_raw[short]["parsed"])
        self.assertIsNone(by_raw[short]["msg_type"])
        self.assertEqual(by_raw[short]["raw"], short)
        self.assertIsNone(by_raw[blank]["parsed"]["altitude"])
        self.assertNotEqual(by_raw[blank]["parsed"]["altitude"], 0)

    def test_lines_after_leave_still_insert_until_close(self):
        session = self.session()
        outside = msg3(alt=12000, lat=FAR_LAT, lon=FAR_LON)
        later = msg4()
        with patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3())
            session.ingest(outside)
            session.ingest(later)
            raws_open = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
            session.close_take("ac90a8")
            session.ingest(msg1(callsign="AFTER"))
        raws_closed = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.assertIn(outside, raws_open)
        self.assertIn(later, raws_open)
        self.assertEqual(raws_closed, raws_open)
        self.assertNotIn(msg1(callsign="AFTER"), raws_closed)

    def test_ring_bound_drops_oldest_before_breach(self):
        ring = SbsRing(maxlen=2)
        session = self.session(ring=ring)
        first = "MSG,1,,,AC90A8,,,,,,ONE"
        second = "MSG,4,,,AC90A8,,,,,,TWO"
        third = "MSG,9,,,AC90A8,,,,,,THREE"
        with patch("sys.stdout", StringIO()):
            session.ingest(first)
            session.ingest(second)
            session.ingest(third)
            take_id = session.ingest(msg3())
        raws = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.assertNotIn(first, raws)
        self.assertNotIn(second, raws)
        self.assertEqual(raws, [third, msg3()])


class CloseCallbackTests(SessionCase):
    def test_close_notifies_once_after_session_lock_is_released(self):
        closed = []
        session = None

        def on_take_closed(take_id):
            self.assertFalse(session._lock.locked())
            closed.append(take_id)

        session = self.session(on_take_closed=on_take_closed)
        with patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3())
        session.close_take("ac90a8", take_id)

        self.assertEqual(closed, [take_id])

    def test_stale_take_id_does_not_notify_or_close_current_take(self):
        closed = []
        session = self.session(on_take_closed=closed.append)
        with patch("sys.stdout", StringIO()):
            first = session.ingest(msg3())
            session.ingest(msg3(alt=12000, lat=INSIDE_LAT, lon=INSIDE_LON))
            second = session.ingest(msg3(alt=9000))
        self.assertEqual(closed, [first])

        closed.clear()
        session.close_take("ac90a8", first)

        self.assertEqual(closed, [])
        self.assertEqual(session.open_takes["ac90a8"], second)

    def test_repeated_close_notifies_only_once(self):
        closed = []
        session = self.session(on_take_closed=closed.append)
        with patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3())

        session.close_take("ac90a8", take_id)
        session.close_take("ac90a8", take_id)

        self.assertEqual(closed, [take_id])

    def test_recorder_completion_notifies_after_audio_metadata_is_patched(self):
        closed = []
        session = None
        stdout = (
            "Using input device 1 (USB PnP Audio Device) at 32000 Hz\n"
            "Recording stopped and saved to recording_ac90a8_mean_0.010_range_0.500.wav\n"
        )

        def on_take_closed(take_id):
            self.assertFalse(session._lock.locked())
            closed.append((take_id, self.catalog.take(take_id)["wav_path"]))

        session = self.session(
            record_audio=True,
            recording_seconds=90,
            on_take_closed=on_take_closed,
        )
        completed = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        with patch.object(geofence, "RECORD_AUDIO", True), patch.object(
            geofence.subprocess, "run", return_value=completed
        ), patch.object(geofence.threading, "Thread", ImmediateThread), patch(
            "sys.stdout", StringIO()
        ):
            take_id = session.ingest(msg3())

        self.assertEqual(
            closed,
            [(take_id, "recording_ac90a8_mean_0.010_range_0.500.wav")],
        )

    def test_reentry_notifies_for_replaced_open_take_outside_lock(self):
        closed = []
        session = None

        def on_take_closed(take_id):
            self.assertFalse(session._lock.locked())
            closed.append(take_id)

        session = self.session(on_take_closed=on_take_closed)
        with patch("sys.stdout", StringIO()):
            first = session.ingest(msg3())
            session.ingest(msg3(alt=12000, lat=INSIDE_LAT, lon=INSIDE_LON))
            second = session.ingest(msg3(alt=9000))

        self.assertEqual(closed, [first])
        self.assertEqual(session.open_takes["ac90a8"], second)

    def test_busy_close_notification_does_not_abort_reentry_or_recorder(self):
        recorder_starts = []

        def locked_callback(_take_id):
            raise sqlite3.OperationalError("database is locked")

        session = self.session(
            record_audio=True,
            on_take_closed=locked_callback,
        )
        with self.assertLogs("geofence", level="ERROR"), patch.object(
            geofence,
            "trigger_action",
            side_effect=lambda *args, **kwargs: recorder_starts.append(args[0]),
        ), patch("sys.stdout", StringIO()):
            first = session.ingest(msg3())
            session.ingest(
                msg3(alt=12000, lat=INSIDE_LAT, lon=INSIDE_LON)
            )
            recorder_starts.clear()
            second = session.ingest(msg3(alt=9000))

        self.assertNotEqual(first, second)
        self.assertEqual(recorder_starts, ["ac90a8"])
        self.assertEqual(session.open_takes["ac90a8"], second)

    def test_unexpected_close_notification_error_does_not_escape(self):
        def broken_callback(_take_id):
            raise RuntimeError("notification failed")

        session = self.session(on_take_closed=broken_callback)
        with self.assertLogs("geofence", level="ERROR"), patch(
            "sys.stdout",
            StringIO(),
        ):
            take_id = session.ingest(msg3())
            session.close_take("ac90a8", take_id)

        self.assertNotIn("ac90a8", session.open_takes)


class AircraftAndDerivedTests(SessionCase):
    def test_snapshot_keeps_extra_keys_and_derives_b738(self):
        path = os.path.join(self._dir.name, "aircraft.json")
        self.written(path, {
            "aircraft": [{
                "hex": "ac90a8",
                "r": "N12345",
                "t": "B738",
                "category": "A3",
                "extra_note": "keep-me",
            }]
        })
        session = self.session()
        with patch("sys.stdout", StringIO()):
            session.ingest(msg1(callsign="UAL123"))
            take_id = session.ingest(msg3(callsign="NOT_THIS"))
        payload = self.catalog.snapshot(take_id)["payload"]
        self.assertEqual(payload["extra_note"], "keep-me")
        self.assertEqual(payload["t"], "B738")
        stored = self.catalog.derived(take_id)
        stored.pop("take_id")
        self.assertEqual(stored, self.catalog.recompute_derived(take_id, TYPE_TABLE))
        self.assertEqual(stored["callsign"], "UAL123")
        self.assertEqual(stored["reg"], "N12345")
        self.assertEqual(stored["manufacturer"], "BOEING")
        self.assertEqual(stored["model"], "737-800")
        self.assertEqual(stored["submodel"], "737-800")
        self.assertEqual(stored["lookup_hit"], 1)
        raws = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual([row["raw"] for row in self.catalog.sbs_lines(take_id)], raws)

    def test_missing_file_or_hex_still_archives_sbs(self):
        session = self.session()
        session.aircraft_path = os.path.join(self._dir.name, "missing.json")
        with patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3())
        self.assertIsNone(self.catalog.snapshot(take_id))
        self.assertGreaterEqual(len(self.catalog.sbs_lines(take_id)), 1)
        self.assertIsNone(self.catalog.derived(take_id)["manufacturer"])

        path = os.path.join(self._dir.name, "aircraft.json")
        self.written(path, {"aircraft": [{"hex": "bbbbbb", "t": "B738"}]})
        session.aircraft_path = path
        with patch("sys.stdout", StringIO()):
            session.close_take("ac90a8")
            session.ingest(msg3(alt=15000, lat=FAR_LAT, lon=FAR_LON))
            second = session.ingest(msg3(alt=8000))
        self.assertIsNone(self.catalog.snapshot(second))
        self.assertTrue(self.catalog.sbs_lines(second))

    def test_tilde_hex_is_flagged_and_recorder_icao_is_plain_hex(self):
        session = self.session(record_audio=True)
        stdout = (
            "Using input device 1 (USB PnP Audio Device) at 32000 Hz\n"
            "Recording stopped and saved to recording_ac90a8_mean_0.200_range_0.400.wav\n"
        )

        def fake_run(cmd, **kwargs):
            self.assertIn("--icao", cmd)
            icao = cmd[cmd.index("--icao") + 1]
            self.assertEqual(icao, "ac90a8")
            self.assertTrue(icao.isalnum())
            self.assertNotIn("~", icao)
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch.object(geofence, "RECORD_AUDIO", True), patch.object(
            geofence.subprocess, "run", fake_run
        ), patch.object(geofence.threading, "Thread", ImmediateThread), patch.dict(
            os.environ, {"MOTORID_AUDIO_DEVICE": "USB"}
        ), patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3(icao="~AC90A8"))
        row = self.catalog.derived(take_id)
        self.assertEqual(row["addr_non_icao"], 1)
        self.assertEqual(self.catalog.take(take_id)["icao24"], "ac90a8")


class RecordingTests(SessionCase):
    def test_record_off_writes_rows_without_calling_the_recorder(self):
        session = self.session(record_audio=False)
        called = []

        def fake_run(*args, **kwargs):
            called.append(args)
            raise AssertionError("recorder should not run")

        with patch.object(geofence.subprocess, "run", fake_run), patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3())
        self.assertEqual(called, [])
        take = self.catalog.take(take_id)
        self.assertIsNone(take["wav_path"])
        self.assertTrue(self.catalog.sbs_lines(take_id))

    def test_record_on_patches_wav_stats_and_passes_usb_device(self):
        session = self.session(record_audio=True, recording_seconds=90)
        stdout = (
            "Using input device 1 (USB PnP Audio Device) at 32000 Hz\n"
            "Recording stopped and saved to recording_ac90a8_mean_0.010_range_0.500.wav\n"
        )
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch.object(geofence, "RECORD_AUDIO", True), patch.object(
            geofence.subprocess, "run", fake_run
        ), patch.object(geofence.threading, "Thread", ImmediateThread), patch.dict(
            os.environ, {"MOTORID_AUDIO_DEVICE": "USB"}
        ), patch("sys.stdout", StringIO()):
            take_id = session.ingest(msg3())
        cmd = seen["cmd"]
        self.assertEqual(cmd[cmd.index("--device") + 1], "USB")
        self.assertEqual(cmd[cmd.index("--icao") + 1], "ac90a8")
        take = self.catalog.take(take_id)
        self.assertEqual(take["wav_path"], "recording_ac90a8_mean_0.010_range_0.500.wav")
        self.assertFalse(os.path.isabs(take["wav_path"]))
        self.assertEqual(take["audio_fs"], 32000)
        self.assertEqual(take["audio_device"], "USB")
        self.assertEqual(take["audio_duration_s"], 90)
        self.assertAlmostEqual(take["audio_mean"], 0.010)
        self.assertAlmostEqual(take["audio_range"], 0.500)
        self.assertNotIn("BLOB", " ".join(declared for _, declared in self.catalog.column_types("takes")).upper())

    def test_overlapping_breaches_wait_and_do_not_cross_takes(self):
        session = self.session(record_audio=True)
        hold = threading.Event()
        started = threading.Event()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if len(calls) == 1:
                started.set()
                self.assertTrue(hold.wait(5))
            icao = cmd[cmd.index("--icao") + 1]
            stdout = (
                "Using input device 1 (USB) at 32000 Hz\n"
                f"Recording stopped and saved to recording_{icao}_mean_0.100_range_0.200.wav\n"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        try:
            with patch.object(geofence, "RECORD_AUDIO", True), patch.object(
                geofence.subprocess, "run", fake_run
            ), patch.dict(os.environ, {"MOTORID_AUDIO_DEVICE": "USB"}), patch(
                "sys.stdout", StringIO()
            ):
                first = session.ingest(msg3(icao="AC90A8"))
                self.assertTrue(started.wait(2))
                second = session.ingest(msg3(icao="A12F75", alt=5000, lat=INSIDE_LAT, lon=INSIDE_LON))
                extra_a = msg4(icao="AC90A8")
                extra_b = msg4(icao="A12F75")
                session.ingest(extra_a)
                session.ingest(extra_b)
                hold.set()
                for thread in session.threads:
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
        finally:
            hold.set()
            geofence.audio_in_progress = False

        self.assertEqual(len(calls), 2)
        for cmd in calls:
            self.assertEqual(cmd[cmd.index("--device") + 1], "USB")
        raws_a = [row["raw"] for row in self.catalog.sbs_lines(first)]
        raws_b = [row["raw"] for row in self.catalog.sbs_lines(second)]
        self.assertIn(extra_a, raws_a)
        self.assertNotIn(extra_a, raws_b)
        self.assertIn(extra_b, raws_b)
        self.assertNotIn(extra_b, raws_a)
        self.assertNotIn("A12F75", " ".join(raws_a).upper())
        self.assertNotIn("AC90A8", " ".join(raws_b).upper())
        self.assertTrue(self.catalog.take(first)["wav_path"].endswith(".wav"))
        self.assertTrue(self.catalog.take(second)["wav_path"].endswith(".wav"))
        self.assertNotEqual(first, second)


class ImmediateThread:
    def __init__(self, target=None, **kwargs):
        self._target = target
        self.daemon = False

    def start(self):
        if self._target:
            self._target()


if __name__ == "__main__":
    unittest.main()
