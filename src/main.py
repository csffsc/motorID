#src/main.py
import sounddevice as sd
import wave
import numpy as np
import threading
import time
from datetime import datetime
import argparse
import os
import subprocess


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
        
        # Check for available audio devices





        # Check for available audio devices with better error handling
        self.audio_device_available = self._check_audio_devices_safely()
        

    def _check_audio_devices_safely(self):
        """


        Safely check for audio devices with comprehensive error handling
        """
        try:
            # Try to query devices without triggering full initialization
            devices = sd.query_devices()
            input_devices = [d for d in devices if d['max_input_channels'] > 0]
            
            if not input_devices:
                print("No input audio devices found")
                return False
            











            # Try to set a default device without causing errors
            try:
                # Just check if we can access the default device
                default_input = sd.default.device[0] if sd.default.device[0] is not None else None
                if default_input is not None and default_input < len(devices):
                    print(f"Default input device available: {devices[default_input]['name']}")
                else:



                    # Try to set a device explicitly
                    first_input = next((i for i, d in enumerate(devices) if d['max_input_channels'] > 0), None)
                    if first_input is not None:
                        sd.default.device = (first_input, sd.default.device[1] if sd.default.device[1] is not None else 0)
                        print(f"Set first available input device: {devices[first_input]['name']}")
            except Exception:
                # If we can't set the device, that's okay - we'll try to record anyway
                pass
                
            return True
                    
        except Exception as e:
            print(f"Warning: Audio device check failed: {e}")


            print("Attempting to continue with recording...")
            # Even if we can't check devices, try to proceed
            return True
    
    def start_recording(self):
        """
        Start continuous recording in a separate thread
        This method runs recording in background to allow interruption
        """
        if not self.audio_device_available:


            print("Audio device not available, but attempting to record anyway...")
            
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




        while self.recording and not self.stop_event.is_set():
            try:

                # Record a chunk of audio with error handling
                chunk = sd.rec(int(self.duration * self.fs), samplerate=self.fs, channels=self.channels)
                sd.wait()  # Wait for recording to complete
                self.audio_data.append(chunk)
            except Exception as e:


                print(f"Recording error (continuing): {e}")
                # Continue recording even if one chunk fails
                # Add a small delay to prevent spamming errors
                time.sleep(0.1)
                continue
            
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
        Save all recorded chunks to a WAV file, then convert to FLAC
        This method combines all audio chunks and saves them with metadata in filename
        """
        if not self.audio_data:
            print("No audio data to save")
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
        
        # Save as WAV first (more reliable)
        wav_filename = f"{base_name}{icao_part}_{start_str}_to_{end_str}_mean_{mean_str}_range_{range_str}.wav"
        self.filename = wav_filename
        
        # Handle potential NaN or infinite values
        full_audio = np.nan_to_num(full_audio, nan=0.0, posinf=0.0, neginf=0.0)
        
        # Normalize audio to [-1, 1] range
        max_val = np.max(np.abs(full_audio))
        if max_val > 0:
            normalized_audio = full_audio / max_val
        else:
            normalized_audio = full_audio
            
        # Save as WAV file
        try:

            # Convert to 32-bit int for WAV format
            scaled_audio = (normalized_audio * 2147483647).astype(np.int32)
            with wave.open(self.filename, 'w') as wf:
                wf.setnchannels(self.channels)

                wf.setsampwidth(4)  # 32-bit
                wf.setframerate(self.fs)
                wf.writeframes(scaled_audio.tobytes())
            print(f"Audio saved successfully to {self.filename}")
            

            # Convert WAV to FLAC if flac command is available
            flac_filename = self.filename.replace('.wav', '.flac')
            try:
                subprocess.run(['flac', '--best', '--verify', self.filename], check=True, capture_output=True)

                # Rename to match our naming convention
                os.rename(self.filename.replace('.wav', '.flac'), flac_filename)
                print(f"Converted to FLAC: {flac_filename}")

                # Remove the original WAV file
                os.remove(self.filename)
                self.filename = flac_filename
            except (subprocess.CalledProcessError, FileNotFoundError):
                print("FLAC conversion failed. Keeping WAV file.")


                
        except Exception as e:
            print(f"Error saving audio: {e}")


def main():
    """
    Main function to parse command line arguments and run the recorder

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
            raise ValueError("ICAO code must be alphanumeric and no more than 10 characters")
    
    # Create recorder instance
    recorder = ContinuousRecorder(filename=args.filename, duration=args.duration, icao=args.icao)
    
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

    """
    main()