# main.py
import pyaudio
import numpy as np
import soundfile as sf
import threading
import time
import os
from datetime import datetime
import queue
import sys

class SoundDetector:
    def __init__(self, chunk_size=1024, sample_rate=44100, threshold_db=100, 
                 pre_duration=20, post_duration=20, output_dir="recordings"):
        self.chunk_size = chunk_size
        self.sample_rate = sample_rate
        self.threshold_db = threshold_db
        self.pre_duration = pre_duration
        self.post_duration = post_duration
        self.output_dir = output_dir
        
        # Create output directory if it doesn't exist
        os.makedirs(output_dir, exist_ok=True)
        
        # Audio recording parameters
        self.audio = pyaudio.PyAudio()







        try:
            self.audio = pyaudio.PyAudio()
            # Try to find a working audio device
            self.device_index = self._find_working_device()
            if self.device_index is None:
                print("No working audio device found!")
                sys.exit(1)
                
            self.stream = self.audio.open(
                format=pyaudio.paFloat32,
                channels=1,
                rate=sample_rate,
                input=True,
                frames_per_buffer=chunk_size,
                input_device_index=self.device_index
            )
            
        except Exception as e:
            print(f"Error initializing audio: {e}")
            print("Please check your audio device configuration.")
            sys.exit(1)
        
        # Buffer for audio data
        self.audio_buffer = queue.Queue()
        self.is_recording = False
        self.recording_buffer = []
        self.recording_start_time = None
        
        # Detection parameters
        self.detection_window = int(sample_rate * 0.1)  # 100ms window for detection
        self.detection_threshold = 0.01  # Minimum amplitude to consider for detection
        
    def _find_working_device(self):
        """Find a working audio input device"""
        try:
            for i in range(self.audio.get_device_count()):
                info = self.audio.get_device_info_by_index(i)
                if info['maxInputChannels'] > 0 and info['isDefaultInput']:
                    print(f"Using default input device: {info['name']}")
                    return i
            # If no default found, try to find any input device
            for i in range(self.audio.get_device_count()):
                info = self.audio.get_device_info_by_index(i)
                if info['maxInputChannels'] > 0:
                    print(f"Using input device: {info['name']}")
                    return i
        except Exception as e:
            print(f"Error finding audio device: {e}")
        return None
    
    def audio_to_db(self, audio_data):
        """Convert audio data to decibels"""
        # Calculate RMS (Root Mean Square) of audio data
        rms = np.sqrt(np.mean(audio_data**2))
        # Convert to decibels (avoid log(0))
        if rms > 0:
            db = 20 * np.log10(rms)
        else:
            db = -100  # Very quiet
        return db
    
    def detect_sound(self, audio_data):
        """Detect if audio exceeds threshold"""
        db = self.audio_to_db(audio_data)
        return db >= self.threshold_db
    
    def start_detection(self):
        """Start continuous sound detection"""
        print("Starting sound detection...")
        print(f"Listening for sounds above {self.threshold_db}dB")
        print("Press Ctrl+C to stop")
        
        try:
            while True:
                # Read audio data


                try:
                    data = self.stream.read(self.chunk_size, exception_on_overflow=False)
                    audio_data = np.frombuffer(data, dtype=np.float32)
                except Exception as e:
                    print(f"Audio read error: {e}")
                    time.sleep(0.1)  # Brief pause before retry
                    continue
                
                # Check if sound exceeds threshold
                if self.detect_sound(audio_data):
                    # If not currently recording, start recording
                    if not self.is_recording:
                        self.start_recording()
                    # Add data to recording buffer
                    self.recording_buffer.extend(audio_data)
                else:
                    # If currently recording and sound below threshold
                    if self.is_recording:
                        # Check if we've passed the threshold for a while
                        if len(self.recording_buffer) > 0:
                            # Add data to buffer
                            self.recording_buffer.extend(audio_data)
                            # Check if we've reached post_duration
                            if len(self.recording_buffer) >= self.sample_rate * (self.pre_duration + self.post_duration):
                                self.save_recording()
                
                # Maintain buffer size
                if len(self.recording_buffer) > self.sample_rate * (self.pre_duration + self.post_duration + 5):
                    self.recording_buffer = self.recording_buffer[-self.sample_rate * (self.pre_duration + self.post_duration):]
                    
        except KeyboardInterrupt:
            print("\nStopping sound detection...")
            self.cleanup()
    
    def start_recording(self):
        """Start recording audio"""
        self.is_recording = True
        self.recording_buffer = []
        self.recording_start_time = datetime.now()
        print(f"Sound detected at {self.recording_start_time}")
    
    def save_recording(self):
        """Save the recording to file"""
        self.is_recording = False
        if len(self.recording_buffer) == 0:
            return
            
        # Get current time for filename
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{self.output_dir}/sound_{timestamp}.wav"
        
        # Save audio data
        audio_array = np.array(self.recording_buffer)

        try:
            sf.write(filename, audio_array, self.sample_rate)
            print(f"Saved recording: {filename}")
        except Exception as e:
            print(f"Error saving file {filename}: {e}")
        


        # Clear buffer
        self.recording_buffer = []

    def cleanup(self):
        """Clean up audio resources"""



        try:
            self.stream.stop_stream()
            self.stream.close()
        except:
            pass
        try:
            self.audio.terminate()
        except:
            pass

if __name__ == "__main__":
    detector = SoundDetector()
    detector.start_detection()