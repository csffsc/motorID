from __future__ import annotations

import argparse
import os
import re
import threading
import time
import wave
from datetime import datetime
from typing import Optional

try:
    import numpy as np
    import sounddevice as sd
except ImportError:
    np = None
    sd = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RECORDINGS_DIR = os.path.join(SCRIPT_DIR, "recordings")
DURATION_MIN = 1
DURATION_MAX = 120
ICAO_RE = re.compile(r"^~?([0-9A-Fa-f]{6})$")


def parse_icao(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    match = ICAO_RE.fullmatch(str(raw).strip())
    if match is None:
        return None
    return match.group(1).upper()


def validate_duration(value: object) -> int:
    try:
        duration = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("duration must be an integer") from exc
    if duration < DURATION_MIN or duration > DURATION_MAX:
        raise argparse.ArgumentTypeError(
            f"duration must be between {DURATION_MIN} and {DURATION_MAX} seconds"
        )
    return duration


def validate_icao(value: str) -> str:
    parsed = parse_icao(value)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "ICAO must be 6 hex digits with optional leading ~"
        )
    return parsed


def _path_has_parent(raw: str) -> bool:
    for part in raw.replace("\\", "/").split("/"):
        if part == "..":
            return True
    return False


def resolve_recording_path(filename: str, recordings_dir: str = RECORDINGS_DIR) -> str:
    raw = str(filename).strip()
    if not raw:
        raise ValueError("filename must be a .wav basename under recordings/")
    if os.path.isabs(raw) or raw.startswith("~"):
        raise ValueError("filename must be a name under recordings/, not an absolute path")
    if _path_has_parent(raw):
        raise ValueError("filename must not contain ..")
    if os.path.dirname(raw):
        raise ValueError("filename must be a basename under recordings/")
    base = os.path.basename(raw)
    stem, ext = os.path.splitext(base)
    if not stem or stem in (".", "..") or ext.lower() != ".wav":
        raise ValueError("filename must be a .wav basename")
    os.makedirs(recordings_dir, exist_ok=True)
    recordings_real = os.path.realpath(recordings_dir)
    candidate = os.path.realpath(os.path.join(recordings_dir, base))
    try:
        common = os.path.commonpath([recordings_real, candidate])
    except ValueError as exc:
        raise ValueError("filename must resolve under recordings/") from exc
    if common != recordings_real:
        raise ValueError("filename must resolve under recordings/")
    return candidate


def build_wav_filename(
    base_path: str,
    icao: Optional[str],
    start_str: str,
    end_str: str,
    mean_str: str,
    range_str: str,
) -> str:
    directory = os.path.dirname(os.path.abspath(base_path))
    stem, ext = os.path.splitext(os.path.basename(base_path))
    if not stem or stem in (".", ".."):
        stem = "recording"
    if ext.lower() != ".wav":
        ext = ".wav"
    icao_part = ""
    parsed = parse_icao(icao) if icao else None
    if parsed:
        icao_part = f"_{parsed}"
    name = f"{stem}{icao_part}_{start_str}_to_{end_str}_mean_{mean_str}_range_{range_str}{ext}"
    if os.path.dirname(name) or _path_has_parent(name):
        raise ValueError("refusing to build a WAV path outside recordings/")
    candidate = os.path.realpath(os.path.join(directory, name))
    recordings_real = os.path.realpath(directory)
    try:
        common = os.path.commonpath([recordings_real, candidate])
    except ValueError as exc:
        raise ValueError("WAV path must resolve under recordings/") from exc
    if common != recordings_real:
        raise ValueError("WAV path must resolve under recordings/")
    return candidate


