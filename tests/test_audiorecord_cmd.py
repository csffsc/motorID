"""Recorder path/duration/ICAO tests. No microphone or PortAudio device."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import audiorecord_cmd

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "audiorecord_cmd.py")


class DurationTests(unittest.TestCase):
    def test_accepts_bounds(self) -> None:
        self.assertEqual(audiorecord_cmd.validate_duration(1), 1)
        self.assertEqual(audiorecord_cmd.validate_duration(120), 120)
        self.assertEqual(audiorecord_cmd.validate_duration("90"), 90)

    def test_rejects_out_of_range(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_duration(0)
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_duration(121)
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_duration(-5)
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_duration("nope")


class IcaoArgTests(unittest.TestCase):
    def test_accepts_six_hex(self) -> None:
        self.assertEqual(audiorecord_cmd.validate_icao("a1de8d"), "A1DE8D")
        self.assertEqual(audiorecord_cmd.validate_icao("~ABC123"), "ABC123")

    def test_rejects_raw_sbs_junk(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_icao("../etc")
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_icao("N12345")
        with self.assertRaises(argparse.ArgumentTypeError):
            audiorecord_cmd.validate_icao("ABC1234")


class RecordingPathTests(unittest.TestCase):
    def test_writes_under_recordings_and_creates_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings = os.path.join(tmp, "recordings")
            path = audiorecord_cmd.resolve_recording_path("recording.wav", recordings_dir=recordings)
            self.assertTrue(os.path.isdir(recordings))
            self.assertEqual(os.path.realpath(path), os.path.realpath(os.path.join(recordings, "recording.wav")))
            self.assertTrue(os.path.realpath(path).startswith(os.path.realpath(recordings) + os.sep))

    def test_rejects_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings = os.path.join(tmp, "recordings")
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("/tmp/outside.wav", recordings_dir=recordings)

    def test_rejects_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings = os.path.join(tmp, "recordings")
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("../escape.wav", recordings_dir=recordings)
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("foo/../bar.wav", recordings_dir=recordings)

    def test_rejects_nested_relative_and_non_wav(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings = os.path.join(tmp, "recordings")
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("nested/out.wav", recordings_dir=recordings)
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("recording.mp3", recordings_dir=recordings)
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("recording", recordings_dir=recordings)

    def test_build_wav_name_stays_in_recordings_and_ignores_raw_icao(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings = os.path.join(tmp, "recordings")
            base = audiorecord_cmd.resolve_recording_path("recording.wav", recordings_dir=recordings)
            good = audiorecord_cmd.build_wav_filename(
                base, "ABC123", "20260101_000000", "20260101_000090", "0.001", "0.500"
            )
            self.assertTrue(os.path.realpath(good).startswith(os.path.realpath(recordings) + os.sep))
            self.assertIn("_ABC123_", os.path.basename(good))
            self.assertTrue(good.endswith(".wav"))

            ignored = audiorecord_cmd.build_wav_filename(
                base, "../etc", "20260101_000000", "20260101_000090", "0.001", "0.500"
            )
            self.assertNotIn("..", os.path.basename(ignored))
            self.assertNotIn("etc", os.path.basename(ignored))
            self.assertTrue(os.path.realpath(ignored).startswith(os.path.realpath(recordings) + os.sep))

    def test_rejects_empty_and_tilde_and_dot_wav(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings = os.path.join(tmp, "recordings")
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("", recordings_dir=recordings)
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("~out.wav", recordings_dir=recordings)
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path(".wav", recordings_dir=recordings)
            with self.assertRaises(ValueError):
                audiorecord_cmd.resolve_recording_path("..wav", recordings_dir=recordings)

    def test_parse_icao_none_is_unknown(self) -> None:
        self.assertIsNone(audiorecord_cmd.parse_icao(None))


class RecorderFailClosedTests(unittest.TestCase):
    def test_start_recording_requires_sounddevice(self) -> None:
        recorder = audiorecord_cmd.ContinuousRecorder(filename="recording.wav", icao="ABC123")
        with patch.object(audiorecord_cmd, "sd", None):
            with patch.object(audiorecord_cmd, "np", None):
                with self.assertRaises(RuntimeError):
                    recorder.start_recording()
                recorder._record()
                recorder._save_audio()
                self.assertEqual(recorder._process_chunk([0.0]), [0.0])
        recorder.stop_recording()


class CliRejectTests(unittest.TestCase):
    def test_cli_rejects_duration_over_cap(self) -> None:
        result = subprocess.run(
            [sys.executable, SCRIPT, "--duration", "121"],
            capture_output=True,
            text=True,
            cwd=os.path.dirname(SCRIPT),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duration", result.stderr.lower())

    def test_cli_rejects_absolute_filename(self) -> None:
        result = subprocess.run(
            [sys.executable, SCRIPT, "--filename", "/tmp/outside.wav"],
            capture_output=True,
            text=True,
            cwd=os.path.dirname(SCRIPT),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("absolute", result.stderr.lower())

    def test_cli_rejects_parent_filename(self) -> None:
        result = subprocess.run(
            [sys.executable, SCRIPT, "--filename", "../escape.wav"],
            capture_output=True,
            text=True,
            cwd=os.path.dirname(SCRIPT),
        )
        self.assertNotEqual(result.returncode, 0)

    def test_cli_rejects_non_hex_icao(self) -> None:
        result = subprocess.run(
            [sys.executable, SCRIPT, "--icao", "N12345"],
            capture_output=True,
            text=True,
            cwd=os.path.dirname(SCRIPT),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("hex", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
