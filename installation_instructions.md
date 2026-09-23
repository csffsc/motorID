# Install and run

`geofence.py` reads SBS1 on port 30003. It tracks aircraft inside 8.8 km and ≤ 7500 ft, and runs `audiorecord_cmd.py` for 90 s when the predicted closest approach is inside 4 km. The mic opens about 45 s before that point, so the flyover sits in the middle of the file. One venv for both scripts; always use `.venv/bin/python`.

## Shared

| | |
|---|---|
| Center | 42.52862, −71.34803 |
| Track radius | 8.8 km |
| Altitude | ≤ 7500 ft |
| Record | 90 s, centered on a closest approach inside 4 km |
| Re-arm | that aircraft must open 0.6 km past the pass minimum; a hover inside 4 km records once until it leaves past 4.6 km |
| Mic | one take, no queue |
| Stream | SBS1 `MSG,3` and `MSG,4` |

Env: `DUMP1090_HOST`, `DUMP1090_PORT` (default 30003), `MOTORID_RECORD` (`1`/`0`). A position line prints ICAO, flight, alt, lat/lon, distance. Climbing through 7500 ft or leaving the 8.8 km track fence ends the take early. If ADS-B drops out, the 90 s cap still finishes the file. Ctrl+C stops. WAV is 32 kHz mono 32-bit, named `recording_<ICAO>_…_mean_X_range_Y.wav` in the cwd. `--icao` on the recorder is alphanumeric, max 10.

`requirements.txt` is `numpy` and `sounddevice` for the recorder. `geofence.py` and `pass_tracker.py` are stdlib. Python **3.12 or 3.13**: current numpy 2.5 needs ≥3.12; 3.13 needs numpy ≥2.1. `sounddevice` is ≥3.7.

---

## Linux

Pi has the ADS-B stick, readsb, and the mic. Default host `localhost`. Records a take on a close pass.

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
