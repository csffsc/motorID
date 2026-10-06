"""Tests for pass geometry, motor measurements, labels, and the training gate."""

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import wave
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

from faa_registry import build as build_faa_index
from motorid_features.audio import measure, read_wav
from motorid_features.build import build
from motorid_features.labels import apply_lookups, engine_family, lookup_one
from motorid_features.telemetry import (
    bearing_deg,
    build_row,
    estimate_clock_offset_s,
    filename_raw_delta_s,
    haversine_km,
    queue_delay_s,
    slant_km,
    wrap180,
)
from motorid_features.train_gate import training_block_reason

MIC_LAT = 42.52862
MIC_LON = -71.34803


def _write_wav(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 2147483647.0).astype(np.int32)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(4)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())


class GeometryTests(unittest.TestCase):
    def test_equator_degree(self) -> None:
        distance = haversine_km(0.0, 0.0, 0.0, 1.0)
        self.assertAlmostEqual(distance, 111.19, delta=0.2)

    def test_bearing_north_and_aspect_wrap(self) -> None:
        self.assertAlmostEqual(bearing_deg(0.0, 0.0, 1.0, 0.0), 0.0, delta=0.01)
        self.assertAlmostEqual(wrap180(10.0 - 350.0), 20.0, delta=0.001)

    def test_slant_range(self) -> None:
        # 10000 ft is 3.048 km. A 3 km ground range is a longer slant.
        self.assertAlmostEqual(slant_km(3.0, 10000.0), (9.0 + 3.048**2) ** 0.5, delta=0.001)

    def test_clock_offset_uses_the_earliest_gap(self) -> None:
        started = "2026-09-23T03:04:06+00:00"
        wav = "recording_abc123_20260923_040409_to_20260923_040539_mean_0.000_range_2.000.wav"
        raw = filename_raw_delta_s(started, wav)
        self.assertAlmostEqual(raw, 3603.0, delta=0.1)
        offset = estimate_clock_offset_s([3603.0, 3636.0, 3600.0])
        self.assertEqual(offset, 3600.0)
        self.assertAlmostEqual(queue_delay_s(3636.0, offset), 36.0, delta=0.1)

    def test_closest_approach_and_full_schema_nulls(self) -> None:
        started = datetime(2026, 9, 23, 3, 4, 6, tzinfo=timezone.utc)
        far = (started, MIC_LAT, MIC_LON + 0.05, haversine_km(MIC_LAT, MIC_LON, MIC_LAT, MIC_LON + 0.05))
        near_lon = MIC_LON + 0.02
        near_ground = haversine_km(MIC_LAT, MIC_LON, MIC_LAT, near_lon)
        lines = [
            {
                "recv_at": started,
                "msg_type": "3",
                "parsed": {
                    "msg_type": "3",
                    "lat": str(MIC_LAT),
                    "lon": str(MIC_LON + 0.05),
                    "altitude": "10000",
                    "callsign": "TST1",
                    "addr_non_icao": False,
                },
            },
            {
                "recv_at": started + timedelta(seconds=10),
                "msg_type": "4",
                "parsed": {
                    "msg_type": "4",
                    "ground_speed": "280",
                    "track": "90",
                    "vertical_rate": "-500",
                },
            },
            {
                "recv_at": started + timedelta(seconds=20),
                "msg_type": "3",
                "parsed": {
                    "msg_type": "3",
                    "lat": str(MIC_LAT),
                    "lon": str(near_lon),
                    "altitude": "9000",
                },
            },
        ]
        # silence unused far tuple; near point is the CPA
        self.assertLess(near_ground, far[3])
        row = build_row(
            {
                "id": 1,
                "started_at": started.isoformat(),
                "icao24": "abc123",
                "wav_path": "recording_abc123_20260923_040409_to_20260923_040539_mean_0.000_range_1.000.wav",
                "fence_radius_km": 4.0,
                "altitude_breach_ft": 10000,
                "audio_fs": 32000,
                "audio_duration_s": 90.0,
                "audio_device": "USB",
                "audio_mean": 0.0,
                "audio_range": 1.0,
            },
            lines,
            {"alt_baro": 9000, "hex": "abc123"},
            {"callsign": "TST1", "category": "A1", "lookup_hit": 0, "manufacturer": None, "icao_type": None},
            None,
            3600.0,
            ["altitude", "ground_speed", "vertical_rate", "track", "lat", "lon"],
            ["alt_baro", "geom_rate", "hex", "mlat"],
        )
        self.assertAlmostEqual(row["cpa_ground_km"], near_ground, delta=0.01)
        self.assertEqual(row["cpa_alt_ft"], 9000.0)
        self.assertEqual(row["cpa_gs_kt"], 280.0)
        self.assertAlmostEqual(row["queue_delay_s"], 3.0, delta=0.1)
        self.assertIsNone(row["snap_geom_rate"])
        self.assertEqual(row["snap_mlat"], None)
        self.assertEqual(row["manufacturer"], None)
        self.assertEqual(row["sbs_altitude_count"], 2)
        self.assertEqual(row["sbs_msg_3"], 2)
        self.assertEqual(row["sbs_msg_4"], 1)
        self.assertIsNone(row["verdict"])
        self.assertIsNone(row["clip_fraction"])
        self.assertEqual(row["label_resolved"], 0)
        self.assertIn("slant_series", row)


