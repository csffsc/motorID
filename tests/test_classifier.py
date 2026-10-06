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

from classify_passes import main, run
from motorid_features.build import build, resolve_wav, wav_worker_count
from motorid_features.progress import Progress
from motorid_features.classify import (
    AUDIO_FEATURES,
    DEFAULT_ACQUISITION_CUTOFF,
    HEADLINE_AUDIO_FEATURES,
    IDENTITY_FIELDS,
    TELEMETRY_FEATURES,
    apply_scale,
    compare_runs,
    evaluate_rows,
    leave_one_day_out,
    leave_one_hex_out,
    parse_acquisition_cutoff,
    prediction_log_is_blind,
    predict_split,
    REJECT_PERCENTILE,
    render_run_markdown,
    score_closed,
    score_closed_by_class,
    screen_takes,
    telemetry_support_check,
    training_scale,
    write_run_log,
)

def _pad_audio(base: tuple[float, ...]) -> tuple[float, ...]:
    extra = len(AUDIO_FEATURES) - len(base)
    if extra < 0:
        raise AssertionError("audio fixture is longer than the audio vector")
    return base + (0.0,) * extra


JET_AUDIO = _pad_audio((0.1, 0.2, 0.5, 0.2, 1500.0, 0.05, 4000.0, 30.0, 2.0))
PISTON_AUDIO = _pad_audio((0.4, 0.4, 0.15, 0.05, 800.0, 0.02, 1800.0, 70.0, 25.0))
JET_TRACK = (3.1, 9000.0, 280.0)
PISTON_TRACK = (2.1, 2500.0, 70.0)
PRE_DAYS = (date(2026, 9, 23), date(2026, 9, 24))
POST_DAYS = (date(2026, 9, 29), date(2026, 9, 30))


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


