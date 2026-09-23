import io
import sys
import types
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

_fake = types.ModuleType("sounddevice")
_fake.rec = None
_fake.wait = lambda: None
sys.modules["sounddevice"] = _fake

import audiorecord_cmd
from audiorecord_cmd import ContinuousRecorder


class RecorderChunkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[int] = []

        def rec(frames: int, samplerate: int, channels: int) -> np.ndarray:
            self.calls.append(frames)
            return np.zeros((frames, channels), dtype=np.float32)

        self._rec = rec
        audiorecord_cmd.sd.rec = rec
        audiorecord_cmd.sd.wait = lambda: None

    def test_records_one_second_chunks_until_the_cap(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder = ContinuousRecorder(
                filename=str(Path(tmp) / "recording.wav"),
                duration=4,
                fs=8000,
                chunk_seconds=1.0,
                icao="ABCDEF",
            )
            with redirect_stdout(io.StringIO()):
                recorder.start_recording()
                assert recorder.thread is not None
                recorder.thread.join(timeout=2)
                self.assertFalse(recorder.thread.is_alive())
                recorder.stop_recording()

            self.assertEqual(self.calls, [8000, 8000, 8000, 8000])
            saved = list(Path(tmp).glob("*.wav"))
            self.assertEqual(len(saved), 1)
            name = saved[0].name
            self.assertIn("_ABCDEF_", name)
            self.assertIn("_mean_", name)
            self.assertIn("_range_", name)
            with wave.open(str(saved[0]), "rb") as handle:
                self.assertEqual(handle.getnchannels(), 1)
                self.assertEqual(handle.getsampwidth(), 4)
                self.assertEqual(handle.getframerate(), 8000)
                self.assertEqual(handle.getnframes(), 32000)

    def test_stop_saves_without_finishing_the_cap(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder = ContinuousRecorder(
                filename=str(Path(tmp) / "recording.wav"),
                duration=10,
                fs=8000,
                chunk_seconds=1.0,
                icao="ABCDEF",
            )

            def rec(frames: int, samplerate: int, channels: int) -> np.ndarray:
                self.calls.append(frames)
                if len(self.calls) == 2:
                    recorder.recording = False
                    recorder.stop_event.set()
                return np.zeros((frames, channels), dtype=np.float32)

            audiorecord_cmd.sd.rec = rec
            with redirect_stdout(io.StringIO()):
                recorder.start_recording()
                assert recorder.thread is not None
                recorder.thread.join(timeout=2)
                self.assertFalse(recorder.thread.is_alive())
                recorder.stop_recording()

            self.assertEqual(self.calls, [8000, 8000])
            saved = list(Path(tmp).glob("*.wav"))
            self.assertEqual(len(saved), 1)
            with wave.open(str(saved[0]), "rb") as handle:
                self.assertEqual(handle.getnframes(), 16000)


if __name__ == "__main__":
    unittest.main()