class AudioTests(unittest.TestCase):
    def test_modulation_and_band_of_a_tone(self) -> None:
        sample_rate = 32000
        duration = 4.0
        times = np.arange(int(sample_rate * duration)) / sample_rate
        carrier = np.sin(2 * np.pi * 800 * times)
        envelope = 0.5 * (1.0 + 0.85 * np.sin(2 * np.pi * 40 * times))
        samples = carrier * envelope * 0.4
        samples[: int(0.3 * sample_rate)] *= 0.01
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tone.wav"
            _write_wav(path, samples, sample_rate)
            loaded, rate = read_wav(str(path))
        self.assertEqual(rate, sample_rate)
        frames, features = measure(loaded, rate, 1, None, [])
        self.assertGreater(len(frames), 10)
        self.assertLess(features["clip_fraction"], 0.01)
        self.assertGreater(features["band_200_1000"], 0.5)
        self.assertAlmostEqual(features["mod_hz"], 40.0, delta=2.0)
        self.assertGreater(features["mod_prominence"], 5.0)
        self.assertEqual(features["mod_hz_2"], 0.0)
        self.assertEqual(features["mod_peak_ratio"], 0.0)
        self.assertIsNone(features["level_vs_range_corr"])

    def test_harmonic_stack_is_peaked_in_the_low_band(self) -> None:
        sample_rate = 32000
        times = np.arange(int(sample_rate * 4)) / sample_rate
        stack = sum(np.sin(2 * np.pi * freq * times) for freq in (100.0, 200.0, 300.0, 400.0))
        samples = stack / 4.0 * 0.4
        _, features = measure(samples, sample_rate, 1, None, [])
        self.assertAlmostEqual(features["harmonic_hz"], 100.0, delta=5.0)
        self.assertGreater(features["low_band_crest"], 5.0)
        self.assertLess(features["low_band_flatness"], 0.05)

    def test_two_rate_envelope_keeps_the_second_peak(self) -> None:
        sample_rate = 32000
        times = np.arange(int(sample_rate * 4)) / sample_rate
        carrier = np.sin(2 * np.pi * 800 * times)
        envelope = 1.0 + 0.55 * np.sin(2 * np.pi * 70 * times) + 0.25 * np.sin(2 * np.pi * 30 * times)
        _, features = measure(carrier * envelope * 0.3, sample_rate, 1, None, [])
        self.assertAlmostEqual(features["mod_hz"], 70.0, delta=2.0)
        self.assertAlmostEqual(features["mod_hz_2"], 30.0, delta=2.0)
        self.assertGreater(features["mod_peak_ratio"], 0.0)
        self.assertLess(features["mod_peak_ratio"], 1.0)
        self.assertGreater(features["mod_share_40_80"], features["mod_share_15_40"])

    def test_band_switch_has_more_flux_than_a_steady_tone(self) -> None:
        sample_rate = 32000
        times = np.arange(int(sample_rate * 4)) / sample_rate
        steady = 0.4 * np.sin(2 * np.pi * 150 * times)
        half = times.size // 2
        switched = np.concatenate(
            [
                np.sin(2 * np.pi * 150 * times[:half]),
                np.sin(2 * np.pi * 3000 * times[half:]),
            ]
        )
        _, steady_features = measure(steady, sample_rate, 1, None, [])
        _, switched_features = measure(switched * 0.4, sample_rate, 2, None, [])
        self.assertGreater(switched_features["band_flux"], steady_features["band_flux"])
        self.assertGreater(switched_features["spectral_flux"], steady_features["spectral_flux"])

    def test_impulse_train_has_a_higher_crest_than_a_sine(self) -> None:
        sample_rate = 32000
        times = np.arange(int(sample_rate * 4)) / sample_rate
        sine = 0.5 * np.sin(2 * np.pi * 200 * times)
        impulse = np.zeros_like(times)
        impulse[::500] = 0.9
        _, sine_features = measure(sine, sample_rate, 1, None, [])
        _, impulse_features = measure(impulse, sample_rate, 2, None, [])
        self.assertGreater(sine_features["waveform_crest"], 1.2)
        self.assertGreater(impulse_features["waveform_crest"], sine_features["waveform_crest"])

    def test_noise_stores_zero_for_a_missing_harmonic_peak(self) -> None:
        sample_rate = 32000
        times = np.arange(int(sample_rate * 4)) / sample_rate
        noise = np.random.default_rng(1).normal(0.0, 0.05, times.size)
        _, features = measure(noise, sample_rate, 1, None, [])
        self.assertEqual(features["harmonic_hz"], 0.0)
        for name in (
            "low_band_crest",
            "low_band_flatness",
            "mod_hz",
            "mod_prominence",
            "mod_share_15_40",
            "mod_share_40_80",
            "band_flux",
            "spectral_flux",
            "waveform_crest",
        ):
            self.assertIsNotNone(features[name])
            self.assertTrue(np.isfinite(features[name]))

    def test_clip_fraction(self) -> None:
        samples = np.ones(32000, dtype=np.float64)
        _, features = measure(samples, 32000, 1, None, [])
        self.assertGreater(features["clip_fraction"], 0.99)


