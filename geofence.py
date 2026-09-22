#!/usr/bin/env python3
# dump10902/dump1090
# ./dump1090 --interactive --net
import math
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime

from audio_device import device_spec_from_cli_and_env

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUDIORECORD_CMD = os.path.join(SCRIPT_DIR, "audiorecord_cmd.py")


def _default_dump1090_host() -> str:
    if sys.platform == "darwin":
        return "sdrpi"
    return "localhost"


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


DUMP1090_HOST = os.environ.get("DUMP1090_HOST", _default_dump1090_host())
DUMP1090_PORT = int(os.environ.get("DUMP1090_PORT", "30003"))
# Linux field box has the stick and mic. macOS is for watching the stream.
RECORD_AUDIO = _env_flag("MOTORID_RECORD", default=sys.platform != "darwin")

#42.518000, -71.108000
FENCE_CENTER_LAT = 42.52862
FENCE_CENTER_LON = -71.34803
FENCE_RADIUS_KM = 4.0
ALTITUDE_BREACH_FT = 10000
WAV_RECORDING_SECONDS = 90

# Global flag to track if audio recording is in progress
audio_in_progress = False
audio_lock = threading.Lock()


def audio_device_arg(environ=None):
    """MOTORID_AUDIO_DEVICE: index or name substring. Blank/unset means auto."""
    if environ is None:
        environ = os.environ
    return device_spec_from_cli_and_env(None, environ)


def build_audiorecord_cmd(icao, duration=WAV_RECORDING_SECONDS, device=None):
    cmd = [
        sys.executable,
        AUDIORECORD_CMD,
        "--duration",
        str(duration),
        "--icao",
        str(icao),
    ]
    if device is not None and str(device).strip() != "":
        cmd.extend(["--device", str(device)])
    return cmd

def haversine_distance(lat1, lon1, lat2, lon2):
    """Calculate distance between two points in kilometers"""
    R = 6371
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    return R * c

def is_in_geofence(lat, lon):
    distance = haversine_distance(FENCE_CENTER_LAT, FENCE_CENTER_LON, lat, lon)
    return distance <= FENCE_RADIUS_KM

def trigger_action(icao, flight, lat, lon, altitude):
    print(f"🚨 GEOFENCE BREACH DETECTED!")
    print(f"   ICAO: {icao}, Flight: {flight}")
    print(f"   Position: {lat:.4f}, {lon:.4f}, Altitude: {altitude}ft")
    if not RECORD_AUDIO:
        print("   Skipping audio (MOTORID_RECORD is off; typical on macOS).")
        return
    print("   Initiating audio recording...")
    
    # Run audiorecord_cmd.py in a separate thread with sequential execution
    def run_audio_recording():
        global audio_in_progress
        
        # Wait until no audio is currently in progress
        while True:
            with audio_lock:
                if not audio_in_progress:
                    audio_in_progress = True
                    print("   Audio recording started - acquiring lock")
                    break
            time.sleep(0.1)  # Brief pause before checking again
        
        try:
            print(f"   Recording Audio, duration of: {WAV_RECORDING_SECONDS}")
            result = subprocess.run(
                build_audiorecord_cmd(
                    icao,
                    WAV_RECORDING_SECONDS,
                    audio_device_arg(),
                ),
                check=True,
                capture_output=True,
                text=True,
            )
            
            print("   Audio recording completed successfully")
            print(f"   Return code: {result.returncode}")
            if result.stdout:
                print(f"   STDOUT: {result.stdout}")
            if result.stderr:
                print(f"   STDERR: {result.stderr}")
                
        except subprocess.CalledProcessError as e:
            print(f"   ERROR: subprocess failed with return code {e.returncode}")
            if e.stdout:
                print(f"   STDOUT: {e.stdout}")
            print(f"   Error output: {e.stderr}")
        except FileNotFoundError:
            print("   ERROR: audiorecord_cmd.py not found at specified path")
            print("   Please verify the path to audiorecord_cmd.py")
        except Exception as e:
            print(f"   ERROR: Unexpected error occurred: {e}")
        finally:
            # Mark audio recording as complete
            with audio_lock:
                audio_in_progress = False
                print("   Audio recording finished - releasing lock")
    
    # Start audio recording in background thread
    audio_thread = threading.Thread(target=run_audio_recording)
    audio_thread.daemon = True  # Dies when main thread dies
    audio_thread.start()
    print("   Audio recording thread started")

def monitor_network():
    tracked_aircraft = {}
    
    # Start dump1090 with network support
    print("Starting dump1090/readsb monitoring...")
    print(f"Connecting to {DUMP1090_HOST}:{DUMP1090_PORT}")
    print(f"Fence: {FENCE_RADIUS_KM} km, ≤ {ALTITUDE_BREACH_FT} ft")
    print(f"Audio recording: {'on' if RECORD_AUDIO else 'off'}")
    device = audio_device_arg()
    if device:
        print(f"Audio device: {device} (MOTORID_AUDIO_DEVICE)")
    else:
        print("Audio device: auto (prefer USB capture)")
    print()
    
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.connect((DUMP1090_HOST, DUMP1090_PORT))
    
    buffer = ""
    try:
        while True:
            data = sock.recv(1024).decode('utf-8', errors='ignore')
            if not data:
                break
            buffer += data
            
            while '\n' in buffer:
                line, buffer = buffer.split('\n', 1)
                line = line.strip()
                
                if not line:
                    continue
                    
                # Parse SBS1 format: MSG,3,,,ICAO,,,,,,,ALT,,,LAT,LON,...
                parts = line.split(',')
                if len(parts) > 14 and parts[0] == 'MSG' and parts[1] == '3':
                    icao = parts[4]
                    flight = parts[10].strip() or "N/A"
                    altitude = int(parts[11]) if parts[11] else 0
                    
                    try:
                        lat = float(parts[14])
                        lon = float(parts[15])
                        
                        # Add timestamp to all output
                        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        
                        # Print all aircraft data with timestamp
                        print(f"[{timestamp}] ICAO: {icao}, Flight: {flight}, Alt: {altitude}ft, Lat: {lat:.4f}, Lon: {lon:.4f}, Distance: {haversine_distance(lat, lon, FENCE_CENTER_LAT, FENCE_CENTER_LON):.2f}km")
                        
                        # Check if aircraft is in geofence and at or below altitude threshold
                        in_geofence = is_in_geofence(lat, lon)
                        at_or_below_altitude = altitude <= ALTITUDE_BREACH_FT
                        
                        # Check if aircraft is in breach conditions
                        is_breach = in_geofence and at_or_below_altitude
                        
                        # Check if aircraft has entered geofence at or below altitude threshold
                        if is_breach:
                            if icao not in tracked_aircraft:
                                trigger_action(icao, flight, lat, lon, altitude)
                                print(f"[{timestamp}] Action triggered for {icao}, {flight}")
                                tracked_aircraft[icao] = True
                        else:
                            # Remove aircraft from tracked list if it leaves geofence or exceeds altitude
                            tracked_aircraft.pop(icao, None)
                    except (ValueError, IndexError):
                        pass
                        
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
    except Exception as e:
        print(f"Error in monitoring: {e}")
    finally:
        sock.close()

if __name__ == "__main__":
    monitor_network()