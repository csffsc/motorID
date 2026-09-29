"""Splits, reject option, and the no-score gate. No field database."""

import io
import json
import sqlite3
import tempfile
import unittest
import wave
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

from classify_passes import run
from motorid_features.build import build, resolve_wav, wav_worker_count
from motorid_features.progress import Progress
from motorid_features.classify import (
    AUDIO_FEATURES,
    IDENTITY_FIELDS,
    TELEMETRY_FEATURES,
    apply_scale,
    evaluate_rows,
    leave_one_day_out,
    leave_one_hex_out,
    REJECT_PERCENTILE,
    prediction_log_is_blind,
    predict_split,
    render_run_markdown,
    screen_takes,
    telemetry_support_check,
    training_scale,
)

JET_AUDIO = (0.1, 0.2, 0.5, 0.2, 1500.0, 0.05, 4000.0, 30.0, 2.0)
PISTON_AUDIO = (0.4, 0.4, 0.15, 0.05, 800.0, 0.02, 1800.0, 70.0, 25.0)
JET_TRACK = (3.1, 9000.0, 280.0)
PISTON_TRACK = (2.1, 2500.0, 70.0)


def _row(
    take_id: int,
    hex_id: str,
    family: str,
    day: date,
    hour: int,
    audio: tuple[float, ...] = JET_AUDIO,
    track: tuple[float, float, float] = JET_TRACK,
    fence: tuple[float, int] = (4.0, 10000),
    wav: int = 1,
) -> dict:
    started = datetime(day.year, day.month, day.day, hour, 0, 0, tzinfo=timezone.utc)
    row = {
        "take_id": take_id,
        "started_at": started.isoformat(),
        "icao24": hex_id,
        "wav_resolved": wav,
        "wav_path": f"{hex_id}.wav",
        "filename_clock_offset_s": 3600.0,
        "queue_delay_s": 0.5,
        "audio_duration_s": 90.0,
        "cpa_time": (started + timedelta(seconds=10)).isoformat(),
        "clip_fraction": 0.0,
        "fence_radius_km": fence[0],
        "altitude_breach_ft": fence[1],
        "label_resolved": 1,
        "engine_family": family,
        "cpa_ground_km": track[0],
        "cpa_alt_ft": track[1],
        "cpa_gs_kt": track[2],
    }
    for name, value in zip(AUDIO_FEATURES, audio):
        row[name] = value
    return row


def _family_rows(
    family: str,
    hexes: tuple[str, ...],
    days: tuple[date, ...],
    audio: tuple[float, ...],
    track: tuple[float, float, float],
    start_id: int,
    fence: tuple[float, int] = (4.0, 10000),
    wav: int = 1,
) -> list[dict]:
    rows = []
    take_id = start_id
    for day in days:
        for hex_id in hexes:
            rows.append(_row(take_id, hex_id, family, day, take_id % 23, audio, track, fence, wav))
            take_id += 1
    return rows


def _two_families(wav: int = 1, audio_same: bool = False) -> list[dict]:
    days = (date(2026, 9, 23), date(2026, 9, 24))
    piston_audio = JET_AUDIO if audio_same else PISTON_AUDIO
    rows = _family_rows("jet", ("J1", "J2", "J3"), days, JET_AUDIO, JET_TRACK, 1, wav=wav)
    rows.extend(_family_rows("piston", ("P1", "P2", "P3"), days, piston_audio, PISTON_TRACK, len(rows) + 1, wav=wav))
    return rows


class ScreenTests(unittest.TestCase):
    def test_queue_clip_and_overlap(self) -> None:
        day = date(2026, 9, 23)
        clean = _row(1, "J1", "jet", day, 1)
        self.assertEqual(screen_takes([clean])[0][0]["take_id"], 1)
        late = _row(2, "J2", "jet", day, 3)
        late["queue_delay_s"] = 5.0
        self.assertEqual(len(screen_takes([late])[0]), 1)
        later = dict(late)
        later["queue_delay_s"] = 5.1
        reasons = screen_takes([later])[1][0]["dirty_reasons"]
        self.assertIn("queue delay above 5s", reasons)
        clipped = _row(3, "J3", "jet", day, 4)
        clipped["clip_fraction"] = 0.05
        self.assertEqual(len(screen_takes([clipped])[0]), 1)
        square = dict(clipped)
        square["clip_fraction"] = 0.06
        self.assertIn("clip fraction above 0.05", screen_takes([square])[1][0]["dirty_reasons"])
        missing = _row(4, "J4", "jet", day, 5, wav=0)
        self.assertIn("wav missing", screen_takes([missing])[1][0]["dirty_reasons"])
        host = _row(5, "J5", "jet", day, 6)
        guest = _row(6, "J6", "jet", day, 8)
        guest["cpa_time"] = host["cpa_time"]
        dirty = {row["take_id"]: row["dirty_reasons"] for row in screen_takes([host, guest])[1]}
        self.assertIn("other closest approach in window", dirty[5])