def _two_families(wav: int = 1, audio_same: bool = False, days: tuple[date, ...] = POST_DAYS) -> list[dict]:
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
        rows = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, JET_AUDIO, JET_TRACK, 1)
        result = evaluate_rows(rows)
        self.assertEqual(result["result"], "no score")
        self.assertEqual(result["splits"]["leave_one_hex_out"]["audio"], "not run")
        self.assertNotIn("accepted_accuracy", json.dumps(result["splits"]))
        text = render_run_markdown([result])
        self.assertIn("no score", text)
        self.assertNotIn("acc ", text)
        self.assertIn("Telemetry support check", text)

    def test_no_score_on_one_day_or_too_few_hexes(self) -> None:
        one_day = _family_rows("jet", ("J1", "J2", "J3"), (date(2026, 9, 29),), JET_AUDIO, JET_TRACK, 1)
        one_day.extend(
            _family_rows("piston", ("P1", "P2", "P3"), (date(2026, 9, 29),), PISTON_AUDIO, PISTON_TRACK, 10)
        )
        self.assertEqual(evaluate_rows(one_day)["result"], "no score")
        self.assertEqual(leave_one_day_out(one_day, "audio")["status"], "not run")
        post = evaluate_rows(one_day)["by_acquisition_era"]["post_cutoff"]["splits"]["leave_one_day_out"]["audio"]
        self.assertEqual(post, "not run")
        few_hexes = _family_rows("jet", ("J1", "J2"), POST_DAYS, JET_AUDIO, JET_TRACK, 1)
        few_hexes.extend(
            _family_rows(
                "piston",
                ("P1", "P2"),
                POST_DAYS,
                PISTON_AUDIO,
                PISTON_TRACK,
                20,
            )
        )
        # 2 hexes x 2 dates = 4 passes, short of 5, and short of 3 hexes.
        self.assertEqual(evaluate_rows(few_hexes)["result"], "no score")
        self.assertEqual(leave_one_hex_out([few_hexes[0]], "telemetry")["status"], "not run")

    def test_fences_are_not_pooled(self) -> None:
        rows = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, JET_AUDIO, JET_TRACK, 1, fence=(4.0, 10000))
        rows.extend(
            _family_rows(
                "piston",
                ("P1", "P2", "P3"),
                POST_DAYS,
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
        self.assertGreater(by_id[10]["second_distance"], by_id[10]["distance"] * 1.1)
        self.assertTrue(prediction_log_is_blind(predictions))

    def test_close_runner_up_rejects_audio_and_leaves_telemetry(self) -> None:
        day = date(2026, 9, 29)
        train = []
        for index, level in enumerate((0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 200.0), start=1):
            train.append(
                _row(index, "J1", "jet", day, index, _named_audio(band_20_200=level), (level, 1000.0, 100.0))
            )
        for index in range(11, 21):
            train.append(
                _row(
                    index,
                    "P1",
                    "piston",
                    day,
                    index,
                    _named_audio(band_20_200=100.0),
                    (100.0, 1000.0, 100.0),
                )
            )
        close = _row(30, "X1", "jet", day, 12, _named_audio(band_20_200=59.0), (59.0, 1000.0, 100.0))
        far = _row(31, "X2", "jet", day, 13, _named_audio(band_20_200=20.0), (20.0, 1000.0, 100.0))
        audio = {item["take_id"]: item for item in predict_split(train, [close, far], "audio", "unit")}
        self.assertEqual(audio[30]["candidate"], "jet")
        self.assertLessEqual(audio[30]["distance"], audio[30]["cutoff"] + 1e-8)
        self.assertLessEqual(audio[30]["second_distance"], audio[30]["distance"] * 1.1 + 1e-8)
        self.assertEqual(audio[30]["predicted"], "unknown")
        self.assertEqual(audio[31]["predicted"], "jet")
        self.assertGreater(audio[31]["second_distance"], audio[31]["distance"] * 1.1 + 1e-8)
        telemetry = {item["take_id"]: item for item in predict_split(train, [close, far], "telemetry", "unit")}
        self.assertEqual(telemetry[30]["candidate"], "jet")
        self.assertLessEqual(telemetry[30]["second_distance"], telemetry[30]["distance"] * 1.1 + 1e-8)
        self.assertEqual(telemetry[30]["predicted"], "jet")
        self.assertEqual(telemetry[31]["predicted"], "jet")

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
        self.assertEqual(result["headline_scope"], "post_cutoff")
        self.assertTrue(prediction_log_is_blind(saved))
        self.assertTrue(saved)
        identities = [
            (item["take_id"], item["model"], item["split"], item["evaluation_scope"]) for item in saved
        ]
        self.assertEqual(len(identities), len(set(identities)))
        self.assertIn("post_cutoff", {item["evaluation_scope"] for item in saved})
        self.assertIn("mixed_diagnostic", {item["evaluation_scope"] for item in saved})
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
        self.assertEqual(audio["rejection_rate"], 1.0)
        self.assertIsNone(audio["accepted_accuracy"])
        self.assertEqual(track["accepted_accuracy"], 1.0)
        self.assertEqual(track["rejection_rate"], 0.0)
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

            serial_panel = io.StringIO()
            parallel_panel = io.StringIO()
            serial = build(
                db_path,
                root / "serial",
                fetch=fetch,
                workers=1,
                progress=Progress(stream=serial_panel, enabled=True),
            )
            parallel = build(
                db_path,
                root / "parallel",
                fetch=fetch,
                workers=2,
                progress=Progress(stream=parallel_panel, enabled=True),
            )
            self.assertIn("measuring wavs", serial_panel.getvalue())
            self.assertNotIn("workers", serial_panel.getvalue())
            self.assertIn("measuring wavs  2 workers", parallel_panel.getvalue())
            self.assertIn("looking up engine family  2 workers", parallel_panel.getvalue())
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
            label_sql = (
                "SELECT take_id, engine_family, label_resolved, lookup_error, lookup_icao_type "
                "FROM passes ORDER BY take_id"
            )
            serial_labels = serial_db.execute(label_sql).fetchall()
            parallel_labels = parallel_db.execute(label_sql).fetchall()
            serial_db.close()
            parallel_db.close()
            self.assertEqual(parallel_centroids, serial_centroids)
            self.assertEqual(parallel_labels, serial_labels)
            self.assertEqual(parallel_centroids[0][2], 1)
            self.assertEqual(parallel_centroids[1][2], 1)


def _prediction_key(prediction: dict) -> tuple:
    return (
        prediction["take_id"],
        prediction["model"],
        prediction["split"],
        prediction.get("evaluation_scope"),
    )


def _audio_predictions(predictions: list[dict]) -> list[dict]:
    return sorted((item for item in predictions if item["model"] == "audio"), key=_prediction_key)


def _telemetry_predictions(predictions: list[dict]) -> list[dict]:
    return sorted((item for item in predictions if item["model"] == "telemetry"), key=_prediction_key)


def _post_scope(record: dict) -> dict:
    return record["by_acquisition_era"]["post_cutoff"]


def _collect(rows: list[dict], **kwargs) -> tuple[dict, list[dict]]:
    saved: list[dict] = []
    record = evaluate_rows(rows, prediction_writer=saved.extend, **kwargs)
    return record, saved


def _write_passes(path: Path, rows: list[dict]) -> None:
    keys = sorted({key for row in rows for key in row})
    connection = sqlite3.connect(path)
    column_sql = ", ".join(f"{key} TEXT" for key in keys)
    connection.execute(f"CREATE TABLE passes ({column_sql})")
    placeholders = ", ".join("?" for _ in keys)
    for row in rows:
        connection.execute(
            f"INSERT INTO passes ({', '.join(keys)}) VALUES ({placeholders})",
            [None if row.get(key) is None else str(row.get(key)) for key in keys],
        )
    connection.commit()
    connection.close()


class ScoringPoolTests(unittest.TestCase):
    def test_two_worker_hex_split_matches_one_worker(self) -> None:
        rows = _two_families()
        with patch("motorid_features.classify.ProcessPoolExecutor") as pool:
            one = {
                model: leave_one_hex_out(rows, model, workers=1) for model in ("audio", "telemetry")
            }
            pool.assert_not_called()
        two = {model: leave_one_hex_out(rows, model, workers=2) for model in ("audio", "telemetry")}
        uneven = {model: leave_one_hex_out(rows, model, workers=4) for model in ("audio", "telemetry")}
        for model in ("audio", "telemetry"):
            self.assertEqual(two[model]["status"], "run")
            self.assertEqual(two[model]["predictions"], one[model]["predictions"])
            self.assertEqual(uneven[model]["predictions"], one[model]["predictions"])

    def test_two_worker_diagnostic_grid_matches_one_worker(self) -> None:
        rows = _two_families()
        with patch("motorid_features.classify.ProcessPoolExecutor") as pool:
            one = evaluate_rows(rows, workers=1)
            pool.assert_not_called()
        two = evaluate_rows(rows, workers=2)
        one_grid = one["by_acquisition_era"]["post_cutoff"]["diagnostic_grid"]
        two_grid = two["by_acquisition_era"]["post_cutoff"]["diagnostic_grid"]
        self.assertEqual(two_grid, one_grid)
        self.assertEqual(set(two_grid["percentiles"]), {"90", "95", "99"})
        self.assertEqual(set(two_grid["centers"]), {"1", "2", "3", "4"})
        self.assertIn("features", two_grid["compact_vector"])

    def test_scoring_progress_names_workers_when_more_than_one(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "motorid.sqlite"
            db.write_bytes(b"")
            out = root / "out"
            out.mkdir()
            _write_passes(out / "passes.sqlite", _two_families())
            titles: list[str] = []

            def capture(self, title: str, done: int, total: int, detail: str = "") -> None:
                titles.append(title)

            blank = {"result": "no score", "wavs_opened": 0, "reason": ""}
            with patch("classify_passes.evaluate_rows", return_value=blank), patch(
                "classify_passes.write_run_log"
            ), patch.object(Progress, "update", capture):
                run(db, root / "wavs", out, reuse=True, workers=2)
            self.assertIn("scoring  2 workers", titles)
            titles.clear()
            with patch("classify_passes.evaluate_rows", return_value=blank), patch(
                "classify_passes.write_run_log"
            ), patch.object(Progress, "update", capture):
                run(db, root / "wavs", out, reuse=True, workers=1)
            self.assertIn("scoring", titles)
            self.assertFalse(any(title.startswith("scoring ") for title in titles))


class AcquisitionEraTests(unittest.TestCase):
    def test_cutoff_boundaries_and_timezone_parsing(self) -> None:
        self.assertEqual(parse_acquisition_cutoff("2026-09-29T00:00:00Z"), DEFAULT_ACQUISITION_CUTOFF)
        self.assertEqual(parse_acquisition_cutoff("2026-09-29T05:00:00+05:00"), DEFAULT_ACQUISITION_CUTOFF)
        self.assertEqual(parse_acquisition_cutoff("2026-09-28T19:00:00-05:00"), DEFAULT_ACQUISITION_CUTOFF)
        with self.assertRaises(ValueError):
            parse_acquisition_cutoff("2026-09-29T00:00:00")
        with self.assertRaises(ValueError):
            evaluate_rows([], acquisition_cutoff=datetime(2026, 9, 29))

        before = _row(1, "J1", "jet", date(2026, 9, 28), 18)
        exact = _row(2, "J2", "jet", date(2026, 9, 29), 0)
        exact["started_at"] = "2026-09-29T00:00:00+00:00"
        exact["cpa_time"] = "2026-09-29T00:00:10+00:00"
        offset = _row(3, "J3", "jet", date(2026, 9, 28), 12)
        offset["started_at"] = "2026-09-29T03:00:00+04:00"
        offset["cpa_time"] = "2026-09-28T23:00:10+00:00"
        naive = _row(4, "P1", "piston", date(2026, 9, 28), 8)
        naive["started_at"] = "2026-09-28T08:00:00"
        naive["cpa_time"] = "2026-09-28T08:00:10"
        missing = _row(5, "P2", "piston", date(2026, 9, 29), 5)
        missing["started_at"] = None
        malformed = _row(6, "P3", "piston", date(2026, 9, 29), 6)
        malformed["started_at"] = "not-a-timestamp"
        result = evaluate_rows([before, exact, offset, naive, missing, malformed])
        pre_ids = result["by_acquisition_era"]["pre_cutoff"]["clean_take_ids"]
        post_ids = result["by_acquisition_era"]["post_cutoff"]["clean_take_ids"]
        mixed_ids = result["diagnostic_mixed"]["clean_take_ids"]
        self.assertEqual(pre_ids, [1, 3, 4])
        self.assertEqual(post_ids, [2])
        self.assertEqual(mixed_ids, [1, 2, 3, 4])
        self.assertEqual(result["unassigned_acquisition_time"]["count"], 2)
        self.assertEqual(result["unassigned_acquisition_time"]["take_ids"], [5, 6])
        self.assertNotIn(5, pre_ids + post_ids)
        self.assertNotIn(6, pre_ids + post_ids)

    def test_both_eras_always_exist(self) -> None:
        pre_only = evaluate_rows(_two_families(days=PRE_DAYS))
        self.assertEqual(set(pre_only["by_acquisition_era"]), {"pre_cutoff", "post_cutoff"})
        self.assertEqual(pre_only["by_acquisition_era"]["pre_cutoff"]["result"], "scored")
        self.assertEqual(pre_only["by_acquisition_era"]["post_cutoff"]["result"], "no score")
        self.assertEqual(pre_only["result"], "no score")
        self.assertEqual(pre_only["headline_scope"], "post_cutoff")

        post_only = evaluate_rows(_two_families())
        self.assertEqual(post_only["by_acquisition_era"]["post_cutoff"]["result"], "scored")
        self.assertEqual(post_only["by_acquisition_era"]["pre_cutoff"]["result"], "no score")
        self.assertEqual(post_only["result"], "scored")
        self.assertEqual(post_only["splits"], post_only["by_acquisition_era"]["post_cutoff"]["splits"])

    def test_pre_cutoff_rows_do_not_change_post_predictions(self) -> None:
        post = _two_families()
        shifted = tuple(1_000_000.0 + index for index in range(len(AUDIO_FEATURES)))
        pre = _family_rows("jet", ("A1", "A2", "A3"), PRE_DAYS, shifted, (50.0, 100.0, 10.0), 100)
        pre.extend(
            _family_rows(
                "piston",
                ("B1", "B2", "B3"),
                PRE_DAYS,
                tuple(-1_000_000.0 - index for index in range(len(AUDIO_FEATURES))),
                (0.1, 100.0, 5.0),
                200,
            )
        )
        alone, alone_predictions = _collect(post)
        mixed, mixed_predictions = _collect(post + pre)
        self.assertEqual(_post_scope(alone), _post_scope(mixed))
        self.assertEqual(alone["splits"], mixed["splits"])
        self.assertEqual(alone["open_set"], mixed["open_set"])
        self.assertEqual(alone["by_altitude"], mixed["by_altitude"])
        self.assertEqual(alone["fences"], mixed["fences"])
        alone_post = [item for item in alone_predictions if item["evaluation_scope"] == "post_cutoff"]
        mixed_post = [item for item in mixed_predictions if item["evaluation_scope"] == "post_cutoff"]
        self.assertEqual(sorted(alone_post, key=_prediction_key), sorted(mixed_post, key=_prediction_key))
        self.assertNotEqual(
            alone["diagnostic_mixed"]["clean_take_ids"],
            mixed["diagnostic_mixed"]["clean_take_ids"],
        )
        removed, removed_predictions = _collect(post)
        removed_post = [item for item in removed_predictions if item["evaluation_scope"] == "post_cutoff"]
        self.assertEqual(sorted(removed_post, key=_prediction_key), sorted(alone_post, key=_prediction_key))

    def test_closed_set_counts_and_both_accuracies(self) -> None:
        predictions = [
            {"take_id": 1, "predicted": "jet"},
            {"take_id": 2, "predicted": "piston"},
            {"take_id": 3, "predicted": "unknown"},
            {"take_id": 4, "predicted": None, "status": "missing features"},
            {"take_id": 5, "predicted": "piston"},
            {"take_id": 6, "predicted": "jet"},
            {"take_id": 7, "predicted": "unknown"},
            {"take_id": 8, "predicted": None, "status": "missing features"},
            {"take_id": 9, "predicted": "jet"},
        ]
        truth = {
            1: "jet",
            2: "jet",
            3: "jet",
            4: "jet",
            5: "piston",
            6: "piston",
            7: "piston",
            8: "piston",
        }
        metrics = score_closed(predictions, truth)
        self.assertEqual(metrics["right"], 2)
        self.assertEqual(metrics["wrong"], 2)
        self.assertEqual(metrics["unknown"], 2)
        self.assertEqual(metrics["missing"], 2)
        self.assertEqual(metrics["unresolved"], 1)
        self.assertEqual(metrics["accepted_accuracy"], 0.5)
        self.assertEqual(metrics["all_recording_accuracy"], 0.25)
        self.assertEqual(metrics["recordings"], 8)
        self.assertEqual(metrics["n"], 6)
        self.assertNotEqual(metrics["n"], metrics["recordings"])
        self.assertEqual(metrics["accepted_correct"], metrics["right"])
        self.assertEqual(metrics["accepted_wrong"], metrics["wrong"])
        self.assertEqual(metrics["rejected"], metrics["unknown"])
        by_class = score_closed_by_class(predictions, truth)
        self.assertEqual(by_class["jet"]["right"], 1)
        self.assertEqual(by_class["jet"]["wrong"], 1)
        self.assertEqual(by_class["jet"]["unknown"], 1)
        self.assertEqual(by_class["jet"]["missing"], 1)
        self.assertEqual(by_class["jet"]["accepted_accuracy"], 0.5)
        self.assertEqual(by_class["jet"]["all_recording_accuracy"], 0.25)
        self.assertEqual(by_class["piston"]["right"], 1)
        self.assertEqual(by_class["piston"]["wrong"], 1)
        self.assertEqual(by_class["piston"]["unknown"], 1)
        self.assertEqual(by_class["piston"]["missing"], 1)
        for field in ("right", "wrong", "unknown", "missing"):
            self.assertEqual(sum(item[field] for item in by_class.values()), metrics[field])

    def test_era_class_split_reporting(self) -> None:
        rows = _family_rows("jet", ("J1", "J2", "J3"), PRE_DAYS, JET_AUDIO, JET_TRACK, 1)
        rows.extend(_family_rows("piston", ("P1", "P2", "P3"), PRE_DAYS, PISTON_AUDIO, PISTON_TRACK, 100))
        rows.extend(_family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, JET_AUDIO, JET_TRACK, 200))
        rows.extend(_family_rows("piston", ("P1", "P2", "P3"), POST_DAYS, PISTON_AUDIO, PISTON_TRACK, 300))
        result = evaluate_rows(rows)
        self.assertEqual(result["splits"], result["by_acquisition_era"]["post_cutoff"]["splits"])
        for era in ("pre_cutoff", "post_cutoff"):
            splits = result["by_acquisition_era"][era]["splits"]
            for split_name in ("leave_one_hex_out", "leave_one_day_out"):
                for model in ("audio", "telemetry"):
                    metrics = splits[split_name][model]
                    self.assertIn("by_class", metrics)
                    self.assertEqual(set(metrics["by_class"]), {"jet", "piston"})
                    class_recordings = 0
                    for class_metrics in metrics["by_class"].values():
                        class_recordings += (
                            class_metrics["right"]
                            + class_metrics["wrong"]
                            + class_metrics["unknown"]
                            + class_metrics["missing"]
                        )
                        self.assertEqual(
                            class_metrics["accepted_accuracy"],
                            None
                            if class_metrics["right"] + class_metrics["wrong"] == 0
                            else class_metrics["right"] / (class_metrics["right"] + class_metrics["wrong"]),
                        )
                    self.assertEqual(class_recordings, metrics["recordings"])
        text = render_run_markdown([result])
        current_at = text.index("### Current post-cutoff")
        historical_at = text.index("### Historical pre-cutoff")
        diagnostic_at = text.index("### Diagnostic only")
        self.assertLess(current_at, historical_at)
        self.assertLess(historical_at, diagnostic_at)
        current = text[current_at:historical_at]
        historical = text[historical_at:diagnostic_at]
        diagnostic = text[diagnostic_at:]
        for section in (current, historical):
            for token in ("right", "wrong", "unknown", "missing", "accepted accuracy", "all-recording accuracy"):
                self.assertIn(token, section)
            self.assertIn("audio", section)
            self.assertIn("telemetry", section)
        self.assertIn("mixed_diagnostic", diagnostic)
        self.assertNotIn("mixed_diagnostic", text[:diagnostic_at])
        self.assertEqual(result["diagnostic_mixed"]["role"], "diagnostic_only")

    def test_telemetry_features_do_not_change_audio_predictions(self) -> None:
        rows = _two_families()
        _, first = _collect(rows)
        for row in rows:
            row["cpa_ground_km"], row["cpa_alt_ft"], row["cpa_gs_kt"] = JET_TRACK
        _, second = _collect(rows)
        self.assertEqual(_audio_predictions(first), _audio_predictions(second))
        self.assertNotEqual(_telemetry_predictions(first), _telemetry_predictions(second))
        self.assertTrue(set(AUDIO_FEATURES).isdisjoint(TELEMETRY_FEATURES))

    def test_post_cutoff_reject_diagnostics_stay_blind(self) -> None:
        self.assertEqual(REJECT_PERCENTILE, 95.0)
        day = date(2026, 9, 29)
        train = [_row(index, "J1", "jet", day, index, JET_AUDIO, JET_TRACK) for index in range(1, 5)]
        train.extend(_row(index, "P1", "piston", day, index, PISTON_AUDIO, PISTON_TRACK) for index in range(5, 9))
        far_audio = tuple(100.0 for _ in AUDIO_FEATURES)
        far = _row(11, "J8", "jet", day, 11, far_audio, JET_TRACK)
        rejected = predict_split(train, [far], "audio", "unit")[0]
        self.assertEqual(rejected["predicted"], "unknown")
        self.assertIsInstance(rejected["candidate"], str)
        self.assertIsNotNone(rejected["cutoff"])
        self.assertTrue(prediction_log_is_blind([rejected]))
        for field in ("engine_family", "icao24", "hex", "reg", "callsign", "manufacturer"):
            self.assertNotIn(field, rejected)

        result = evaluate_rows(_two_families(audio_same=True))
        post = _post_scope(result)
        self.assertEqual(post["role"], "current")
        for item in post["open_set"]["leave_one_class"]:
            self.assertEqual(sum(item["accepted_as"].values()), item["wrong"])
            self.assertGreater(item["wrong"], 0)
        curve = post["radius_diagnostics"]["threshold_curve"]
        self.assertTrue(curve)
        for points in curve.values():
            self.assertTrue(any(point["multiplier"] == 1.0 for point in points))
        encoded = json.dumps(post["radius_diagnostics"])
        self.assertNotIn("NaN", encoded)
        self.assertNotIn("Infinity", encoded)

        zeros = tuple(0.0 for _ in AUDIO_FEATURES)
        ones = tuple(1.0 for _ in AUDIO_FEATURES)
        flat = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, zeros, JET_TRACK, 1)
        flat.extend(_family_rows("piston", ("P1", "P2", "P3"), POST_DAYS, ones, PISTON_TRACK, 50))
        flat_result, flat_predictions = _collect(flat)
        post_audio = [
            item
            for item in flat_predictions
            if item["evaluation_scope"] == "post_cutoff" and item["model"] == "audio" and item.get("distance") is not None
        ]
        self.assertTrue(post_audio)
        self.assertTrue(all(item["cutoff"] == 0.0 for item in post_audio))
        self.assertTrue(all(item["radius_ratio"] is None for item in post_audio))
        diagnostics = _post_scope(flat_result)["radius_diagnostics"]
        self.assertGreater(diagnostics["zero_radius_count"], 0)
        flat_text = json.dumps(diagnostics)
        self.assertNotIn("NaN", flat_text)
        self.assertNotIn("Infinity", flat_text)

    def test_legacy_history_is_preserved_and_not_compared(self) -> None:
        current = evaluate_rows(_two_families())
        legacy = {
            "run_utc": "2026-09-23T00:00:00+00:00",
            "result": "scored",
            "clean_count": 4,
            "splits": {
                "leave_one_hex_out": {
                    "audio": {"accepted_accuracy": 0.25, "n": 4},
                    "telemetry": {"accepted_accuracy": 0.9, "n": 4},
                }
            },
        }
        skipped = compare_runs(legacy, current)
        self.assertIn("legacy", skipped)
        self.assertNotIn("->", skipped)
        self.assertNotIn("0.250", skipped)
        other_cutoff = json.loads(json.dumps(current))
        other_cutoff["acquisition_cutoff_utc"] = "2026-08-01T00:00:00+00:00"
        other_cutoff["splits"]["leave_one_hex_out"]["audio"]["accepted_accuracy"] = 0.1
        cutoff_note = compare_runs(current, other_cutoff)
        self.assertIn("cutoff", cutoff_note)
        self.assertNotIn("->", cutoff_note)
        self.assertNotIn("0.100", cutoff_note)
        changed = json.loads(json.dumps(current))
        changed["splits"]["leave_one_hex_out"]["audio"]["accepted_accuracy"] = 0.5
        self.assertIn("->", compare_runs(current, changed))

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            payload = {"latest": legacy, "history": [legacy]}
            (out / "classifier_run.json").write_text(json.dumps(payload, indent=2) + "\n")
            write_run_log(out, current)
            saved = json.loads((out / "classifier_run.json").read_text())
            self.assertEqual(saved["schema_version"], 2)
            self.assertEqual(saved["history"][0], legacy)
            self.assertEqual(saved["history"][1]["schema_version"], 2)
            self.assertEqual(saved["latest"]["headline_scope"], "post_cutoff")
            text = (out / "classifier_run.md").read_text()
            self.assertIn("legacy mixed diagnostic", text)
            self.assertNotIn("0.250 ->", text)
            self.assertIn("### Diagnostic only", text)

    def test_cli_forwards_cutoff_and_prints_post_cutoff_result(self) -> None:
        empty = evaluate_rows([])
        self.assertEqual(empty["acquisition_cutoff_utc"], "2026-09-29T00:00:00+00:00")
        self.assertEqual(empty["headline_scope"], "post_cutoff")
        self.assertEqual(empty["schema_version"], 2)
        self.assertEqual(empty["score_protocol"], "acquisition-era-v1")
        self.assertIn("pre_cutoff", empty["by_acquisition_era"])
        self.assertIn("post_cutoff", empty["by_acquisition_era"])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "motorid.sqlite"
            db.write_bytes(b"")
            wav_dir = root / "wavs"
            wav_dir.mkdir()
            out = root / "out"
            out.mkdir()
            _write_passes(out / "passes.sqlite", _two_families(days=PRE_DAYS))
            argv = [
                "classify_passes.py",
                "--db",
                str(db),
                "--wav-dir",
                str(wav_dir),
                "--out",
                str(out),
                "--reuse",
                "--acquisition-cutoff",
                "2026-09-29T00:00:00",
            ]
            with patch("sys.argv", argv), patch("sys.stderr", io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as caught:
                    main()
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("timezone", stderr.getvalue().lower())

            with patch("classify_passes.build") as build_mock:
                default_record = run(
                    db,
                    wav_dir,
                    out,
                    reuse=True,
                    acquisition_cutoff=parse_acquisition_cutoff("2026-09-29T00:00:00Z"),
                )
                build_mock.assert_not_called()
            self.assertEqual(default_record["acquisition_cutoff_utc"], "2026-09-29T00:00:00+00:00")
            self.assertEqual(default_record["by_acquisition_era"]["pre_cutoff"]["result"], "scored")
            self.assertEqual(default_record["result"], "no score")
            self.assertEqual(default_record["diagnostic_mixed"]["result"], "scored")

            early_out = root / "early"
            early_out.mkdir()
            _write_passes(early_out / "passes.sqlite", _two_families(days=PRE_DAYS))
            with patch("classify_passes.build") as build_mock:
                early_record = run(
                    db,
                    wav_dir,
                    early_out,
                    reuse=True,
                    acquisition_cutoff=parse_acquisition_cutoff("2026-09-01T00:00:00+00:00"),
                )
                build_mock.assert_not_called()
            self.assertEqual(early_record["by_acquisition_era"]["post_cutoff"]["result"], "scored")
            self.assertEqual(early_record["by_acquisition_era"]["pre_cutoff"]["result"], "no score")
            self.assertNotEqual(
                default_record["by_acquisition_era"]["post_cutoff"]["clean_take_ids"],
                early_record["by_acquisition_era"]["post_cutoff"]["clean_take_ids"],
            )
            self.assertTrue(early_record["by_acquisition_era"]["post_cutoff"]["clean_take_ids"])

            printed = io.StringIO()
            print_argv = [
                "classify_passes.py",
                "--db",
                str(db),
                "--wav-dir",
                str(wav_dir),
                "--out",
                str(out),
                "--reuse",
                "--acquisition-cutoff",
                "2026-09-29T00:00:00Z",
            ]
            with patch("sys.argv", print_argv), patch("sys.stdout", printed):
                main()
            lines = printed.getvalue().splitlines()
            self.assertEqual(lines[0], "no score")
            self.assertIn("2026-09-29T00:00:00+00:00", lines)
            self.assertIn("post_cutoff", lines)


def _named_audio(**values: float) -> tuple[float, ...]:
    audio = {name: 0.0 for name in AUDIO_FEATURES}
    audio.update(values)
    return tuple(audio[name] for name in AUDIO_FEATURES)


def _assert_matches_headline(test: unittest.TestCase, row: dict, headline: dict) -> None:
    for field in ("right", "wrong", "unknown", "accepted_accuracy", "all_recording_accuracy"):
        test.assertEqual(row[field], headline[field])
    piston = headline["by_class"]["piston"]
    for field in ("right", "wrong", "unknown", "accepted_accuracy", "all_recording_accuracy"):
        test.assertEqual(row["piston"][field], piston[field])


class DebugOutputTests(unittest.TestCase):
    def test_near_runner_up_stays_blind(self) -> None:
        rows = _family_rows("jet", ("J1",), POST_DAYS, _named_audio(band_20_200=-0.5), JET_TRACK, 1)
        rows.extend(_family_rows("jet", ("J2",), POST_DAYS, _named_audio(band_20_200=0.0), JET_TRACK, 10))
        rows.extend(_family_rows("jet", ("J3",), POST_DAYS, _named_audio(band_20_200=0.5), JET_TRACK, 20))
        rows.extend(_family_rows("piston", ("P1", "P2"), POST_DAYS, _named_audio(band_20_200=1.0), PISTON_TRACK, 30))
        rows.extend(_family_rows("piston", ("P3",), POST_DAYS, _named_audio(band_20_200=0.48), PISTON_TRACK, 40))
        result, saved = _collect(rows)
        self.assertTrue(prediction_log_is_blind(saved))
        post_audio = [
            item
            for item in saved
            if item["evaluation_scope"] == "post_cutoff" and item["model"] == "audio" and item["split"] == "leave-one-hex-out"
        ]
        probe = [item for item in post_audio if item["take_id"] in (40, 41)]
        self.assertEqual(len(probe), 2)
        for prediction in probe:
            self.assertEqual(prediction["predicted"], "unknown")
            self.assertEqual(prediction["candidate"], "jet")
            self.assertEqual(prediction["second_candidate"], "piston")
            self.assertAlmostEqual(prediction["margin"], prediction["second_distance"] - prediction["distance"])
            self.assertLessEqual(prediction["second_distance"], prediction["distance"] * 1.1 + 1e-8)
            self.assertLessEqual(prediction["distance"], prediction["cutoff"] + 1e-8)
            for field in ("engine_family", "icao24", "hex", "reg", "registration", "callsign"):
                self.assertNotIn(field, prediction)
        post = _post_scope(result)
        margins = post["debug"]["margins"]
        self.assertIsNotNone(margins["median_margin"])
        audio_calls = post["debug"]["calls"]["leave_one_hex_out"]["audio"]
        self.assertGreaterEqual(audio_calls["confusion"]["piston"]["jet"], 2)
        self.assertGreaterEqual(audio_calls["unknown"], 2)
        accepted = post["debug"]["calls"]["open_set_accepted_as"]["leave_one_class"]
        self.assertTrue(any(item["accepted_as"] for item in accepted))
        text = render_run_markdown([result])
        current = text[text.index("### Current post-cutoff") : text.index("### Historical pre-cutoff")]
        self.assertIn("#### Post-cutoff debug", current)
        self.assertIn("accepted_as", current)
        self.assertIn("within 10%", current)

    def test_outlier_hex_dominates_center_shift_and_miss_medians(self) -> None:
        rows = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, _named_audio(band_20_200=5000.0), JET_TRACK, 1)
        rows.extend(_family_rows("piston", ("P1", "P2", "P3"), POST_DAYS, _named_audio(band_20_200=0.0), PISTON_TRACK, 20))
        rows.extend(_family_rows("piston", ("OX",), POST_DAYS, _named_audio(band_20_200=1000.0), PISTON_TRACK, 40))
        result = evaluate_rows(rows)
        post = _post_scope(result)
        shift = post["debug"]["center_shift"]
        self.assertEqual(shift["label"], "diagnostic")
        self.assertIn("fold-local", shift["note"])
        self.assertEqual(shift["hexes"][0]["hex"], "OX")
        self.assertEqual(shift["hexes"][0]["passes"], 2)
        self.assertGreater(shift["hexes"][0]["shift"], shift["hexes"][1]["shift"])
        contrast = post["debug"]["feature_contrast"]
        self.assertEqual(contrast["miss_medians"]["piston"]["band_20_200"], 1000.0)
        self.assertEqual(contrast["diagnostic_raw_centers"]["piston"]["band_20_200"], 250.0)
        self.assertIn("harmonic_hz", contrast["miss_medians"]["piston"])
        self.assertIn("band_flux", contrast["diagnostic_raw_centers"]["jet"])
        self.assertIn("low_band_crest", contrast["diagnostic_raw_centers"]["piston"])
        text = render_run_markdown([result])
        current = text[text.index("### Current post-cutoff") : text.index("### Historical pre-cutoff")]
        self.assertIn("OX", current)
        self.assertIn("harmonic_hz", current)

    def test_percentile_row_adds_unknowns_without_moving_the_headline(self) -> None:
        rows = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, _named_audio(band_20_200=1000.0), JET_TRACK, 1)
        rows.extend(_family_rows("piston", ("P1",), POST_DAYS, _named_audio(band_20_200=45.0), PISTON_TRACK, 20))
        rows.extend(_family_rows("piston", ("P2", "P3"), POST_DAYS, _named_audio(band_20_200=0.0), PISTON_TRACK, 30))
        outlier = _family_rows("piston", ("P4",), POST_DAYS, _named_audio(band_20_200=0.0), PISTON_TRACK, 40)
        outlier[1]["band_20_200"] = 60.0
        rows.extend(outlier)
        result = evaluate_rows(rows)
        post = _post_scope(result)
        headline = post["splits"]["leave_one_hex_out"]["audio"]
        grid = post["diagnostic_grid"]
        self.assertEqual(grid["label"], "diagnostic")
        self.assertNotIn("best", grid)
        self.assertNotIn("selected", grid)
        _assert_matches_headline(self, grid["percentiles"]["95"], headline)
        _assert_matches_headline(self, grid["centers"]["1"], headline)
        self.assertGreater(grid["percentiles"]["90"]["unknown"], grid["percentiles"]["95"]["unknown"])
        text = render_run_markdown([result])
        current = text[text.index("### Current post-cutoff") : text.index("### Historical pre-cutoff")]
        self.assertIn("Diagnostic grid, not a headline", current)
        self.assertIn("percentile 95", current)
        self.assertLess(current.index("percentile 90"), current.index("percentile 95"))

    def test_two_centers_recover_a_family_the_mean_misses(self) -> None:
        rows = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, _named_audio(band_20_200=50.0), JET_TRACK, 1)
        rows.extend(_family_rows("piston", ("P1", "P2"), POST_DAYS, _named_audio(band_20_200=0.0), PISTON_TRACK, 20))
        rows.extend(_family_rows("piston", ("P3", "P4"), POST_DAYS, _named_audio(band_20_200=100.0), PISTON_TRACK, 40))
        result = evaluate_rows(rows)
        post = _post_scope(result)
        headline = post["splits"]["leave_one_hex_out"]["audio"]
        grid = post["diagnostic_grid"]
        _assert_matches_headline(self, grid["centers"]["1"], headline)
        self.assertGreater(grid["centers"]["2"]["piston"]["right"], grid["centers"]["1"]["piston"]["right"])
        self.assertEqual(headline["accepted_accuracy"], grid["centers"]["1"]["accepted_accuracy"])
        self.assertNotEqual(headline["right"], grid["centers"]["2"]["right"])

    def test_headline_vector_drops_crest_and_full_vector_stays_diagnostic(self) -> None:
        dropped = {
            "band_200_1000",
            "band_1k_4k",
            "band_4k_8k",
            "flatness",
            "rolloff_hz",
            "mod_hz",
            "waveform_crest",
        }
        self.assertTrue(dropped.isdisjoint(HEADLINE_AUDIO_FEATURES))
        self.assertEqual(
            HEADLINE_AUDIO_FEATURES,
            tuple(name for name in AUDIO_FEATURES if name not in dropped),
        )
        self.assertIn("waveform_crest", AUDIO_FEATURES)
        self.assertEqual(len(AUDIO_FEATURES), 19)
        jet = _named_audio(
            band_20_200=0.2,
            band_200_1000=0.2,
            band_1k_4k=0.5,
            band_4k_8k=0.2,
            centroid_hz=1000.0,
            flatness=0.05,
            rolloff_hz=4000.0,
            mod_hz=30.0,
            mod_prominence=5.0,
        )
        piston = _named_audio(
            band_20_200=0.2,
            band_200_1000=0.55,
            band_1k_4k=0.1,
            band_4k_8k=0.05,
            centroid_hz=1000.0,
            flatness=0.3,
            rolloff_hz=1500.0,
            mod_hz=90.0,
            mod_prominence=5.0,
        )
        rows = _family_rows("jet", ("J1", "J2", "J3"), POST_DAYS, jet, JET_TRACK, 1)
        rows.extend(_family_rows("piston", ("P1", "P2", "P3"), POST_DAYS, piston, PISTON_TRACK, 20))
        result, saved = _collect(rows)
        self.assertTrue(prediction_log_is_blind(saved))
        post = _post_scope(result)
        headline = post["splits"]["leave_one_hex_out"]["audio"]
        self.assertNotEqual(headline["accepted_accuracy"], 1.0)
        full = post["diagnostic_grid"]["full_vector"]
        self.assertEqual(full["label"], "diagnostic")
        self.assertEqual(full["features"], list(AUDIO_FEATURES))
        self.assertIn("waveform_crest", full["features"])
        self.assertIn("band_200_1000", full["features"])
        self.assertEqual(full["accepted_accuracy"], 1.0)
        self.assertIn("full vector", render_run_markdown([result]))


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
