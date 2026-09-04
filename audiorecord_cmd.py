from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import wave
from datetime import datetime
from typing import Any, Callable

import numpy as np

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None


class ContinuousRecorder:
    def __init__(
        self,
        filename: str = "recording.wav",
        duration: int = 5,
        fs: int = 32000,
        channels: int = 1,
        icao: str | None = None,
        stop_file: str | None = None,
        chunk_seconds: int = 1,
        require_input: bool = True,
        capture: Callable[[], Any] | None = None,
    ) -> None:
        self.filename = str(filename)
        self.duration = duration
        self.fs = fs
        self.channels = channels
        self.icao = icao
        self.stop_file = stop_file
        self.chunk_seconds = chunk_seconds
        self.require_input = require_input
        self.capture = capture
        self.recording = False
        self.audio_data: list[Any] = []
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.start_time: datetime | None = None

    def stop_signaled(self) -> bool:
        if self.stop_event.is_set():
            return True
        if self.stop_file and os_path_exists(self.stop_file):
            return True
        return False

    def start_recording(self) -> None:
        if self.require_input and not has_input_device():
            raise RuntimeError("No input audio device (max_input_channels > 0).")
        self.recording = True
        self.stop_event.clear()
        self.start_time = datetime.now()
        self.thread = threading.Thread(target=self._record)
        self.thread.daemon = False
        self.thread.start()
        print("Recording started... Press Ctrl+C or call stop_recording() to stop")

    def stop_recording(self) -> bool:
        self.recording = False
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        if not self.audio_data:
            print("Nothing was saved; no audio captured.")
            return False
        self._save_audio()
        print("Recording stopped and saved to", self.filename)
        return True

    def _record(self) -> None:
        elapsed = 0.0
        while (
            self.recording
            and not self.stop_event.is_set()
            and elapsed < self.duration
        ):
            if self.stop_signaled():
                break
            if self.capture is not None:
                chunk = self.capture()
            else:
                if sd is None:
                    break
                chunk = sd.rec(
                    int(self.chunk_seconds * self.fs),
                    samplerate=self.fs,
                    channels=self.channels,
                )
                sd.wait()
            self.audio_data.append(chunk)
            elapsed += self.chunk_seconds

    def _process_chunk(self, chunk: Any) -> Any:
        threshold = 0.0001
        chunk[np.abs(chunk) < threshold] = 0
        return chunk

    def _save_audio(self) -> None:
        if not self.audio_data:
            return
        full_audio = np.concatenate(self.audio_data, axis=0)
        end_time = datetime.now()
        start_time = self.start_time or end_time
        start_str = start_time.strftime("%Y%m%d_%H%M%S")
        end_str = end_time.strftime("%Y%m%d_%H%M%S")
        base_name, ext = self.filename.rsplit(".", 1)
        mean_val = np.mean(full_audio)
        range_val = np.max(full_audio) - np.min(full_audio)
        mean_str = f"{mean_val:.3f}"
        range_str = f"{range_val:.3f}"
        icao_part = ""
        if self.icao is not None and self.icao != "":
            icao_part = f"_{self.icao}"
        self.filename = (
            f"{base_name}{icao_part}_{start_str}_to_{end_str}"
            f"_mean_{mean_str}_range_{range_str}.{ext}"
        )
        full_audio = np.nan_to_num(full_audio, nan=0.0, posinf=0.0, neginf=0.0)
        max_val = np.max(np.abs(full_audio))
        if max_val > 0:
            normalized_audio = full_audio / max_val
        else:
            normalized_audio = full_audio
        scaled_audio = (normalized_audio * 2147483647).astype(np.int32)
        with wave.open(self.filename, "w") as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(4)
            wf.setframerate(self.fs)
            wf.writeframes(scaled_audio.tobytes())


def os_path_exists(path: str) -> bool:
    return os.path.exists(path)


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record audio for a specified duration")
    parser.add_argument(
        "--duration",
        type=int,
        default=5,
        help="Maximum duration to record in seconds (default: 5)",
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
    parser.add_argument(
        "--stop-file",
        type=str,
        default=None,
        help="Stop and save when this path exists",
    )
    args = parser.parse_args(argv)

    if args.icao is not None:
        if not args.icao:
            args.icao = None
        elif not args.icao.isalnum() or len(args.icao) > 10:
            raise ValueError("ICAO code must be alphanumeric and no more than 10 characters")

    if not has_input_device():
        print("No input audio device (max_input_channels > 0).", file=sys.stderr)
        return 1

    recorder = ContinuousRecorder(
        filename=args.filename,
        duration=args.duration,
        icao=args.icao,
        stop_file=args.stop_file,
        chunk_seconds=1,
    )
    recorder.start_recording()
    try:
        deadline = time.monotonic() + args.duration
        while time.monotonic() < deadline:
            if recorder.stop_signaled():
                break
            if recorder.thread is not None and not recorder.thread.is_alive():
                break
            time.sleep(0.1)
        print(f"\nStopping recording after {args.duration} seconds...")
        saved = recorder.stop_recording()
        return 0 if saved else 1
    except KeyboardInterrupt:
        print("\nStopping recording...")
        saved = recorder.stop_recording()
        return 0 if saved else 1


if __name__ == "__main__":
    sys.exit(main())