class SupportTests(unittest.TestCase):
    def test_no_score_without_two_families(self) -> None:
        days = (date(2026, 9, 23), date(2026, 9, 24))
        rows = _family_rows("jet", ("J1", "J2", "J3"), days, JET_AUDIO, JET_TRACK, 1)
        result = evaluate_rows(rows)
        self.assertEqual(result["result"], "no score")
        self.assertEqual(result["splits"]["leave_one_hex_out"]["audio"], "not run")
        self.assertNotIn("accepted_accuracy", json.dumps(result["splits"]))
        text = render_run_markdown([result])
        self.assertIn("no score", text)
        self.assertNotIn("acc ", text)
        self.assertIn("Telemetry support check", text)

    def test_no_score_on_one_day_or_too_few_hexes(self) -> None:
        one_day = _family_rows("jet", ("J1", "J2", "J3"), (date(2026, 9, 23),), JET_AUDIO, JET_TRACK, 1)
        one_day.extend(
            _family_rows("piston", ("P1", "P2", "P3"), (date(2026, 9, 23),), PISTON_AUDIO, PISTON_TRACK, 10)
        )
        self.assertEqual(evaluate_rows(one_day)["result"], "no score")
        self.assertEqual(leave_one_day_out(one_day, "audio")["status"], "not run")
        few_hexes = _family_rows("jet", ("J1", "J2"), (date(2026, 9, 23), date(2026, 9, 24)), JET_AUDIO, JET_TRACK, 1)
        few_hexes.extend(
            _family_rows(
                "piston",
                ("P1", "P2"),
                (date(2026, 9, 23), date(2026, 9, 24)),
                PISTON_AUDIO,
                PISTON_TRACK,
                20,
            )
        )
        # 2 hexes x 2 dates = 4 passes, short of 5, and short of 3 hexes.
        self.assertEqual(evaluate_rows(few_hexes)["result"], "no score")
        self.assertEqual(leave_one_hex_out([few_hexes[0]], "telemetry")["status"], "not run")

    def test_fences_are_not_pooled(self) -> None:
        days = (date(2026, 9, 23), date(2026, 9, 24))
        rows = _family_rows("jet", ("J1", "J2", "J3"), days, JET_AUDIO, JET_TRACK, 1, fence=(4.0, 10000))
        rows.extend(
            _family_rows(
                "piston",
                ("P1", "P2", "P3"),
                days,
                PISTON_AUDIO,
                PISTON_TRACK,
                20,
                fence=(8.8, 7500),
            )
        )
        result = evaluate_rows(rows)
        self.assertEqual(result["result"], "no score")
        self.assertNotIn("accepted_accuracy", json.dumps(result["splits"]))

    def test_no_wavs_still_write_telemetry_support(self) -> None:
        rows = _two_families(wav=0)
        result = evaluate_rows(rows)
        self.assertEqual(result["result"], "no score")
        self.assertEqual(result["wavs_opened"], 0)
        self.assertEqual(result["clean_count"], 0)
        support = result["telemetry_support"]
        self.assertEqual(support["result"], "met")
        self.assertNotIn("accepted_accuracy", support)
        self.assertIn("Telemetry support check", support["text"])
        self.assertIn("not an accuracy", support["text"])
        text = render_run_markdown([result])
        self.assertIn("Telemetry support check", text)
        self.assertNotIn("acc ", text)
        unmet = _family_rows(
            "jet",
            ("J1",),
            (date(2026, 9, 23),),
            JET_AUDIO,
            JET_TRACK,
            1,
            wav=0,
        )
        check = telemetry_support_check(unmet)
        self.assertEqual(check["result"], "no score")
        self.assertIn("jet 1 pass / 1 hex / 1 date", check["text"])


