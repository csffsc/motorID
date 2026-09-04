# Install and run

`geofence.py` reads SBS1 on port 30003. On a new breach (inside 8.8 km, ≤ 7500 ft) it runs `audiorecord_cmd.py` for 90 s. One venv for both scripts; always use `.venv/bin/python`.

## Shared

| | |
|---|---|
| Center | 42.52862, −71.34803 |
| Radius | 8.8 km |
| Altitude | ≤ 7500 ft |
| Record | 90 s, one at a time |
| Stream | SBS1 `MSG,3` only |

Env: `DUMP1090_HOST`, `DUMP1090_PORT` (default 30003), `MOTORID_RECORD` (`1`/`0`). A breach prints ICAO, flight, alt, lat/lon, distance. Leave or climb clears the latch. Ctrl+C stops. WAV is 32 kHz mono 32-bit, named `recording_<ICAO>_…_mean_X_range_Y.wav` in the cwd. `--icao` on the recorder is alphanumeric, max 10.

`requirements.txt` is `numpy` and `sounddevice` for the recorder. `geofence.py` is stdlib. Python **3.12 or 3.13**: current numpy 2.5 needs ≥3.12; 3.13 needs numpy ≥2.1. `sounddevice` is ≥3.7.

---

## Linux

Pi has the ADS-B stick, readsb, and the mic. Default host `localhost`. Records on breach.

```bash
sudo apt install libportaudio2
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

sdrpi’s `/usr/bin/python3` is 3.13.5; `python3` works if that is what `python3 --version` shows.

```bash
ss -lntp | grep 30003
.venv/bin/python -c "import sounddevice as sd; print(sd.query_devices())"
.venv/bin/python audiorecord_cmd.py --duration 5 --filename recording.wav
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
DUMP1090_HOST=100.69.136.21 .venv/bin/python geofence.py
MOTORID_RECORD=1 .venv/bin/python geofence.py
```

`MOTORID_RECORD=1` uses whatever mic the Mac has. For that, `brew install portaudio` before pip.

- Connection refused → Tailscale down, or `nc -vz sdrpi 30003` fails
- Recorder not found → run from the repo with `.venv/bin/python`

---

## Headless / Cloud Agent

No SDR, no mic. `.cursor/environment.json` drives setup: `install.sh` installs `libportaudio2` + the venv, and `start.sh` starts PulseAudio with a virtual mic (null-sink monitor) routed through ALSA so `sounddevice` has an input device. This is only for testing in a headless VM; the Pi/macOS steps above are unchanged.

Test the recorder against the virtual mic:

```bash
.venv/bin/python audiorecord_cmd.py --duration 5 --filename recording.wav --icao TEST
```

Test the geofence without hardware using the bundled mock feed:

```bash
python3 .cursor/mock_sbs1_feed.py &
DUMP1090_HOST=localhost MOTORID_RECORD=1 .venv/bin/python geofence.py
```

`BREACH01` (center, 3000 ft) trips a breach; `FARAWAY9` (outside) and `HIGHALT5` (above 7500 ft) do not.
