from __future__ import annotations

import argparse
import threading
import time
from datetime import datetime
from typing import Optional

import numpy as np
import sounddevice as sd
import wave

from adsb import default_recording_filename, resolve_recorder_icao24, update_sidecar_audio_stats


class ContinuousRecorder:
    def __init__(
        self,
        filename: str = "recording.wav",
        duration: int = 5,
        fs: int = 32000,
        channels: int = 1,
        icao24: Optional[str] = None,
        sidecar: Optional[str] = None,
    ):
        self.filename = str(filename)
        self.duration = duration
        self.fs = fs
        self.channels = channels
        self.icao24 = icao24
        self.sidecar = sidecar
        self.recording = False
        self.audio_data = []
        self.thread = None
        self.stop_event = threading.Event()
        self.start_time = None

    def start_recording(self):
        self.recording = True
        self.stop_event.clear()
        self.start_time = datetime.now()
        self.thread = threading.Thread(target=self._record)
        self.thread.daemon = True
        self.thread.start()
        print("Recording started... Press Ctrl+C or call stop_recording() to stop")

    def stop_recording(self):
        self.recording = False
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self._save_audio()
        print("Recording stopped and saved to", self.filename)

    def _record(self):
        while self.recording and not self.stop_event.is_set():
            chunk = sd.rec(int(self.duration * self.fs), samplerate=self.fs, channels=self.channels)
            sd.wait()
            self.audio_data.append(chunk)

    def _process_chunk(self, chunk):
        threshold = 0.0001
        chunk[np.abs(chunk) < threshold] = 0
        return chunk

    def _save_audio(self):
        if not self.audio_data:
            return

        full_audio = np.concatenate(self.audio_data, axis=0)
        mean_val = float(np.mean(full_audio))
        range_val = float(np.max(full_audio) - np.min(full_audio))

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

        if self.sidecar:
            update_sidecar_audio_stats(self.sidecar, mean_val, range_val, self.filename)


def build_parser() -> argparse.ArgumentParser:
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
        help="Output WAV path (default: recording.wav or recording_<icao24>_<utc>.wav)",
    )
    parser.add_argument(
        "--icao24",
        type=str,
        default=None,
        help="24-bit Mode S / ICAO24 address (6 hex digits, optional leading ~)",
    )
    parser.add_argument(
        "--icao",
        type=str,
        default=None,
        help="Deprecated alias for --icao24",
    )
    parser.add_argument(
        "--sidecar",
        type=str,
        default=None,
        help="Optional JSON sidecar to update with audio mean/range after save",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    icao24 = resolve_recorder_icao24(args.icao24, args.icao)
    filename = args.filename
    if filename == "recording.wav" and icao24:
        filename = default_recording_filename(icao24)

    recorder = ContinuousRecorder(
        filename=filename,
        duration=args.duration,
        icao24=icao24,
        sidecar=args.sidecar,
    )
    recorder.start_recording()
    try:
        time.sleep(args.duration)
        print(f"\nStopping recording after {args.duration} seconds...")
        recorder.stop_recording()
    except KeyboardInterrupt:
        print("\nStopping recording...")
        recorder.stop_recording()


if __name__ == "__main__":
    main()