class PrototypeTests(unittest.TestCase):
    def test_scale_uses_training_rows_only(self) -> None:
        mean, scale = training_scale(np.array([[0.0], [2.0]]))
        self.assertAlmostEqual(float(mean[0]), 1.0)
        self.assertAlmostEqual(float(scale[0]), 1.0)
        shifted = apply_scale(np.array([[101.0]]), mean, scale)
        self.assertAlmostEqual(float(shifted[0, 0]), 100.0)
        flat_mean, flat_scale = training_scale(np.ones((4, 1)))
        self.assertEqual(float(flat_scale[0]), 1.0)
        self.assertAlmostEqual(float(apply_scale(np.array([[3.0]]), flat_mean, flat_scale)[0, 0]), 2.0)

    def test_far_point_is_unknown(self) -> None:
        day = date(2026, 9, 23)
        train = [_row(index, "J1", "jet", day, index, JET_AUDIO, JET_TRACK) for index in range(1, 5)]
        train.extend(_row(index, "P1", "piston", day, index, PISTON_AUDIO, PISTON_TRACK) for index in range(5, 9))
        near = _row(10, "J9", "jet", day, 10, JET_AUDIO, JET_TRACK)
        far_audio = tuple(100.0 for _ in AUDIO_FEATURES)
        far = _row(11, "J8", "jet", day, 11, far_audio, JET_TRACK)
        predictions = predict_split(train, [near, far], "audio", "unit")
        by_id = {item["take_id"]: item for item in predictions}
        self.assertEqual(by_id[10]["predicted"], "jet")
        self.assertEqual(by_id[11]["predicted"], "unknown")
        self.assertGreater(by_id[11]["distance"], by_id[10]["distance"])
        self.assertTrue(prediction_log_is_blind(predictions))

    def test_tight_class_does_not_inherit_wide_radius(self) -> None:
        day = date(2026, 9, 23)
        zeros = tuple(0.0 for _ in AUDIO_FEATURES)
        tight = [_row(index, "P1", "piston", day, index, zeros, PISTON_TRACK) for index in range(1, 6)]
        wide = []
        for index, level in enumerate((20.0, 40.0, 60.0, 80.0, 100.0), start=6):
            audio = (level,) + zeros[1:]
            wide.append(_row(index, "J1", "jet", day, index, audio, JET_TRACK))
        probe_audio = (1.0,) + zeros[1:]
        probe = _row(20, "P9", "piston", day, 20, probe_audio, PISTON_TRACK)
        predicted = predict_split(tight + wide, [probe], "audio", "unit")[0]
        self.assertEqual(predicted["predicted"], "unknown")

        labels = ["piston"] * len(tight) + ["jet"] * len(wide)
        matrix = np.asarray(
            [[row[name] for name in AUDIO_FEATURES] for row in tight + wide],
            dtype=np.float64,
        )
        mean, scale = training_scale(matrix)
        z_train = apply_scale(matrix, mean, scale)
        centers = {
            label: z_train[np.asarray([item == label for item in labels])].mean(axis=0)
            for label in ("jet", "piston")
        }
        self_distances = [
            float(np.linalg.norm(vector - centers[label])) for vector, label in zip(z_train, labels)
        ]
        pooled = float(np.percentile(np.asarray(self_distances, dtype=np.float64), REJECT_PERCENTILE))
        probe_z = apply_scale(
            np.asarray([[probe[name] for name in AUDIO_FEATURES]], dtype=np.float64),
            mean,
            scale,
        )[0]
        distance_tight = float(np.linalg.norm(probe_z - centers["piston"]))
        distance_wide = float(np.linalg.norm(probe_z - centers["jet"]))
        tight_cutoff = float(
            np.percentile(
                np.asarray(
                    [
                        float(np.linalg.norm(vector - centers["piston"]))
                        for vector, label in zip(z_train, labels)
                        if label == "piston"
                    ],
                    dtype=np.float64,
                ),
                REJECT_PERCENTILE,
            )
        )
        self.assertLess(distance_tight, distance_wide)
        self.assertAlmostEqual(predicted["distance"], distance_tight)
        self.assertGreater(distance_tight, tight_cutoff)
        self.assertLessEqual(distance_tight, pooled)

    def test_feature_lists_exclude_identity(self) -> None:
        forbidden = set(IDENTITY_FIELDS)
        self.assertTrue(forbidden.isdisjoint(AUDIO_FEATURES))
        self.assertTrue(forbidden.isdisjoint(TELEMETRY_FEATURES))

    def test_splits_and_open_set_on_separable_families(self) -> None:
        rows = _two_families()
        saved: list[dict] = []
        result = evaluate_rows(rows, prediction_writer=saved.extend)
        self.assertEqual(result["result"], "scored")
        self.assertTrue(prediction_log_is_blind(saved))
        self.assertTrue(saved)
        audio = result["splits"]["leave_one_hex_out"]["audio"]
        track = result["splits"]["leave_one_hex_out"]["telemetry"]
        self.assertEqual(audio["accepted_accuracy"], 1.0)
        self.assertEqual(audio["rejection_rate"], 0.0)
        self.assertEqual(track["accepted_accuracy"], 1.0)
        day = result["splits"]["leave_one_day_out"]["audio"]
        self.assertEqual(day["accepted_accuracy"], 1.0)
        self.assertEqual(result["by_altitude"]["<5000ft"]["accepted_accuracy"], 1.0)
        self.assertEqual(result["by_altitude"][">=8000ft"]["accepted_accuracy"], 1.0)
        held = {item["held_out"]: item for item in result["open_set"]["leave_one_class"]}
        self.assertEqual(held["piston"]["unknown"], held["piston"]["n"])
        self.assertEqual(held["piston"]["wrong"], 0)
        self.assertEqual(held["jet"]["wrong"], 0)

    def test_identity_fields_do_not_change_predictions(self) -> None:
        rows = _two_families()
        first: list[dict] = []
        evaluate_rows(rows, prediction_writer=first.extend)
        for row in rows:
            row["callsign"] = "NOISE"
            row["lookup_icao_type"] = "B737"
            row["category"] = "A7"
            row["squawk"] = "7700"
            row["manufacturer"] = "Nope"
        second: list[dict] = []
        evaluate_rows(rows, prediction_writer=second.extend)
        key = lambda item: (item["take_id"], item["model"], item["split"], item["predicted"], item["distance"])
        self.assertEqual(sorted(first, key=key), sorted(second, key=key))

    def test_telemetry_separates_when_audio_cannot(self) -> None:
        result = evaluate_rows(_two_families(audio_same=True))
        audio = result["splits"]["leave_one_hex_out"]["audio"]
        track = result["splits"]["leave_one_hex_out"]["telemetry"]
        self.assertLess(audio["accepted_accuracy"], 1.0)
        self.assertEqual(track["accepted_accuracy"], 1.0)
        held = {item["held_out"]: item for item in result["open_set"]["leave_one_class"]}
        self.assertGreater(held["piston"]["wrong"], 0)
        self.assertEqual(held["piston"]["unknown"], 0)


