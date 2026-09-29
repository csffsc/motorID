"""Tests for pass geometry, motor measurements, labels, and the training gate."""

import json
import sqlite3
import tempfile
import unittest
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from motorid_features.audio import measure, read_wav
from motorid_features.build import build
from motorid_features.labels import engine_family, lookup_one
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
        self.assertIsNone(features["level_vs_range_corr"])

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
