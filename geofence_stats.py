#!/usr/bin/env python3
# /home/tallpines/Code/dump10902/dump1090
# ./dump1090 --interactive --net
import socket
import math
import subprocess
import threading
import time
from datetime import datetime
from collections import defaultdict
import os

DUMP1090_HOST = "localhost"
DUMP1090_PORT = 30003  # SBS1 format port

#42.518000, -71.108000
FENCE_CENTER_LAT = 42.52862
FENCE_CENTER_LON = -71.34803
FENCE_RADIUS_KM = 8.8
ALTITUDE_BREACH_FT = 7500
WAV_RECORDING_SECONDS = 120

# Global flag to track if audio recording is in progress
audio_in_progress = False
audio_lock = threading.Lock()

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


def calculate_flight_summary(aircraft_data):
    """Calculate flight summary between first and last packet update"""
    if len(aircraft_data) < 2:
        return None
        
    # Try to sort by timestamp, but fall back to index sorting if needed
    try:
        # Check if timestamp field exists and is valid
        if 'timestamp' in aircraft_data[0] and aircraft_data[0]['timestamp']:
            aircraft_data.sort(key=lambda x: float(x['timestamp']) if x['timestamp'] and x['timestamp'] != '' else 0)
        else:
            # If no timestamp, sort by index or other criteria
            pass
    except (ValueError, TypeError, KeyError):
        # If we can't sort by timestamp, continue without sorting
        pass
    
    # Calculate duration using the actual time difference between first and last packets
    # If no valid timestamps, use packet count as approximation
    duration = 0
    try:
        #print(aircraft_data[0])
        if 'timestamp' in aircraft_data[0] and aircraft_data[0]['timestamp']:
            start_time = float(aircraft_data[0]['timestamp'])

            end_time = float(aircraft_data[-1]['timestamp'])

            duration = end_time - start_time
        else:
            # Estimate duration based on packet count and assuming 1 packet per second
            duration = len(aircraft_data) - 1
    except (ValueError, TypeError, KeyError):
        # If we still can't calculate duration, set it to 0
        duration = 0
    
    # Calculate altitude change
    try:
        start_alt = float(aircraft_data[0]['altitude']) if aircraft_data[0]['altitude'] and aircraft_data[0]['altitude'] != '' else 0
        end_alt = float(aircraft_data[-1]['altitude']) if aircraft_data[-1]['altitude'] and aircraft_data[-1]['altitude'] != '' else 0
        altitude_change = end_alt - start_alt
    except (ValueError, TypeError, KeyError):
        altitude_change = 0
    
    # Calculate distance traveled
    total_distance = 0
    for i in range(len(aircraft_data) - 1):
        try:
            lat1 = float(aircraft_data[i]['lat']) if aircraft_data[i]['lat'] and aircraft_data[i]['lat'] != '' else 0
            lon1 = float(aircraft_data[i]['lon']) if aircraft_data[i]['lon'] and aircraft_data[i]['lon'] != '' else 0
            lat2 = float(aircraft_data[i+1]['lat']) if aircraft_data[i+1]['lat'] and aircraft_data[i+1]['lat'] != '' else 0
            lon2 = float(aircraft_data[i+1]['lon']) if aircraft_data[i+1]['lon'] and aircraft_data[i+1]['lon'] != '' else 0
            
            if lat1 != 0 and lon1 != 0 and lat2 != 0 and lon2 != 0:
                distance = haversine_distance(lat1, lon1, lat2, lon2)
                total_distance += distance
        except (ValueError, TypeError, KeyError):
            # Skip invalid distance calculations
            continue
    
    return {
        'duration': duration,
        'altitude_change': altitude_change,
        'distance_traveled': total_distance
    }

