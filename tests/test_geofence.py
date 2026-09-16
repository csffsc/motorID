from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config import GeofenceSettings, MotoridConfig, ReadsbConfig, RecordSettings
from geofence import FenceMonitor, in_capture_volume, parse_msg3


CENTER_LAT = 42.52862
CENTER_LON = -71.34803


def _msg3(
    icao: str,
    lat: float,
    lon: float,
    alt: str,
    callsign: str = "N123AB",
) -> str:
    # SBS-1 MSG,3 fields used: 4=icao, 10=callsign, 11=alt, 14=lat, 15=lon
    parts = [""] * 16
    parts[0] = "MSG"
    parts[1] = "3"
    parts[4] = icao
    parts[10] = callsign
    parts[11] = alt
    parts[14] = str(lat)
    parts[15] = str(lon)
    return ",".join(parts)


class FakeClock:
    def __init__(self) -> None:
        self.mono = 1000.0
        self.wall = datetime(2026, 9, 16, 12, 0, 0, tzinfo=timezone.utc)

    def monotonic(self) -> float:
        return self.mono

    def now(self) -> datetime:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += timedelta(seconds=seconds)


class FakeRecorder:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.stop_count = 0
        self.running = False

    def start(self, filename: str, sample_rate_hz: int) -> None:
        self.running = True
        self.started.append(filename)

    def stop(self) -> bool:
        self.running = False
        self.stop_count += 1
        return True


def _settings() -> GeofenceSettings:
    return GeofenceSettings(
        lat=CENTER_LAT,
        lon=CENTER_LON,
        radius_km=8.8,
        alt_baro_max_ft=7500,
    )


def _config(output_dir: str, enabled: bool = True, idle: int = 90) -> MotoridConfig:
    return MotoridConfig(
        readsb=ReadsbConfig(host="localhost", port=30003),
        geofence=_settings(),
        record=RecordSettings(
            enabled=enabled,
            idle_seconds=idle,
            output_dir=output_dir,
            sample_rate_hz=32000,
        ),
    )


class ParseMsg3Tests(unittest.TestCase):
    def test_blank_altitude_is_none(self) -> None:
        pos = parse_msg3(_msg3("ABC123", CENTER_LAT, CENTER_LON, ""))
        assert pos is not None
        self.assertEqual(pos.icao24, "ABC123")
        self.assertIsNone(pos.alt_baro_ft)

    def test_blank_altitude_is_not_in_capture_volume(self) -> None:
        pos = parse_msg3(_msg3("ABC123", CENTER_LAT, CENTER_LON, ""))
        assert pos is not None
        self.assertFalse(in_capture_volume(pos, _settings()))

    def test_inside_low_is_in_capture_volume(self) -> None:
        pos = parse_msg3(_msg3("ABC123", CENTER_LAT, CENTER_LON, "3000"))
        assert pos is not None
        self.assertTrue(in_capture_volume(pos, _settings()))


class FenceMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.clock = FakeClock()
        self.recorder = FakeRecorder()
        self.uuids = iter(["uuid-one", "uuid-two"])
        self.monitor = FenceMonitor(
            _config(self.tmpdir.name, idle=90),
            recorder=self.recorder,
            uuid_factory=lambda: next(self.uuids),
            monotonic=self.clock.monotonic,
            now=self.clock.now,
        )

    def _enter(
        self,
        icao: str,
        alt: str = "3000",
        lat: float = CENTER_LAT,
        lon: float = CENTER_LON,
    ) -> None:
        line = _msg3(icao, lat, lon, alt, callsign=f"CS{icao[-3:]}")
        self.monitor.handle_line(line)

    def _leave(self, icao: str) -> None:
        self.monitor.handle_line(_msg3(icao, 0.0, 0.0, "3000"))

    def _sidecar(self, uuid: str) -> dict[str, Any]:
        path = Path(self.tmpdir.name) / f"{uuid}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_first_plane_starts_uuid_session_and_records_first_packet(self) -> None:
        self._enter("AAA111")
        data = self._sidecar("uuid-one")
        self.assertEqual(data["uuid"], "uuid-one")
        self.assertEqual(data["idle_seconds"], 90)
        self.assertIsNone(data["ended_at"])
        self.assertEqual(len(data["flights"]), 1)
        self.assertEqual(data["flights"][0]["icao24"], "AAA111")
        self.assertEqual(
            data["flights"][0]["first_packet_at"],
            self.clock.wall.isoformat(),
        )
        self.assertEqual(
            self.recorder.started,
            [str(Path(self.tmpdir.name) / "uuid-one.wav")],
        )

    def test_second_plane_appends_flight_bumps_deadline_same_uuid(self) -> None:
        self._enter("AAA111")
        self.clock.advance(40)
        self._enter("BBB222")
        data = self._sidecar("uuid-one")
        self.assertEqual(data["uuid"], "uuid-one")
        self.assertEqual([f["icao24"] for f in data["flights"]], ["AAA111", "BBB222"])
        self.assertEqual(
            data["flights"][1]["first_packet_at"],
            self.clock.wall.isoformat(),
        )
        self.assertEqual(len(self.recorder.started), 1)
        self.clock.advance(89)
        self.monitor.tick()
        self.assertEqual(self.recorder.stop_count, 0)
        self.assertIsNone(self._sidecar("uuid-one")["ended_at"])
        self.clock.advance(2)
        self.monitor.tick()
        self.assertEqual(self.recorder.stop_count, 1)
        self.assertIsNotNone(self._sidecar("uuid-one")["ended_at"])

    def test_same_icao_while_latched_does_not_duplicate_or_bump(self) -> None:
        self._enter("AAA111")
        first_deadline = self.monitor.session.deadline_mono
        self.clock.advance(30)
        self._enter("AAA111")
        data = self._sidecar("uuid-one")
        self.assertEqual(len(data["flights"]), 1)
        self.assertEqual(self.monitor.session.deadline_mono, first_deadline)
        self.clock.advance(61)
        self.monitor.tick()
        self.assertEqual(self.recorder.stop_count, 1)

    def test_reenter_after_leave_appends_and_bumps(self) -> None:
        self._enter("AAA111")
        self._leave("AAA111")
        self.clock.advance(10)
        self._enter("AAA111")
        data = self._sidecar("uuid-one")
        self.assertEqual(len(data["flights"]), 2)
        self.assertEqual([f["icao24"] for f in data["flights"]], ["AAA111", "AAA111"])

    def test_blank_altitude_does_not_start_session(self) -> None:
        self._enter("AAA111", alt="")
        self.assertIsNone(self.monitor.session.uuid)
        self.assertEqual(self.recorder.started, [])
        self.assertEqual(list(Path(self.tmpdir.name).glob("*.json")), [])

    def test_blank_altitude_after_enter_does_not_unlatch_or_reenter(self) -> None:
        self._enter("AAA111")
        first_deadline = self.monitor.session.deadline_mono
        self.clock.advance(10)
        self._enter("AAA111", alt="")
        self.clock.advance(5)
        self._enter("AAA111", alt="3000")
        data = self._sidecar("uuid-one")
        self.assertEqual(len(data["flights"]), 1)
        self.assertEqual(self.monitor.session.deadline_mono, first_deadline)

    def test_record_off_still_writes_sidecar_without_wav(self) -> None:
        self.monitor = FenceMonitor(
            _config(self.tmpdir.name, enabled=False, idle=90),
            recorder=self.recorder,
            uuid_factory=lambda: next(self.uuids),
            monotonic=self.clock.monotonic,
            now=self.clock.now,
        )
        self._enter("AAA111")
        self.assertTrue((Path(self.tmpdir.name) / "uuid-one.json").is_file())
        self.assertEqual(self.recorder.started, [])


if __name__ == "__main__":
    unittest.main()
