import sounddevice as sd
import wave
import numpy as np
import threading
from datetime import datetime
import argparse

class ContinuousRecorder:
    def __init__(self, filename="recording.wav", duration=5, fs=32000, channels=1, icao=None):
        """
        Initialize the ContinuousRecorder
        
        Args:
            filename (str): Output filename for the recording
            duration (int): Duration to record in seconds for each chunk
            fs (int): Sampling frequency in Hz
            channels (int): Number of audio channels
            icao (str): ICAO 4-character code for the recording
        """
        self.filename = str(filename)
        self.duration = duration
        self.fs = fs
        self.channels = channels
        self.icao = icao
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
        """Record up to `duration` seconds into memory via one continuous stream.

        A single input stream (no inter-chunk gaps) fills `frames` from its
        callback until `duration` frames have arrived or a stop is requested.
        Stopping on the received frame count keeps the saved WAV length exact,
        and an early stop keeps the audio captured so far instead of discarding
        the whole recording.
        """
        frames = []
        target = int(self.duration * self.fs)
        captured = 0

        def callback(indata, frame_count, time_info, status):
            nonlocal captured
            frames.append(indata.copy())
            captured += frame_count
            if captured >= target:
                raise sd.CallbackStop

        with sd.InputStream(samplerate=self.fs, channels=self.channels,
                            callback=callback):
            while captured < target and not self.stop_event.is_set():
                self.stop_event.wait(0.1)

        if frames:
            self.audio_data.append(np.concatenate(frames, axis=0)[:target])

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
            
        # Scale to 32-bit range [-2147483648, 2147483647].
        # Use float64: in float32, 2147483647 rounds up to 2147483648, so a peak
        # sample of +1.0 overflows int32 (wrapping to -2147483648). Clip guards
        # both endpoints before the cast.
        scaled_audio = np.clip(
            normalized_audio.astype(np.float64) * 2147483647.0,
            -2147483648.0,
            2147483647.0,
        ).astype(np.int32)
        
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
    parser.add_argument('--duration', type=int, default=5, help='Duration to record in seconds (default: 5)')
    parser.add_argument('--filename', type=str, default='recording.wav', help='Output filename (default: recording.wav)')
    parser.add_argument('--icao', type=str, default=None, help='ICAO 4-character code (max 10 alphanumeric characters)')
    
    args = parser.parse_args()
    
    # Validate ICAO code
    if args.icao is not None:
        if not args.icao:
            args.icao = None
        elif not args.icao.isalnum() or len(args.icao) > 10:
            parser.error("--icao must be alphanumeric and no more than 10 characters")
    
    # Create recorder instance
    recorder = ContinuousRecorder(filename=args.filename, duration=args.duration, icao=args.icao)
    
    # Start recording
    recorder.start_recording()
    
    try:
        # Let the capture thread run to its full duration; poll so a Ctrl+C is
        # handled promptly instead of blocking in an uninterruptible join.
        while recorder.thread is not None and recorder.thread.is_alive():
            recorder.thread.join(0.2)
        print(f"\nFinished recording after {args.duration} seconds...")
        recorder.stop_recording()
    except KeyboardInterrupt:
        print("\nStopping recording early...")
        recorder.stop_recording()

if __name__ == "__main__":
    """
    Entry point of the script
    This runs the main function when the script is executed directly
    """
    main()