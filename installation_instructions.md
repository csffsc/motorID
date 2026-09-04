# Install and run

`geofence.py` reads SBS1 on port 30003 (and `/run/readsb/aircraft.json` on the Pi when that file exists). After 3 in-fence positions at or below 7500 ft it starts `audiorecord_cmd.py` (max 90 s, stop-file when the plane leaves or the latch expires). One venv for both scripts; always use `.venv/bin/python`.

## Shared

| | |
|---|---|
| Center | 42.52862, −71.34803 |
| Radius | 8.8 km |
| Altitude | ≤ 7500 ft |
| Dwell | 3 position updates |
| Latch expire | 45 s without a position |
| Record | max 90 s, 1 s chunks, one at a time |
| Stream | SBS1 MSG 1–6 and 8; fused per ICAO |

Env:

| Variable | Default | Role |
|---|---|---|
| `DUMP1090_HOST` | `localhost` on Linux, `sdrpi` on macOS | SBS1 host |
| `DUMP1090_PORT` | `30003` | SBS1 port |
| `MOTORID_RECORD` | on Linux, off macOS | Start the recorder on breach |
| `MOTORID_APPROACH` | off | Only inbound (distance dropping or track toward center) |
| `MOTORID_SURFACE` | off | Allow MSG,2 / on-ground inside the circle without altitude |
| `MOTORID_JSON` | `/run/readsb/aircraft.json` | Polled if the file exists |
| `MOTORID_RECORDINGS` | `<repo>/recordings` | Tracks jsonl, stop files, clips |

The client reconnects if 30003 closes or is silent for 30 s. Blank altitude is ignored (not treated as 0 ft). Tracks append to `recordings/tracks/YYYYMMDD.jsonl`. WAV is 32 kHz mono 32-bit, named `recording_<ICAO>_…_mean_X_range_Y.wav`. `--icao` is alphanumeric, max 10. `--stop-file` ends a clip early. No input device exits 1 and does not claim a save.

`requirements.txt` is `numpy` and `sounddevice`. `geofence.py` / `sbs1.py` are stdlib plus the recorder import. Python **3.12 or 3.13**. Tests: `pip install -r requirements-dev.txt && python -m pytest`.

---

## Linux

Pi has the ADS-B stick and readsb. Default host `localhost`. Records on breach only if an input device exists.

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
MOTORID_RECORD=0 .venv/bin/python geofence.py
```

Need an input with `max_input_channels > 0` before turning recording on. Electret goes into a USB ADC with plug-in power (Pi 3.5 mm is out only). Stick + sound card: use a solid 5.1 V / 3 A USB-C supply.

Watch only until the ADC is plugged in: `MOTORID_RECORD=0`. Then drop that env var (Linux default is on).

Optional systemd (edit paths in the unit first; do not enable from the repo):

```bash
sudo cp deploy/motorid-geofence.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now motorid-geofence
journalctl -u motorid-geofence -f
```

Optional: `MOTORID_APPROACH=1`, `MOTORID_SURFACE=1`. `MOTORID_JSON` is used automatically when `/run/readsb/aircraft.json` exists.

- Connection refused → start readsb/dump1090; the client retries
- `SBS1 stream closed` / `SBS1 silence` → reconnect, not a process exit
- PortAudio / no input → `libportaudio2` or the USB card; geofence skips audio
- Recorder not found → run from the repo with `.venv/bin/python`

---

## macOS

No local dump1090 or field mic. Default host `sdrpi` (Tailscale). Does not record. `/run/readsb/aircraft.json` is absent; SBS1 only.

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

- Connection refused → Tailscale down, or `nc -vz sdrpi 30003` fails; client retries
- Recorder not found → run from the repo with `.venv/bin/python`
