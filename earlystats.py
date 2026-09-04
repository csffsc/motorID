#!/usr/bin/env python3

import socket
import time
import sys
from collections import defaultdict

def parse_sbs1_line(line):
    """Parse SBS1 format line into a dictionary"""
    fields = line.strip().split(',')
    if len(fields) < 22:
        return None
    
    return {
        'msgtype': fields[0],
        'trans_id': fields[1],
        'flight': fields[2],
        'lat': fields[10],
        'lon': fields[11],
        'altitude': fields[12],
        'speed': fields[13],
        'track': fields[14],
        'timestamp': fields[21]
    }

def calculate_metrics(aircraft_data):
    """Calculate direction, duration, speed, and altitude change"""
    results = []
    
    for aircraft_id, data in aircraft_data.items():
        if len(data) < 2:
            continue
            
        # Sort by timestamp
        data.sort(key=lambda x: x['timestamp'])
        
        # Calculate duration
        start_time = float(data[0]['timestamp'])
        end_time = float(data[-1]['timestamp'])
        duration = end_time - start_time
        
        # Calculate average speed and altitude
        speeds = [float(d['speed']) for d in data if d['speed'] and d['speed'] != '']
        altitudes = [float(d['altitude']) for d in data if d['altitude'] and d['altitude'] != '']
        
        avg_speed = sum(speeds) / len(speeds) if speeds else 0
        avg_altitude = sum(altitudes) / len(altitudes) if altitudes else 0
        
        # Calculate direction (track) change
        start_track = float(data[0]['track']) if data[0]['track'] and data[0]['track'] != '' else 0
        end_track = float(data[-1]['track']) if data[-1]['track'] and data[-1]['track'] != '' else 0
        track_change = end_track - start_track
        
        # Calculate altitude change
        start_alt = float(data[0]['altitude']) if data[0]['altitude'] and data[0]['altitude'] != '' else 0
        end_alt = float(data[-1]['altitude']) if data[-1]['altitude'] and data[-1]['altitude'] != '' else 0
        altitude_change = end_alt - start_alt
        
        results.append({
            'aircraft_id': aircraft_id,
            'duration': duration,
            'avg_speed': avg_speed,
            'avg_altitude': avg_altitude,
            'track_change': track_change,
            'altitude_change': altitude_change
        })
    
    return results

def main():
    # Connect to dump1090 network stream
    host = 'localhost'
    port = 30003
    
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect((host, port))
        print(f"Connected to dump1090 at {host}:{port}")
        
        # Store aircraft data
        aircraft_data = defaultdict(list)
        
        # Read data for 60 seconds
        start_time = time.time()
        while time.time() - start_time < 60:
            try:
                data = sock.recv(1024)
                if not data:
                    break
                    
                lines = data.decode().split('\n')
                for line in lines:
                    if not line.strip():
                        continue
                    
                    parsed = parse_sbs1_line(line)
                    if parsed and parsed['msgtype'] == 'MSG':
                        aircraft_id = parsed['trans_id']
                        aircraft_data[aircraft_id].append(parsed)
                        
            except Exception as e:
                print(f"Error receiving data: {e}")
                break
                
        # Calculate metrics
        metrics = calculate_metrics(aircraft_data)
        
        # Print summary
        print("\nAircraft Summary:")
        print("-" * 80)
        print(f"{'Aircraft ID':<15} {'Duration(s)':<12} {'Avg Speed':<10} {'Avg Alt':<10} {'Track Change':<12} {'Alt Change':<10}")
        print("-" * 80)
        
        for metric in metrics:
            print(f"{metric['aircraft_id']:<15} {metric['duration']:<12.2f} {metric['avg_speed']:<10.2f} "
                  f"{metric['avg_altitude']:<10.2f} {metric['track_change']:<12.2f} {metric['altitude_change']:<10.2f}")
                  
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)
    finally:
        sock.close()

if __name__ == "__main__":
    main()