class LabelTests(unittest.TestCase):
    def test_engine_family_mapping(self) -> None:
        self.assertEqual(engine_family("J", "L"), "jet")
        self.assertEqual(engine_family("P", "L"), "piston")
        self.assertEqual(engine_family("T", "L"), "turboprop")
        self.assertEqual(engine_family("T", "H"), "helicopter")
        self.assertIsNone(engine_family("E", "L"))

    def test_lookup_uses_type_table(self) -> None:
        aircraft_csv = (
            "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"
            "A2BC12,N27546,B39M,Boeing,737 MAX 9,United Airlines\n"
        )
        model_csv = (
            "ICAO,Manufacturer,Model,Engines,EngineTypeCode,EnginePlacementCode,SpeciesCode,WakeTurbulenceCode,IsActive\n"
            "B39M,Boeing,737 MAX 9,2,J,,L,H,1\n"
        )

        def fetch(url: str) -> tuple[int, str]:
            if "aircraft/schema-01" in url:
                return 200, aircraft_csv
            if "model-type" in url:
                return 200, model_csv
            return 404, ""

        found = lookup_one("a2bc12", fetch, {})
        self.assertEqual(found["engine_family"], "jet")
        self.assertEqual(found["lookup_icao_type"], "B39M")
        self.assertEqual(found["label_resolved"], 1)
        self.assertIsNone(found["lookup_error"])

    def test_parallel_lookup_matches_serial_including_shared_failures(self) -> None:
        aircraft_csv = (
            "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"
            "AAAAAA,N1,B39M,Boeing,737,United\n"
            "BBBBBB,N2,B738,Boeing,737,Delta\n"
            "CCCCCC,N3,C172,Cessna,172,Owner\n"
        )

        def fetch(url: str) -> tuple[int, str]:
            if "aircraft/schema-01" in url:
                return 200, aircraft_csv
            if url.endswith("/C.csv"):
                return 200, (
                    "ICAO,Manufacturer,Model,Engines,EngineTypeCode,EnginePlacementCode,"
                    "SpeciesCode,WakeTurbulenceCode,IsActive\n"
                    "C172,Cessna,172,1,P,,L,L,1\n"
                )
            if "model-type" in url:
                return 404, ""
            return 404, ""

        serial = [
            {"icao24": "aaaaaa", "label_resolved": 0},
            {"icao24": "aaaaaa", "label_resolved": 0},
            {"icao24": "bbbbbb", "label_resolved": 0},
            {"icao24": "cccccc", "label_resolved": 0},
            {"icao24": "cccccc", "label_resolved": 1, "engine_family": "keep"},
        ]
        parallel = [dict(row) for row in serial]
        progress: list[tuple[int, int, str]] = []

        def record(done: int, total: int, hex_code: str) -> None:
            progress.append((done, total, hex_code))

        apply_lookups(serial, fetch=fetch, workers=1)
        apply_lookups(parallel, fetch=fetch, on_progress=record, workers=4)
        self.assertEqual(parallel, serial)
        self.assertEqual(serial[0]["lookup_error"], "model type HTTP 404")
        self.assertEqual(serial[1]["lookup_error"], "type B39M not in model table")
        self.assertEqual(serial[2]["lookup_error"], "type B738 not in model table")
        self.assertEqual(serial[3]["engine_family"], "piston")
        self.assertEqual(serial[4]["engine_family"], "piston")
        self.assertEqual([done for done, _total, _hex in progress], [1, 2, 3])

    def test_apply_phase_counts_every_take(self) -> None:
        aircraft_csv = (
            "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"
            "AAAAAA,N1,B39M,Boeing,737,United\n"
            "BBBBBB,N2,B39M,Boeing,737,Delta\n"
        )

        def fetch(url: str) -> tuple[int, str]:
            if "aircraft/schema-01" in url:
                return 200, aircraft_csv
            if url.endswith("/B.csv"):
                return 200, (
                    "ICAO,Manufacturer,Model,Engines,EngineTypeCode,EnginePlacementCode,"
                    "SpeciesCode,WakeTurbulenceCode,IsActive\n"
                    "B39M,Boeing,737,2,J,,L,L,1\n"
                )
            return 404, ""

        applied: list[int] = []

        def record_apply(done: int, total: int, _hex: str) -> None:
            applied.append(done)
            self.assertEqual(total, 2)

        rows = [
            {"icao24": "aaaaaa", "label_resolved": 0},
            {"icao24": "bbbbbb", "label_resolved": 0},
        ]
        apply_lookups(rows, fetch=fetch, on_apply=record_apply, workers=2)
        self.assertEqual(applied, [1, 2])
        self.assertEqual(rows[0]["engine_family"], "jet")

    def test_worker_error_prints_without_waiting_for_the_other_lookups(self) -> None:
        release = threading.Event()

        def fetch(url: str) -> tuple[int, str]:
            if "/B/" in url or "bbbbbb" in url.lower():
                raise RuntimeError("lookup failed")
            release.wait(timeout=5)
            return 200, "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"

        rows = [
            {"icao24": "aaaaaa", "label_resolved": 0},
            {"icao24": "bbbbbb", "label_resolved": 0},
        ]
        started = time.monotonic()
        try:
            with self.assertRaises(RuntimeError):
                apply_lookups(rows, fetch=fetch, workers=2)
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            release.set()

    def test_non_200_directory_is_not_cached_or_treated_as_a_miss(self) -> None:
        empty_aircraft = "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"
        calls: list[str] = []

        def fetch(url: str) -> tuple[int, str]:
            calls.append(url)
            if "aircraft/schema-01" in url:
                return 503, ""
            if "adsbdb.com" in url:
                return 200, '{"response": {}}'
            return 200, ""

        cache: dict[str, str] = {}
        found = lookup_one("abc123", fetch, cache)
        self.assertEqual(found["lookup_error"], "standing data HTTP 503")
        self.assertNotEqual(found["lookup_error"], "hex not in standing data or adsbdb")
        self.assertEqual(found["label_resolved"], 0)
        self.assertFalse(any("aircraft/schema-01" in url for url in cache))
        standing_calls = [url for url in calls if "aircraft/schema-01" in url]
        lookup_one("abc123", fetch, cache)
        standing_again = [url for url in calls if "aircraft/schema-01" in url]
        self.assertGreater(len(standing_again), len(standing_calls))

        adsb_calls: list[str] = []

        def fetch_adsb(url: str) -> tuple[int, str]:
            adsb_calls.append(url)
            if "aircraft/schema-01" in url:
                return 200, empty_aircraft
            if "adsbdb.com" in url:
                return 502, ""
            return 200, ""

        adsb_cache: dict[str, str] = {}
        missed = lookup_one("abc123", fetch_adsb, adsb_cache)
        self.assertEqual(missed["lookup_error"], "adsbdb HTTP 502")
        self.assertNotEqual(missed["lookup_error"], "hex not in standing data or adsbdb")
        self.assertFalse(any("adsbdb.com" in url for url in adsb_cache))
        before = len([url for url in adsb_calls if "adsbdb.com" in url])
        lookup_one("abc123", fetch_adsb, adsb_cache)
        after = len([url for url in adsb_calls if "adsbdb.com" in url])
        self.assertGreater(after, before)

        def fetch_miss(url: str) -> tuple[int, str]:
            if "aircraft/schema-01" in url:
                return 200, empty_aircraft
            if "adsbdb.com" in url:
                return 200, '{"response": {}}'
            return 200, ""

        confirmed = lookup_one("ffffff", fetch_miss, {})
        self.assertEqual(confirmed["lookup_error"], "hex not in standing data or adsbdb")
        self.assertEqual(confirmed["label_resolved"], 0)

    def test_faa_piston_code_fills_engine_family_when_directories_miss(self) -> None:
        empty_aircraft = "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"

        def fetch(url: str) -> tuple[int, str]:
            if "aircraft/schema-01" in url:
                return 200, empty_aircraft
            if "adsbdb.com" in url:
                return 200, '{"response": {}}'
            return 200, ""

        with tempfile.TemporaryDirectory() as folder:
            zip_path = os.path.join(folder, "ReleasableAircraft.zip")
            db_path = os.path.join(folder, "faa_registry.sqlite")
            fixture = Path(__file__).resolve().parent / "fixtures" / "faa"
            with zipfile.ZipFile(zip_path, "w") as archive:
                for name in ("MASTER.txt", "ACFTREF.txt", "ENGINE.txt"):
                    archive.write(fixture / name, arcname=f"database/{name}")
            build_faa_index(zip_path, db_path)
            with patch.dict(os.environ, {"MOTORID_FAA_DB": db_path}):
                found = lookup_one("abc123", fetch, {})
                missing = lookup_one("ffffff", fetch, {})
        self.assertEqual(found["engine_family"], "piston")
        self.assertEqual(found["label_resolved"], 1)
        self.assertIsNone(found["lookup_error"])
        self.assertEqual(missing["lookup_error"], "hex not in standing data or adsbdb")
        self.assertEqual(missing["label_resolved"], 0)
        self.assertIsNone(missing["engine_family"])

    def test_duplicate_hexes_open_the_faa_index_once(self) -> None:
        empty_aircraft = "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"
        calls = {"n": 0}

        def fetch(url: str) -> tuple[int, str]:
            if "aircraft/schema-01" in url:
                return 200, empty_aircraft
            if "adsbdb.com" in url:
                return 200, '{"response": {}}'
            return 200, ""

        def counting(db_path: str, icao24: str) -> dict[str, str] | None:
            calls["n"] += 1
            if icao24.lower() != "abc123":
                return None
            return {"engine_type_code": "1", "reg": "N1", "mfr": "Cessna", "model": "172"}

        rows = [{"icao24": "abc123", "label_resolved": 0} for _ in range(20)]
        with patch("motorid_features.labels.lookup_faa", counting):
            apply_lookups(rows, fetch=fetch, workers=4)
        self.assertEqual(calls["n"], 1)
        self.assertTrue(all(row["engine_family"] == "piston" for row in rows))