class CliTests(unittest.TestCase):
    def test_resolve_wav_uses_wav_dir(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_dir = root / "db"
            wav_dir = root / "wavs"
            db_dir.mkdir()
            wav_dir.mkdir()
            (wav_dir / "take.wav").write_bytes(b"")
            found = resolve_wav("recording/take.wav", db_dir, wav_dir)
            self.assertEqual(found, wav_dir / "take.wav")

    def test_run_with_no_wavs_is_no_score(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_path = root / "motorid.sqlite"
            wav_dir = root / "wavs"
            wav_dir.mkdir()
            connection = sqlite3.connect(db_path)
            connection.executescript(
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
                """
            )
            started = "2026-09-23T03:04:06+00:00"
            connection.execute(
                "INSERT INTO takes VALUES (1, ?, 'abc123', NULL, 4.0, 10000, 32000, 90, 'USB', 0, 2)",
                (started,),
            )
            parsed = {"msg_type": "3", "lat": 42.53, "lon": -71.34, "altitude": 9000, "icao24": "abc123"}
            connection.execute(
                "INSERT INTO sbs_lines (take_id, recv_at, raw, msg_type, parsed_json) VALUES (1, ?, '', '3', ?)",
                (started, json.dumps(parsed)),
            )
            connection.execute(
                "INSERT INTO aircraft_json_snapshots (take_id, pulled_at, payload_json) VALUES (1, ?, ?)",
                (started, json.dumps({"hex": "abc123"})),
            )
            connection.execute(
                "INSERT INTO derived VALUES (1, 'TST', NULL, NULL, 'A3', 0, NULL, NULL, NULL, 0)"
            )
            connection.commit()
            connection.close()

            def fetch(url: str) -> tuple[int, str]:
                return 404, ""

            record = run(db_path, wav_dir, root / "out", fetch=fetch)
            self.assertEqual(record["result"], "no score")
            self.assertEqual(record["wavs_opened"], 0)
            self.assertIn("Telemetry support check", record["telemetry_support"]["text"])
            self.assertEqual(record["telemetry_support"]["result"], "no score")
            self.assertNotIn("accepted_accuracy", record["telemetry_support"])
            text = (root / "out" / "classifier_run.md").read_text()
            self.assertIn("no score", text)
            self.assertIn("Telemetry support check", text)
            self.assertNotIn("acc ", text)
            saved = json.loads((root / "out" / "classifier_run.json").read_text())
            self.assertEqual(saved["latest"]["result"], "no score")
            self.assertIn("text", saved["latest"]["telemetry_support"])


def _write_tone(path: Path) -> None:
    sample_rate = 8000
    times = np.arange(sample_rate) / sample_rate
    tone = 0.2 * np.sin(2 * np.pi * 400 * times)
    pcm = (np.clip(tone, -1.0, 1.0) * 2147483647.0).astype(np.int32)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(4)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())


def _two_take_db(root: Path) -> Path:
    db_path = root / "motorid.sqlite"
    connection = sqlite3.connect(db_path)
    connection.executescript(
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
        """
    )
    for take_id, hex_id, name in ((1, "aaaaaa", "a.wav"), (2, "bbbbbb", "b.wav")):
        started = f"2026-09-23T03:0{take_id}:00+00:00"
        _write_tone(root / name)
        connection.execute(
            "INSERT INTO takes VALUES (?, ?, ?, ?, 4.0, 10000, 8000, 1, 'USB', 0, 1)",
            (take_id, started, hex_id, name),
        )
        parsed = {"msg_type": "3", "lat": 42.53, "lon": -71.34, "altitude": 9000, "icao24": hex_id}
        connection.execute(
            "INSERT INTO sbs_lines (take_id, recv_at, raw, msg_type, parsed_json) VALUES (?, ?, '', '3', ?)",
            (take_id, started, json.dumps(parsed)),
        )
        connection.execute(
            "INSERT INTO aircraft_json_snapshots (take_id, pulled_at, payload_json) VALUES (?, ?, ?)",
            (take_id, started, json.dumps({"hex": hex_id})),
        )
        connection.execute(
            "INSERT INTO derived VALUES (?, 'TST', NULL, NULL, 'A3', 0, NULL, NULL, NULL, 0)",
            (take_id,),
        )
    connection.commit()
    connection.close()
    return db_path


class WavPoolTests(unittest.TestCase):
    def test_worker_count_leaves_one_core_free(self) -> None:
        with patch("motorid_features.build.os.cpu_count", return_value=8):
            self.assertEqual(wav_worker_count(20), 7)
        self.assertEqual(wav_worker_count(3, workers=7), 3)
        self.assertEqual(wav_worker_count(1, workers=7), 1)

    def test_process_pool_matches_one_process(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_path = _two_take_db(root)

            def fetch(url: str) -> tuple[int, str]:
                return 404, ""

            serial = build(db_path, root / "serial", fetch=fetch, workers=1)
            parallel = build(db_path, root / "parallel", fetch=fetch, workers=2)
            self.assertEqual(serial["takes"], 2)
            self.assertEqual(parallel["frames"], serial["frames"])
            self.assertGreater(serial["frames"], 0)
            serial_db = sqlite3.connect(root / "serial" / "passes.sqlite")
            parallel_db = sqlite3.connect(root / "parallel" / "passes.sqlite")
            serial_centroids = serial_db.execute(
                "SELECT take_id, centroid_hz, wav_resolved FROM passes ORDER BY take_id"
            ).fetchall()
            parallel_centroids = parallel_db.execute(
                "SELECT take_id, centroid_hz, wav_resolved FROM passes ORDER BY take_id"
            ).fetchall()
            serial_db.close()
            parallel_db.close()
            self.assertEqual(parallel_centroids, serial_centroids)
            self.assertEqual(parallel_centroids[0][2], 1)
            self.assertEqual(parallel_centroids[1][2], 1)


class ProgressTests(unittest.TestCase):
    def test_panel_redraws_on_a_terminal(self) -> None:
        stream = io.StringIO()
        panel = Progress(stream=stream, enabled=True)
        panel.update("measuring wavs  7 workers", 1, 4, "a.wav")
        panel.update("measuring wavs  7 workers", 2, 4, "b.wav")
        text = stream.getvalue()
        self.assertIn("[", text)
        self.assertIn("2/4", text)
        self.assertIn("b.wav", text)
        self.assertIn("\x1b[3A", text)
        panel.close()
        self.assertTrue(stream.getvalue().endswith("\n\n"))

    def test_quiet_when_disabled(self) -> None:
        stream = io.StringIO()
        panel = Progress(stream=stream, enabled=False)
        panel.update("measuring wavs", 1, 4, "a.wav")
        panel.close()
        self.assertEqual(stream.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
