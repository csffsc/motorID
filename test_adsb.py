#!/usr/bin/env python3
"""Unit tests for SBS fusion, capture gate, JSON enrich, and env aliases."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from adsb import (
    ALT_BARO_MAX_FT,
    FENCE_CENTER_LAT,
    FENCE_CENTER_LON,
    CaptureSession,
    Track,
    aircraft_json_candidates,
    default_recording_filename,
    format_log_ts,
    format_track_line,
    local_slug,
    resolve_display_tz,
    resolve_readsb_host,
    resolve_recorder_icao24,
    resolve_sbs_port,
    to_display,
    track_snapshot,
    update_sidecar_audio_stats,
    utc_slug,
)
from aircraft_json import AircraftJsonPoller, index_by_icao24
from sbs import normalize_icao24, parse_icao24_arg, parse_sbs_line

# Inside the 8.8 km cylinder (center 42.52862, -71.34803).
IN_LAT = 42.52862
IN_LON = -71.34803
# Well outside the cylinder.
OUT_LAT = 42.10
OUT_LON = -71.00


def _msg(
    tx: int,
    icao: str = "A1B2C3",
    callsign: str = "",
    alt: str = "",
    gs: str = "",
    track: str = "",
    lat: str = "",
    lon: str = "",
    vrate: str = "",
    squawk: str = "",
    alert: str = "",
    emergency: str = "",
    spi: str = "",
    on_ground: str = "",
    date: str = "2026/09/05",
    time: str = "04:00:00.000",
) -> str:
    return (
        f"MSG,{tx},1,1,{icao},1,{date},{time},{date},{time},"
        f"{callsign},{alt},{gs},{track},{lat},{lon},{vrate},{squawk},"
        f"{alert},{emergency},{spi},{on_ground}"
    )


class Icao24Tests(unittest.TestCase):
    def test_lowercase_hex(self) -> None:
        ident = normalize_icao24("A1B2C3")
        assert ident is not None
        self.assertEqual(ident.icao24, "a1b2c3")
        self.assertFalse(ident.addr_non_icao)

    def test_tilde_non_icao(self) -> None:
        ident = normalize_icao24("~ABC123")
        assert ident is not None
        self.assertEqual(ident.icao24, "abc123")
        self.assertTrue(ident.addr_non_icao)

    def test_rejects_callsign_and_short(self) -> None:
        self.assertIsNone(normalize_icao24("JBU123"))
        self.assertIsNone(normalize_icao24("ABC"))
        with self.assertRaises(ValueError):
            parse_icao24_arg("N123AB")


class SbsParseTests(unittest.TestCase):
    def test_msg3_empty_alt_is_none(self) -> None:
        msg = parse_sbs_line(_msg(3, lat=str(IN_LAT), lon=str(IN_LON)))
        assert msg is not None
        self.assertIsNone(msg.alt_baro_ft)
        self.assertEqual(msg.icao24, "a1b2c3")
        self.assertIsNotNone(msg.generated_at)

    def test_msg1_callsign(self) -> None:
        msg = parse_sbs_line(_msg(1, callsign="JBU123  "))
        assert msg is not None
        self.assertEqual(msg.callsign, "JBU123")

    def test_msg4_velocity(self) -> None:
        msg = parse_sbs_line(_msg(4, gs="288.6", track="103.2", vrate="-832"))
        assert msg is not None
        self.assertEqual(msg.gs_kt, 288.6)
        self.assertEqual(msg.track_deg, 103.2)
        self.assertEqual(msg.baro_rate_fpm, -832)

    def test_msg6_squawk_and_ground(self) -> None:
        msg = parse_sbs_line(_msg(6, alt="4000", squawk="1200", on_ground="1"))
        assert msg is not None
        self.assertEqual(msg.squawk, "1200")
        self.assertTrue(msg.on_ground)

    def test_ignores_sta(self) -> None:
        self.assertIsNone(
            parse_sbs_line("STA,,5,179,400AE7,10103,2008/11/28,14:58:51.153,2008/11/28,14:58:51.153,RM")
        )


class CaptureGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 9, 5, 4, 0, 0)
        self.session = CaptureSession()

    def test_empty_alt_does_not_enter(self) -> None:
        result = self.session.ingest_sbs_line(
            _msg(3, lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        assert result is not None
        self.assertFalse(result.in_capture_volume)
        self.assertFalse(result.should_start_capture)
        self.assertEqual(self.session.in_volume, set())

    def test_msg1_callsign_fuses_onto_later_msg3(self) -> None:
        self.session.ingest_sbs_line(_msg(1, callsign="JBU123"), now=self.now)
        result = self.session.ingest_sbs_line(
            _msg(3, alt="3000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now + timedelta(seconds=1),
        )
        assert result is not None
        self.assertEqual(result.track.callsign, "JBU123")
        self.assertTrue(result.should_start_capture)

    def test_on_ground_does_not_enter(self) -> None:
        result = self.session.ingest_sbs_line(
            _msg(3, alt="0", lat=str(IN_LAT), lon=str(IN_LON), on_ground="1"),
            now=self.now,
        )
        assert result is not None
        self.assertFalse(result.in_capture_volume)

    def test_outside_or_high_does_not_enter(self) -> None:
        high = self.session.ingest_sbs_line(
            _msg(3, alt="9000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        assert high is not None
        self.assertFalse(high.in_capture_volume)
        far = self.session.ingest_sbs_line(
            _msg(3, icao="BEEF01", alt="2000", lat=str(OUT_LAT), lon=str(OUT_LON)),
            now=self.now,
        )
        assert far is not None
        self.assertFalse(far.in_capture_volume)

    def test_latch_second_packet_does_not_recapture(self) -> None:
        first = self.session.ingest_sbs_line(
            _msg(3, alt="2000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        assert first is not None
        self.assertTrue(first.should_start_capture)
        self.assertIn("a1b2c3", self.session.in_volume)
        self.assertIn("a1b2c3", self.session.capture_latched)
        second = self.session.ingest_sbs_line(
            _msg(3, alt="2100", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now + timedelta(seconds=2),
        )
        assert second is not None
        self.assertTrue(second.in_capture_volume)
        self.assertFalse(second.should_start_capture)

    def test_leave_or_climb_clears_latch(self) -> None:
        self.session.ingest_sbs_line(
            _msg(3, alt="2000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        climb = self.session.ingest_sbs_line(
            _msg(3, alt=str(ALT_BARO_MAX_FT + 1), lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now + timedelta(seconds=2),
        )
        assert climb is not None
        self.assertTrue(climb.just_exited)
        self.assertNotIn("a1b2c3", self.session.in_volume)
        self.assertNotIn("a1b2c3", self.session.capture_latched)
        again = self.session.ingest_sbs_line(
            _msg(3, alt="2000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now + timedelta(seconds=4),
        )
        assert again is not None
        self.assertTrue(again.should_start_capture)

    def test_stale_position_leaves_volume(self) -> None:
        self.session.ingest_sbs_line(
            _msg(3, alt="2000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        stale = self.session.sweep_stale(now=self.now + timedelta(seconds=20))
        self.assertTrue(any(item.just_exited for item in stale))
        self.assertNotIn("a1b2c3", self.session.in_volume)

    def test_json_alt_geom_does_not_gate(self) -> None:
        result = self.session.ingest_sbs_line(
            _msg(3, lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        assert result is not None
        self.session.ingest_aircraft_json(
            {
                "aircraft": [
                    {"hex": "a1b2c3", "alt_geom": 1200, "seen_pos": 0.2},
                ]
            },
            now=self.now,
        )
        track = self.session.tracks["a1b2c3"]
        self.assertEqual(track.alt_geom_ft, 1200)
        self.assertIsNone(track.alt_baro_ft)
        self.assertNotIn("a1b2c3", self.session.in_volume)

    def test_velocity_fuses_from_msg4(self) -> None:
        self.session.ingest_sbs_line(
            _msg(3, alt="2000", lat=str(IN_LAT), lon=str(IN_LON)),
            now=self.now,
        )
        result = self.session.ingest_sbs_line(
            _msg(4, gs="180.5", track="90.0", vrate="-256"),
            now=self.now + timedelta(seconds=1),
        )
        assert result is not None
        self.assertEqual(result.track.gs_kt, 180.5)
        self.assertEqual(result.track.track_deg, 90.0)
        self.assertEqual(result.track.baro_rate_fpm, -256)


class JsonEnrichTests(unittest.TestCase):
    def test_flight_maps_to_callsign_and_overlay(self) -> None:
        session = CaptureSession()
        now = datetime(2026, 9, 5, 4, 1, 0)
        session.ingest_sbs_line(
            _msg(3, alt="2500", lat=str(IN_LAT), lon=str(IN_LON)),
            now=now,
        )
        payload = {
            "aircraft": [
                {
                    "hex": "A1B2C3",
                    "flight": "JBU123  ",
                    "category": "A3",
                    "r": "N123JB",
                    "t": "A320",
                    "rssi": -18.6,
                    "alt_geom": 2600,
                    "type": "adsb_icao",
                    "seen_pos": 0.4,
                    "emergency": "none",
                    "mag_heading": 88.0,
                }
            ]
        }
        results = session.ingest_aircraft_json(payload, now=now)
        self.assertEqual(len(results), 1)
        track = results[0].track
        self.assertEqual(track.callsign, "JBU123")
        self.assertEqual(track.category, "A3")
        self.assertEqual(track.reg, "N123JB")
        self.assertEqual(track.icao_type, "A320")
        self.assertEqual(track.rssi_dbfs, -18.6)
        self.assertEqual(track.alt_geom_ft, 2600)
        self.assertEqual(track.src, "adsb_icao")
        self.assertEqual(track.seen_pos_s, 0.4)
        indexed = index_by_icao24(payload)
        self.assertIn("a1b2c3", indexed)

    def test_missing_json_does_not_break_sbs(self) -> None:
        session = CaptureSession()
        now = datetime(2026, 9, 5, 4, 1, 0)
        result = session.ingest_sbs_line(
            _msg(3, alt="2500", lat=str(IN_LAT), lon=str(IN_LON)),
            now=now,
        )
        assert result is not None
        self.assertTrue(result.should_start_capture)
        self.assertEqual(session.ingest_aircraft_json({}, now=now), [])

    def test_poller_uses_working_candidate(self) -> None:
        payload = {"aircraft": [{"hex": "abc123", "flight": "TEST1"}]}

        def fetch(source: str) -> dict:
            if source.endswith("missing.json"):
                raise FileNotFoundError(source)
            return payload

        poller = AircraftJsonPoller(
            ("/tmp/missing.json", "/tmp/present.json"),
            fetch=fetch,
        )
        got = poller.poll_once()
        self.assertEqual(got, payload)
        self.assertEqual(poller.latest(), payload)


class EnvAliasTests(unittest.TestCase):
    def test_readsb_host_wins(self) -> None:
        self.assertEqual(
            resolve_readsb_host(
                {"READSB_HOST": "readsb.local", "DUMP1090_HOST": "old.local"},
                platform="linux",
            ),
            "readsb.local",
        )

    def test_dump1090_host_alias(self) -> None:
        self.assertEqual(
            resolve_readsb_host({"DUMP1090_HOST": "100.69.136.21"}, platform="linux"),
            "100.69.136.21",
        )

    def test_platform_defaults(self) -> None:
        self.assertEqual(resolve_readsb_host({}, platform="darwin"), "sdrpi")
        self.assertEqual(resolve_readsb_host({}, platform="linux"), "localhost")

    def test_ports_and_json_candidates(self) -> None:
        self.assertEqual(resolve_sbs_port({"READSB_SBS_PORT": "40003", "DUMP1090_PORT": "30003"}), 40003)
        self.assertEqual(resolve_sbs_port({"DUMP1090_PORT": "30004"}), 30004)
        self.assertEqual(resolve_sbs_port({}), 30003)
        explicit = aircraft_json_candidates("sdrpi", {"READSB_AIRCRAFT_JSON": "/run/readsb/aircraft.json"})
        self.assertEqual(explicit, ("/run/readsb/aircraft.json",))
        defaults = aircraft_json_candidates("sdrpi", {})
        self.assertEqual(
            defaults,
            (
                "http://sdrpi/tar1090/data/aircraft.json",
                "/run/readsb/aircraft.json",
            ),
        )


class SidecarAndFilenameTests(unittest.TestCase):
    def test_filename_uses_icao24_and_eastern_slug(self) -> None:
        now = datetime(2026, 9, 5, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            default_recording_filename("a1b2c3", now=now, env={}),
            "recording_a1b2c3_20260905T080000EDT.wav",
        )
        self.assertNotIn("mean_", default_recording_filename("a1b2c3", now=now, env={}))

    def test_deprecated_icao_alias(self) -> None:
        self.assertEqual(resolve_recorder_icao24(None, "A1B2C3"), "a1b2c3")
        self.assertEqual(resolve_recorder_icao24("DEAD01", "A1B2C3"), "dead01")

    def test_snapshot_and_sidecar_stats(self) -> None:
        session = CaptureSession()
        now = datetime(2026, 9, 5, 4, 2, 0)
        result = session.ingest_sbs_line(
            _msg(3, alt="1800", lat=str(IN_LAT), lon=str(IN_LON)),
            now=now,
        )
        assert result is not None
        snap = track_snapshot(result.track, env={})
        self.assertEqual(snap["icao24"], "a1b2c3")
        self.assertEqual(snap["alt_baro_ft"], 1800)
        self.assertEqual(snap["fence_center_lat"], FENCE_CENTER_LAT)
        self.assertEqual(snap["fence_center_lon"], FENCE_CENTER_LON)
        self.assertEqual(snap["display_tz"], "America/New_York")
        self.assertIn("distance_nmi", snap)
        self.assertTrue(str(snap["last_update"]).endswith("-04:00"))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "recording_a1b2c3.json")
            Path(path).write_text(json.dumps(snap), encoding="utf-8")
            update_sidecar_audio_stats(
                path, 0.01, 0.5, "recording_a1b2c3.wav", env={}
            )
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(payload["audio_mean"], 0.01)
            self.assertEqual(payload["audio_range"], 0.5)
            self.assertEqual(payload["icao24"], "a1b2c3")
            self.assertIn("-04:00", payload["audio_saved_at"])


class DisplayTimezoneTests(unittest.TestCase):
    def test_winter_est_offset(self) -> None:
        utc = datetime(2026, 1, 15, 17, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(local_slug(utc, env={}), "20260115T120000EST")
        eastern = to_display(utc, resolve_display_tz({}))
        self.assertEqual(eastern.isoformat(), "2026-01-15T12:00:00-05:00")

    def test_summer_edt_offset(self) -> None:
        utc = datetime(2026, 7, 15, 16, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(local_slug(utc, env={}), "20260715T120000EDT")
        eastern = to_display(utc, resolve_display_tz({}))
        self.assertEqual(eastern.isoformat(), "2026-07-15T12:00:00-04:00")

    def test_utc_override_matches_utc_slug(self) -> None:
        utc = datetime(2026, 9, 6, 5, 51, 54, tzinfo=timezone.utc)
        env = {"MOTORID_TZ": "UTC"}
        self.assertEqual(local_slug(utc, env=env), utc_slug(utc))
        self.assertTrue(local_slug(utc, env=env).endswith("Z"))

    def test_format_track_line_bracket_is_eastern(self) -> None:
        generated = datetime(2026, 9, 6, 3, 43, 11)
        track = Track(
            icao24="49526a",
            msg_generated_at=generated,
            alt_baro_ft=32975,
            lat=42.5849,
            lon=-71.5493,
        )
        line = format_track_line(track, now=datetime(2026, 9, 6, 3, 43, 11), env={})
        self.assertTrue(line.startswith("[2026-09-05 23:43:11 EDT]"))
        self.assertIn("icao24: 49526a", line)

    def test_format_log_ts_utc_override(self) -> None:
        utc = datetime(2026, 9, 6, 3, 43, 11, tzinfo=timezone.utc)
        self.assertEqual(format_log_ts(utc, env={"MOTORID_TZ": "UTC"}), "2026-09-06 03:43:11")
        self.assertEqual(format_log_ts(utc, env={}), "2026-09-05 23:43:11 EDT")


if __name__ == "__main__":
    unittest.main()
