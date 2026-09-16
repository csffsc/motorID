from __future__ import annotations

import argparse
import sys
import threading
import wave
from datetime import datetime
from typing import Any

import numpy as np

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None


def has_input_device(devices: Any = None) -> bool:
    if devices is None:
        if sd is None:
            return False
        try:
            devices = sd.query_devices()
        except Exception:
            return False
    if isinstance(devices, dict):
        iterable = [devices]
    else:
        iterable = list(devices)
    for dev in iterable:
        if isinstance(dev, dict):
            channels = dev.get("max_input_channels", 0) or 0
        else:
            channels = getattr(dev, "max_input_channels", 0) or 0
        if int(channels) > 0:
            return True
    return False


def pcm_int32(samples: np.ndarray) -> np.ndarray:
    full_audio = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
    max_val = np.max(np.abs(full_audio)) if full_audio.size else 0
    if max_val > 0:
        normalized = full_audio / max_val
    else:
        normalized = full_audio
    # float32 2147483647 rounds to 2147483648; scale in float64 and clip.
    return np.clip(
        normalized.astype(np.float64) * 2147483647.0,
        -2147483648.0,
        2147483647.0,
    ).astype(np.int32)


class ContinuousRecorder:
    def __init__(
        self,
        filename: str = "recording.wav",
        duration: int | float | None = 5,
        fs: int = 32000,
        channels: int = 1,
        icao: str | None = None,
        require_input: bool = True,
    ) -> None:
        self.filename = str(filename)
        self.duration = duration
        self.fs = fs
        self.channels = channels
        self.icao = icao
        self.require_input = require_input
        self.recording = False
        self.audio_data: list[np.ndarray] = []
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.start_time: datetime | None = None

    def start_recording(self) -> None:
        if self.require_input and not has_input_device():
            raise RuntimeError("No input audio device (max_input_channels > 0).")
        self.recording = True
        self.stop_event.clear()
        self.audio_data = []
        self.start_time = datetime.now()
        self.thread = threading.Thread(target=self._record, daemon=True)
        self.thread.start()
        print("Recording started... Press Ctrl+C or call stop_recording() to stop")

    def stop_recording(self) -> bool:
        self.recording = False
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None
        if not self.audio_data:
            print("Nothing was saved; no audio captured.")
            return False
        self._save_audio()
        print("Recording stopped and saved to", self.filename)
        return True

    def _record(self) -> None:
        if sd is None:
            return
        frames: list[np.ndarray] = []
        captured = 0
        target: int | None
        if self.duration is None:
            target = None
        else:
            target = int(float(self.duration) * self.fs)

        def callback(indata: np.ndarray, frame_count: int, time_info: Any, status: Any) -> None:
            nonlocal captured
            frames.append(indata.copy())
            captured += frame_count
            if self.stop_event.is_set():
                raise sd.CallbackStop
            if target is not None and captured >= target:
                raise sd.CallbackStop

        with sd.InputStream(
            samplerate=self.fs, channels=self.channels, callback=callback
        ):
            while not self.stop_event.is_set():
                if target is not None and captured >= target:
                    break
                self.stop_event.wait(0.1)

        if frames:
            combined = np.concatenate(frames, axis=0)
            if target is not None:
                combined = combined[:target]
            self.audio_data.append(combined)

    def _save_audio(self) -> None:
        if not self.audio_data:
            return
        full_audio = np.concatenate(self.audio_data, axis=0)
        scaled = pcm_int32(full_audio)
        with wave.open(self.filename, "w") as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(4)
            wf.setframerate(self.fs)
            wf.writeframes(scaled.tobytes())


class SessionRecorder:
    """In-process mic capture that runs until stop()."""

    def __init__(self, require_input: bool = True) -> None:
        self.require_input = require_input
        self._rec: ContinuousRecorder | None = None

    def start(self, filename: str, sample_rate_hz: int) -> None:
        rec = ContinuousRecorder(
            filename=filename,
            duration=None,
            fs=sample_rate_hz,
            require_input=self.require_input,
        )
        rec.start_recording()
        self._rec = rec

    def stop(self) -> bool:
        if self._rec is None:
            return False
        saved = self._rec.stop_recording()
        self._rec = None
        return saved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record audio for a specified duration")
    parser.add_argument(
        "--duration",
        type=int,
        default=5,
        help="Duration to record in seconds (default: 5)",
    )
    parser.add_argument(
        "--filename",
        type=str,
        default="recording.wav",
        help="Output filename (default: recording.wav)",
    )
    parser.add_argument(
        "--icao",
        type=str,
        default=None,
        help="ICAO 4-character code (max 10 alphanumeric characters)",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.icao is not None:
        if not args.icao:
            args.icao = None
        elif not args.icao.isalnum() or len(args.icao) > 10:
            parser.error("--icao must be alphanumeric and no more than 10 characters")

    recorder = ContinuousRecorder(
        filename=args.filename, duration=args.duration, icao=args.icao
    )
    recorder.start_recording()
    try:
        while recorder.thread is not None and recorder.thread.is_alive():
            recorder.thread.join(0.2)
        print(f"\nFinished recording after {args.duration} seconds...")
        recorder.stop_recording()
    except KeyboardInterrupt:
        print("\nStopping recording early...")
        recorder.stop_recording()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
