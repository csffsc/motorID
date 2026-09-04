import sounddevice as sd
import wave
import numpy as np
import threading
import time
from datetime import datetime

class ContinuousRecorder:
    def __init__(self, filename="recording.wav", duration=5, fs=44100, channels=1):
        self.filename = filename
        self.duration = duration
        self.fs = fs
        self.channels = channels
        self.recording = False
        self.audio_data = []
        self.thread = None
        self.stop_event = threading.Event()
        self.start_time = None
        
    def start_recording(self):
        """Start continuous recording in a separate thread"""
        self.recording = True
        self.stop_event.clear()
        self.start_time = datetime.now()
        self.thread = threading.Thread(target=self._record)
        self.thread.daemon = True
        self.thread.start()
        print("Recording started... Press Ctrl+C or call stop_recording() to stop")
        
    def stop_recording(self):
        """Stop recording and save the audio to file"""
        self.recording = False
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self._save_audio()
        print("Recording stopped and saved to", self.filename)
        
    def _record(self):
        """Internal method to record audio chunks"""
        while self.recording and not self.stop_event.is_set():
            # Record a chunk of audio
            chunk = sd.rec(int(self.duration * self.fs), samplerate=self.fs, channels=self.channels)
            sd.wait()  # Wait for recording to complete
            self.audio_data.append(chunk)
            
    def _save_audio(self):
        """Save all recorded chunks to a WAV file"""
        if not self.audio_data:
            return
            
        # Concatenate all chunks
        full_audio = np.concatenate(self.audio_data, axis=0)
        
        # Add datetime range to filename
        end_time = datetime.now()
        start_str = self.start_time.strftime("%Y%m%d_%H%M%S")
        end_str = end_time.strftime("%Y%m%d_%H%M%S")
        base_name, ext = self.filename.rsplit('.', 1)
        self.filename = f"{base_name}_{start_str}_to_{end_str}.{ext}"
        
        # Save to WAV file using 32-bit integers
        with wave.open(self.filename, 'w') as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(4)  # 32-bit audio
            wf.setframerate(self.fs)
            # Convert to 32-bit integers
            wf.writeframes(full_audio.astype(np.int32).tobytes())

# Example usage
if __name__ == "__main__":
    # Create recorder instance
    recorder = ContinuousRecorder(filename="continuous_recording.wav")
    
    # Start recording
    recorder.start_recording()
    
    try:
        # Keep recording until manually stopped
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping recording...")
        recorder.stop_recording()
