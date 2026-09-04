#!/usr/bin/env python3
"""Mock dump1090/readsb SBS1 feed on TCP :30003 for testing geofence.py.

There is no SDR in the cloud VM, so this emits a repeating set of SBS1 `MSG,3`
lines to exercise geofence.py's breach logic without hardware:
  - BREACH01: at the fence center, 3000 ft   -> should trigger a breach + record
  - FARAWAY9: ~375 km away, 3000 ft           -> no trigger (outside fence)
  - HIGHALT5: at the fence center, 38000 ft   -> no trigger (above altitude)

Usage:
  python3 .cursor/mock_sbs1_feed.py &
  DUMP1090_HOST=localhost MOTORID_RECORD=1 .venv/bin/python geofence.py
"""
import socket
import time

HOST, PORT = "0.0.0.0", 30003

# Must match FENCE_CENTER_* in geofence.py.
C_LAT, C_LON = 42.52862, -71.34803


def msg3(icao, flight, alt, lat, lon):
    # SBS1: MSG,3,ss,ai,HEX,fid,dg,tg,dl,tl,CALLSIGN,ALT,gs,trk,LAT,LON,vr,sq,al,em,spi,gnd
    return (
        f"MSG,3,1,1,{icao},1,2026/09/04,06:00:00.000,2026/09/04,06:00:00.000,"
        f"{flight},{alt},,,{lat},{lon},,,,,,\n"
    )


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT))
    srv.listen(1)
    print(f"mock SBS1 feed listening on {HOST}:{PORT}", flush=True)
    conn, addr = srv.accept()
    print(f"client connected: {addr}", flush=True)
    try:
        while True:
            conn.sendall(msg3("FARAWAY9", "FAR001", 3000, 45.5000, -73.5673).encode())
            conn.sendall(msg3("HIGHALT5", "HIGH01", 38000, C_LAT, C_LON).encode())
            conn.sendall(msg3("BREACH01", "BRCH01", 3000, C_LAT, C_LON).encode())
            time.sleep(1.0)
    except (BrokenPipeError, ConnectionResetError, KeyboardInterrupt):
        pass
    finally:
        conn.close()
        srv.close()


if __name__ == "__main__":
    main()