class ContinuousRecorder:
    def __init__(self, filename="recording.wav", duration=5, fs=32000, channels=1, icao=None):
        """
        Initialize the ContinuousRecorder
        
        Args:
            filename (str): Output filename for the recording
            duration (int): Duration to record in seconds for each chunk
            fs (int): Sampling frequency in Hz
            channels (int): Number of audio channels
            icao (str): ICAO 24-bit hex address for the recording
        """
        self.filename = str(filename)
        self.duration = duration
        self.fs = fs
        self.channels = channels
        self.icao = parse_icao(icao) if icao else None
        self.recording = False
        self.audio_data = []
        self.thread = None
        self.stop_event = threading.Event()
        self.start_time = None
        
    def start_recording(self):
        """
        Start continuous recording in a separate thread
        This method runs recording in background to allow interruption
        """
        if sd is None or np is None:
            raise RuntimeError("sounddevice/numpy are required to record audio")
        self.recording = True
        self.stop_event.clear()
        self.start_time = datetime.now()
        self.thread = threading.Thread(target=self._record)
        self.thread.daemon = True
        self.thread.start()
        print("Recording started... Press Ctrl+C or call stop_recording() to stop")
        
    def stop_recording(self):
        """
        Stop recording and save the audio to file
        This method stops the recording thread and saves the combined audio
        """
        self.recording = False
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self._save_audio()
        print("Recording stopped and saved to", self.filename)
        
    def _record(self):
        """
        Internal method to record audio chunks
        This method records audio in chunks and stores them in memory
        """
        if sd is None:
            return
        while self.recording and not self.stop_event.is_set():
            # Record a chunk of audio
            chunk = sd.rec(int(self.duration * self.fs), samplerate=self.fs, channels=self.channels)
            sd.wait()  # Wait for recording to complete
            self.audio_data.append(chunk)
            
    def _process_chunk(self, chunk):
        """
        Process audio chunk for noise reduction
        Applies a simple noise gate to remove low-amplitude noise
        
        Args:
            chunk (numpy.ndarray): Audio chunk to process
            
        Returns:
            numpy.ndarray: Processed audio chunk
        """
        if np is None:
            return chunk
        # Simple noise gate threshold for 80dB S/N ratio
        threshold = 0.0001  # Adjust based on your noise floor
        chunk[np.abs(chunk) < threshold] = 0
        return chunk
        
    def _save_audio(self):
        """
        Save all recorded chunks to a WAV file
        This method combines all audio chunks and saves them with metadata in filename
        """
        if np is None or not self.audio_data:
            return
            
        # Concatenate all chunks
        full_audio = np.concatenate(self.audio_data, axis=0)
        
        # Add datetime range to filename
        end_time = datetime.now()
        start_str = self.start_time.strftime("%Y%m%d_%H%M%S")
        end_str = end_time.strftime("%Y%m%d_%H%M%S")
        
        # Calculate mean and range of audio data
        mean_val = np.mean(full_audio)
        range_val = np.max(full_audio) - np.min(full_audio)
        
        # Format mean and range to fixed precision
        mean_str = f"{mean_val:.3f}"
        range_str = f"{range_val:.3f}"
        
        self.filename = build_wav_filename(
            self.filename, self.icao, start_str, end_str, mean_str, range_str
        )

        # Handle potential NaN or infinite values
        # Replace NaN with 0 and clip infinite values
        full_audio = np.nan_to_num(full_audio, nan=0.0, posinf=0.0, neginf=0.0)
        
        # Normalize audio to [-1, 1] range
        # Find the maximum absolute value to normalize
        max_val = np.max(np.abs(full_audio))
        if max_val > 0:
            normalized_audio = full_audio / max_val
        else:
            normalized_audio = full_audio
            
        # Scale to 32-bit range [-2147483648, 2147483647]
        scaled_audio = (normalized_audio * 2147483647).astype(np.int32)
        
        # Save to WAV file
        with wave.open(self.filename, 'w') as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(4)  # 32-bit audio
            wf.setframerate(self.fs)
            wf.writeframes(scaled_audio.tobytes())

def main():
    """
    Main function to parse command line arguments and run the recorder
    This function handles the command line interface for the audio recorder
    """
    parser = argparse.ArgumentParser(description='Record audio for a specified duration')
    parser.add_argument(
        '--duration',
        type=validate_duration,
        default=5,
        help=f'Duration to record in seconds ({DURATION_MIN}-{DURATION_MAX}, default: 5)',
    )
    parser.add_argument(
        '--filename',
        type=str,
        default='recording.wav',
        help='Output .wav basename under recordings/ (default: recording.wav)',
    )
    parser.add_argument(
        '--icao',
        type=validate_icao,
        default=None,
        help='ICAO 24-bit hex address (6 hex digits, optional leading ~)',
    )
    
    args = parser.parse_args()
    try:
        filename = resolve_recording_path(args.filename)
    except ValueError as exc:
        parser.error(str(exc))
    
    # Create recorder instance
    recorder = ContinuousRecorder(filename=filename, duration=args.duration, icao=args.icao)
    
    # Start recording
    recorder.start_recording()
    
    try:
        # Wait for the specified duration
        time.sleep(args.duration)
        print(f"\nStopping recording after {args.duration} seconds...")
        recorder.stop_recording()
    except KeyboardInterrupt:
        print("\nStopping recording...")
        recorder.stop_recording()

if __name__ == "__main__":
    """
    Entry point of the script
    This runs the main function when the script is executed directly
    """
    main()