class BuildTests(unittest.TestCase):
    def test_end_to_end_keeps_nulls_and_blocks_training(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_path = root / "motorid.sqlite"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE takes (
                    id INTEGER PRIMARY KEY, started_at TEXT, icao24 TEXT, wav_path TEXT,
                    fence_radius_km REAL, altitude_breach_ft INTEGER, audio_fs INTEGER,
                    audio_duration_s REAL, audio_device TEXT, audio_mean REAL, audio_range REAL
                );
                CREATE TABLE sbs_lines (
                    id INTEGER PRIMARY KEY, take_id INTEGER, recv_at TEXT, raw TEXT,
                    msg_type TEXT, parsed_json TEXT
                );
                CREATE TABLE aircraft_json_snapshots (
                    id INTEGER PRIMARY KEY, take_id INTEGER, pulled_at TEXT, payload_json TEXT
                );
                CREATE TABLE derived (
                    take_id INTEGER PRIMARY KEY, callsign TEXT, reg TEXT, icao_type TEXT,
                    category TEXT, addr_non_icao INTEGER, manufacturer TEXT, model TEXT,
                    submodel TEXT, lookup_hit INTEGER
                );
                CREATE TABLE reviews (
                    take_id INTEGER PRIMARY KEY, verdict TEXT, note TEXT, reviewed_at TEXT
                );
                """
            )
            started = "2026-09-23T03:04:06+00:00"
            wav_name = "recording_a2bc12_20260923_040409_to_20260923_040539_mean_0.000_range_2.000.wav"
            conn.execute(
                "INSERT INTO takes VALUES (1, ?, 'a2bc12', ?, 4.0, 10000, 32000, 90, 'USB', 0, 2)",
                (started, wav_name),
            )
            sample_rate = 8000
            times = np.arange(sample_rate) / sample_rate
            tone = 0.2 * np.sin(2 * np.pi * 400 * times)
            _write_wav(root / wav_name, tone, sample_rate)
            base = datetime(2026, 9, 23, 3, 4, 0, tzinfo=timezone.utc)
            for index, second in enumerate((0, 10)):
                instant = (base + timedelta(seconds=second)).isoformat()
                lon = MIC_LON + (0.04 if second == 0 else 0.01)
                parsed = {
                    "msg_type": "3",
                    "lat": MIC_LAT,
                    "lon": lon,
                    "altitude": 10000 - second * 10,
                    "icao24": "a2bc12",
                }
                conn.execute(
                    "INSERT INTO sbs_lines (take_id, recv_at, raw, msg_type, parsed_json) VALUES (1, ?, '', '3', ?)",
                    (instant, json.dumps(parsed)),
                )
            conn.execute(
                "INSERT INTO aircraft_json_snapshots (take_id, pulled_at, payload_json) VALUES (1, ?, ?)",
                (started, json.dumps({"hex": "a2bc12", "alt_baro": 10000})),
            )
            conn.execute(
                "INSERT INTO derived VALUES (1, 'UAL521', NULL, NULL, 'A3', 0, NULL, NULL, NULL, 0)"
            )
            conn.commit()
            conn.close()

            def fetch(url: str) -> tuple[int, str]:
                if "aircraft/schema-01" in url:
                    return 200, (
                        "ICAO,Registration,ModelICAO,Manufacturer,Model,Operator\n"
                        "A2BC12,N27546,B39M,Boeing,737 MAX 9,United Airlines\n"
                    )
                if "model-type" in url:
                    return 200, (
                        "ICAO,Manufacturer,Model,Engines,EngineTypeCode,EnginePlacementCode,"
                        "SpeciesCode,WakeTurbulenceCode,IsActive\n"
                        "B39M,Boeing,737 MAX 9,2,J,,L,H,1\n"
                    )
                return 404, ""

            summary = build(db_path, root / "out", fetch=fetch)
            self.assertEqual(summary["takes"], 1)
            self.assertGreater(summary["frames"], 0)
            self.assertIn("two engine families", summary["training_block_reason"] or "")
            saved = sqlite3.connect(root / "out" / "passes.sqlite")
            columns = [row[1] for row in saved.execute("PRAGMA table_info(passes)")]
            self.assertIn("snap_geom_rate", columns)
            self.assertIn("manufacturer", columns)
            self.assertIn("mod_hz", columns)
            self.assertIn("harmonic_hz", columns)
            self.assertIn("band_flux", columns)
            self.assertIn("waveform_crest", columns)
            self.assertIn("engine_family", columns)
            names = [row[1] for row in saved.execute("PRAGMA table_info(passes)")]
            values = saved.execute("SELECT * FROM passes").fetchone()
            stored = dict(zip(names, values))
            self.assertEqual(stored["engine_family"], "jet")
            self.assertIsNone(stored["snap_geom_rate"])
            self.assertIsNone(stored["manufacturer"])
            self.assertEqual(stored["wav_resolved"], 1)
            frame_count = saved.execute("SELECT COUNT(*) FROM audio_frames").fetchone()[0]
            self.assertGreater(frame_count, 0)
            saved.close()
            report = (root / "out" / "quality_report.md").read_text()
            self.assertIn("Not trained", report)


class GateTests(unittest.TestCase):
    def test_blocks_without_wavs_and_without_two_families(self) -> None:
        self.assertIn("wav", training_block_reason([{"wav_resolved": 0, "engine_family": "jet", "label_resolved": 1}]))
        rows = [
            {"wav_resolved": 1, "engine_family": "jet", "label_resolved": 1},
            {"wav_resolved": 1, "engine_family": "piston", "label_resolved": 1},
        ]
        self.assertIn("two engine families", training_block_reason(rows))
        ready = []
        for _ in range(5):
            ready.append({"wav_resolved": 1, "engine_family": "jet", "label_resolved": 1})
            ready.append({"wav_resolved": 1, "engine_family": "piston", "label_resolved": 1})
        self.assertIsNone(training_block_reason(ready))


if __name__ == "__main__":
    unittest.main()
