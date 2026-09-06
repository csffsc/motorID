# Install and run

`geofence.py` reads SBS-1 on port 30003 and fuses all `MSG` types into a per-`icao24` track. It overlays readsb `aircraft.json` when that file or HTTP URL is reachable. On a new **capture enter** (inside 8.8 km, known `alt_baro_ft` ≤ 7500, not on ground) it writes a sidecar JSON and runs `audiorecord_cmd.py` for 90 s. One venv for both scripts; always use `.venv/bin/python`.

## Shared

| | |
|---|---|
| Center | 42.52862, −71.34803 (`FENCE_CENTER_*`) |
| Radius | 8.8 km |
| Altitude | known `alt_baro_ft` ≤ 7500 (`ALT_BARO_MAX_FT`) |
| Record | 90 s, one WAV at a time; sidecar written immediately |
| Stream | SBS-1 all `MSG` types, fused by `icao24` |
| Enrich | `aircraft.json` (category, reg, type, rssi, geom alt, …) |

Primary env: `READSB_HOST`, `READSB_SBS_PORT` (default 30003), `READSB_AIRCRAFT_JSON`, `MOTORID_RECORD` (`1`/`0`), `MOTORID_TZ` (default `America/New_York`). Aliases: `DUMP1090_HOST`, `DUMP1090_PORT` if the `READSB_*` names are unset. Defaults: host `localhost` on Linux, `sdrpi` on macOS. If `READSB_AIRCRAFT_JSON` is unset, try `http://{host}/tar1090/data/aircraft.json` then `/run/readsb/aircraft.json`.

Log brackets, WAV names, sidecar names, and sidecar ISO times use Eastern (EST/EDT) unless `MOTORID_TZ` is set. Naive SBS times are treated as UTC, then converted. `MOTORID_TZ=UTC` keeps UTC log brackets and `…Z` filenames.

A capture enter prints `icao24`, callsign, `alt_baro_ft`, lat/lon, distance (km and nmi), bearing. Leave, climb, on-ground, or a stale position clears `in_volume` and `capture_latched`. Ctrl+C stops.

WAV is 32 kHz mono 32-bit, named `recording_<icao24>_<local>.wav` in the cwd (Eastern slug such as `20260906T215154EDT`, or `…Z` if `MOTORID_TZ=UTC`). Sidecar is the matching `.json` (fused snapshot; audio mean/range written after the WAV saves). `--icao24` is 6 hex digits (optional leading `~`). `--icao` is a deprecated alias.

`requirements.txt` is `numpy` and `sounddevice` for the recorder. `geofence.py` is stdlib. Python **3.12 or 3.13**: current numpy 2.5 needs ≥3.12; 3.13 needs numpy ≥2.1. `sounddevice` is ≥3.7.

### Field dictionary

| Name | Meaning |
|---|---|
| `icao24` | Mode S / ICAO24, lowercase 6 hex |
| `callsign` | ADS-B identification (JSON inbound key is `flight`) |
| `alt_baro_ft` | Pressure altitude, feet; required for the gate |
| `alt_geom_ft` | Geometric altitude from JSON; sidecar only |
| `icao_type` / `category` / `reg` | Type designator, emitter class, registration (JSON / db) |
| `gs_kt`, `track_deg`, `baro_rate_fpm` | Kinematics from `MSG,4` or JSON |
| `src`, `rssi_dbfs`, `seen_pos_s` | Source, signal, position age |

---

## Linux

Pi has the ADS-B stick, readsb, and the mic. Default host `localhost`. Records on capture enter.

```bash
sudo apt install libportaudio2
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

sdrpi’s `/usr/bin/python3` is 3.13.5; `python3` works if that is what `python3 --version` shows.

```bash
ss -lntp | grep 30003
.venv/bin/python -c "import sounddevice as sd; print(sd.query_devices())"
.venv/bin/python audiorecord_cmd.py --duration 5 --icao24 a1b2c3
.venv/bin/python -m unittest test_adsb.py
.venv/bin/python geofence.py
```

Need an input with `max_input_channels > 0`. Electret goes into a USB ADC with plug-in power (Pi 3.5 mm is out only). Stick + sound card: use a solid 5.1 V / 3 A USB-C supply.

Watch only: `MOTORID_RECORD=0 .venv/bin/python geofence.py`

- Connection refused → start readsb/dump1090
- PortAudio / no input → `libportaudio2` or the USB card
- Recorder not found → run from the repo with `.venv/bin/python`

---

## macOS

No local dump1090 or field mic. Default host `sdrpi` (Tailscale). Does not record.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
nc -vz sdrpi 30003
.venv/bin/python geofence.py
```

3.13 is fine if that is what you have. `python3` works if it is already 3.12+.

`sdrpi` must be MagicDNS (`100.69.136.21`), not `.local`. If `ssh` to `sdrpi` works, the stream will too.

```bash
READSB_HOST=100.69.136.21 .venv/bin/python geofence.py
DUMP1090_HOST=100.69.136.21 .venv/bin/python geofence.py
MOTORID_RECORD=1 .venv/bin/python geofence.py
```

`MOTORID_RECORD=1` uses whatever mic the Mac has. For that, `brew install portaudio` before pip.

- Connection refused → Tailscale down, or `nc -vz sdrpi 30003` fails
- Recorder not found → run from the repo with `.venv/bin/python`