def trigger_action(icao, flight, lat, lon, altitude, summary=None):
    print(f"🚨 GEOFENCE BREACH DETECTED!")
    print(f"   ICAO: {icao}, Flight: {flight}")
    print(f"   Position: {lat:.4f}, {lon:.4f}, Altitude: {altitude}ft")
    
    if summary:
        print(f"   Flight Summary:")
        print(f"     Duration: {summary['duration']:.2f} seconds")
        print(f"     Altitude Change: {summary['altitude_change']:.2f} ft")
        print(f"     Distance Traveled: {summary['distance_traveled']:.2f} km")
    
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
            print(f"   Executing: /home/tallpines/Code/motorID/.venv/bin/python main.py --duration {WAV_RECORDING_SECONDS}")
            result = subprocess.run([
                "/home/tallpines/Code/motorID/.venv/bin/python", 
                "audiorecord_cmd.py", 
                "--duration", str(WAV_RECORDING_SECONDS),
                "--icao", str(icao)
            ], check=True, capture_output=True, text=True)


            # Get wav_file from subprocess output
            wav_file = result.stdout.strip()
            
            # Convert WAV to FLAC
            flac_file = wav_file.replace('.wav', '.flac')
            subprocess.run([
                "ffmpeg", "-i", wav_file,
                "-ar", "32000",
                "-ac", "1",
                "-compression_level", "8",
                flac_file
            ], check=True, capture_output=True)

            print("   Audio recording completed successfully")
            print(f"   Return code: {result.returncode}")
            if result.stdout:
                print(f"   STDOUT: {result.stdout}")
            if result.stderr:
                print(f"   STDERR: {result.stderr}")
                
        except subprocess.CalledProcessError as e:
            print(f"   ERROR: subprocess failed with return code {e.returncode}")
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
    aircraft_data = defaultdict(list)  # Store all data for each aircraft
    last_summary_time = time.time()
    
    # Start dump1090 with network support
    print("Starting dump1090 monitoring...")
    print(f"Monitoring port {DUMP1090_PORT} for geofence breaches...\n")
    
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
                                    
                # Parse SBS1 format: MSG,3,,,ICAO,,,XXXXXX,ALT,,,LAT,LON,...
                parts = line.split(',')



                
                if len(parts) > 14 and parts[0] == 'MSG' and parts[1] == '3':
                    icao = parts[4]
                    flight = parts[10].strip() or "N/A"
                    altitude = int(parts[11]) if parts[11] else 0

                    speed = int(parts[12]) if parts[12] else 0
                    
                    try:
                        lat = float(parts[14])
                        lon = float(parts[15])
                        
                        # Use proper Python timestamp instead of SBS1 field

                        timestamp = time.time()  # Use Unix timestamp for better accuracy
                        
                        # Print all aircraft data with timestamp
                        print(f"[{datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S')}]  ICAO: {icao}, Flight: {flight}, Alt: {altitude}ft, Lat: {lat:.4f}, Lon: {lon:.4f}, Distance: {haversine_distance(lat, lon, FENCE_CENTER_LAT, FENCE_CENTER_LON):.2f}km")
                        
                        aircraft_data[icao].append({

                            'timestamp': timestamp,
                            'lat': lat,
                            'lon': lon,
                            'altitude': altitude,
                            'speed': speed
                        })
                        
                        # Print all aircraft data with timestamp
                        distance = haversine_distance(lat, lon, FENCE_CENTER_LAT, FENCE_CENTER_LON)


                        
                        # Check if aircraft is in geofence and below altitude threshold
                        in_geofence = is_in_geofence(lat, lon)
                        below_altitude = altitude <= ALTITUDE_BREACH_FT
                        
                        # Check if aircraft is in breach conditions
                        is_breach = in_geofence and below_altitude
                        
                        # If it's a breach, trigger action and add to tracked list
                        if is_breach:
                            if icao not in tracked_aircraft:
                                # Calculate flight summary for this aircraft
                                summary = calculate_flight_summary(aircraft_data[icao])
                                trigger_action(icao, flight, lat, lon, altitude, summary)

                                print(f"[{datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S')}] Action triggered for ICAO: {icao}, Flight: {flight}")
                                tracked_aircraft[icao] = True
                        else:
                            # Remove from tracked list if it's no longer in breach
                            tracked_aircraft.pop(icao, None)
                            

                        # Every 60 seconds, summarize all tracked aircraft
                        current_time = time.time()
                        if current_time - last_summary_time >= 60:
                            print("\n--- Flight Summary (last 60 seconds) ---")
                            for icao_key, data_list in aircraft_data.items():
                                # Filter data to only include entries from the last 60 seconds
                                recent_data = [data for data in data_list if current_time - data['timestamp'] <= 60]
                                
                                if recent_data:
                                    summary = calculate_flight_summary(recent_data)
                                    if summary:
                                        print(f"ICAO {icao_key}: Duration={summary['duration']:.2f}s, "
                                              f"Altitude Change={summary['altitude_change']:.2f}ft, "
                                              f"Distance={summary['distance_traveled']:.2f}km")
                            print("--- End Summary ---\n")
                            last_summary_time = current_time
                            
                    except (ValueError, IndexError) as e:
                        # Handle parsing errors silently
                        pass
                        
    except KeyboardInterrupt:
        print("\nMonitoring stopped by user.")
    except Exception as e:
        print(f"Error in monitoring: {e}")
    finally:
        sock.close()

if __name__ == "__main__":
    monitor_network()