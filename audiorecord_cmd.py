import os
import sounddevice as sd
import wave
import numpy as np
import threading
import time
from datetime import datetime
import argparse
import sys

from audio_device import (
    PREFERRED_SAMPLERATE,
    USB_FALLBACK_SAMPLERATE,
    coerce_default_input_index,
    device_spec_from_cli_and_env,
    resolve_input_device_index,
    resolve_samplerate,
)
from catalog import recording_directory

CHUNK_SECONDS = 1.0


class ContinuousRecorder:
    def __init__(
        self,
        filename="recording.wav",
        duration=5,
        fs=32000,
        channels=1,
        icao=None,
        device=None,
        chunk_seconds=CHUNK_SECONDS,
    ):
        """
        Initialize the ContinuousRecorder
        
        Args:
            filename (str): Output filename for the recording
            duration (int): Total seconds to record before the safety cap
            fs (int): Sampling frequency in Hz
            channels (int): Number of audio channels
            icao (str): ICAO 4-character code for the recording
            device: PortAudio input device index, or None for the host default
            chunk_seconds (float): Length of each capture. Short chunks let SIGINT save within about a second.
        """
        self.filename = str(filename)
        self.duration = duration
        self.chunk_seconds = chunk_seconds
        self.fs = fs
        self.channels = channels
        self.icao = icao
        self.device = device
        self.recording = False
        self.audio_data = []
        self.thread = None
        self.stop_event = threading.Event()
        self.start_time = None
        self._finalized = False
        
    def start_recording(self):
        """
        Start continuous recording in a separate thread
        This method runs recording in background to allow interruption
        """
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
        if self._finalized:
            return
        self._finalized = True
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
        recorded = 0.0
        while self.recording and not self.stop_event.is_set():
            remaining = self.duration - recorded
            if remaining <= 0:
                break
            this = min(self.chunk_seconds, remaining)
            frames = int(round(this * self.fs))
            if frames <= 0:
                break
            # Short chunks so a stop can finish the current capture and save.
            rec_kwargs = {
                "samplerate": self.fs,
                "channels": self.channels,
            }
            if self.device is not None:
                rec_kwargs["device"] = self.device
            chunk = sd.rec(frames, **rec_kwargs)
            sd.wait()
            self.audio_data.append(chunk)
            recorded += frames / self.fs
            
    def _process_chunk(self, chunk):
        """
        Process audio chunk for noise reduction
        Applies a simple noise gate to remove low-amplitude noise
        
        Args:
            chunk (numpy.ndarray): Audio chunk to process
            
        Returns:
            numpy.ndarray: Processed audio chunk
        """
        # Simple noise gate threshold for 80dB S/N ratio
        threshold = 0.0001  # Adjust based on your noise floor
        chunk[np.abs(chunk) < threshold] = 0
        return chunk
        
    def _save_audio(self):
        """
        Save all recorded chunks to a WAV file
        This method combines all audio chunks and saves them with metadata in filename
        """
        if not self.audio_data:
            return
            
        # Concatenate all chunks
        full_audio = np.concatenate(self.audio_data, axis=0)
        
        # Add datetime range to filename
        end_time = datetime.now()
        start_str = self.start_time.strftime("%Y%m%d_%H%M%S")
        end_str = end_time.strftime("%Y%m%d_%H%M%S")
        base_name, ext = self.filename.rsplit('.', 1)
        
        # Calculate mean and range of audio data
        mean_val = np.mean(full_audio)
        range_val = np.max(full_audio) - np.min(full_audio)
        
        # Format mean and range to fixed precision
        mean_str = f"{mean_val:.3f}"
        range_str = f"{range_val:.3f}"
        
        # Add ICAO code to filename if provided
        icao_part = ""
        if self.icao is not None and self.icao != "":
            icao_part = f"_{self.icao}"
        
        self.filename = f"{base_name}{icao_part}_{start_str}_to_{end_str}_mean_{mean_str}_range_{range_str}.{ext}"
        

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


def _input_rate_supported(device, samplerate, channels=1):
    try:
        sd.check_input_settings(
            device=device,
            channels=channels,
            samplerate=samplerate,
        )
        return True
    except (ValueError, TypeError, sd.PortAudioError):
        return False


def _default_input_index():
    return coerce_default_input_index(sd.default.device)


def _device_default_samplerate(devices, index):
    lookup = index
    if lookup is None:
        lookup = _default_input_index()
    if lookup is None or lookup < 0 or lookup >= len(devices):
        return None
    rate = devices[lookup].get("default_samplerate")
    if not rate:
        return None
    return int(rate)


def main():
    """
    Main function to parse command line arguments and run the recorder
    This function handles the command line interface for the audio recorder
    """
    parser = argparse.ArgumentParser(description='Record audio for a specified duration')
    parser.add_argument('--duration', type=int, default=5, help='Duration to record in seconds (default: 5)')
    parser.add_argument('--filename', type=str, default='recording.wav', help='Output filename (default: recording.wav)')
    parser.add_argument('--icao', type=str, default=None, help='ICAO 4-character code (max 10 alphanumeric characters)')
    parser.add_argument(
        '--device',
        type=str,
        default=None,
        help='Capture device index or name substring (default: MOTORID_AUDIO_DEVICE, else USB if present)',
    )
    
    args = parser.parse_args()
    
    # Validate ICAO code
    if args.icao is not None:
        if not args.icao:
            args.icao = None
        elif not args.icao.isalnum() or len(args.icao) > 10:
            raise ValueError("ICAO code must be alphanumeric and no more than 10 characters")

    spec = device_spec_from_cli_and_env(args.device)
    devices = list(sd.query_devices())
    try:
        index = resolve_input_device_index(spec, devices)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        print(sd.query_devices(), file=sys.stderr)
        raise SystemExit(2) from exc

    fs = resolve_samplerate(
        preferred=PREFERRED_SAMPLERATE,
        fallback=USB_FALLBACK_SAMPLERATE,
        device_default=_device_default_samplerate(devices, index),
        is_supported=lambda rate: _input_rate_supported(index, rate),
    )
    if index is None:
        device_name = "PortAudio default"
        device_label = "default"
    else:
        device_name = devices[index].get("name") or f"device {index}"
        device_label = str(index)
    print(f"Using input device {device_label} ({device_name}) at {fs} Hz")

    filename = args.filename
    if not os.path.isabs(filename):
        filename = os.path.join(recording_directory(), filename)

    # Create recorder instance
    recorder = ContinuousRecorder(
        filename=filename,
        duration=args.duration,
        fs=fs,
        icao=args.icao,
        device=index,
    )
    
    # Start recording
    recorder.start_recording()

    try:
        deadline = time.monotonic() + args.duration
        while time.monotonic() < deadline:
            time.sleep(min(0.25, deadline - time.monotonic()))
        print(f"\nStopping recording after {args.duration} seconds...")
    except KeyboardInterrupt:
        print("\nStopping recording...")
    recorder.stop_recording()

if __name__ == "__main__":
    """
    Entry point of the script
    This runs the main function when the script is executed directly
    """
    main()