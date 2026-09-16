# Install and run

`geofence.py` reads SBS-1 on port 30003. A new **capture-enter** (inside 8.8 km, known altitude ≤ 7500 ft) opens one capture session: a UUID-named WAV plus a JSON sidecar. Another plane entering the fence **resets a 90 s idle timer** on that same file instead of starting a second recording. The session ends 90 s after the last new enter. Same plane staying in the fence does not keep extending. One venv for both scripts; always use `.venv/bin/python`.

## Config

Precedence: **CLI flags > env > `motorid.yaml` > code defaults**.

`motorid.yaml` next to the script (or `--config PATH`) holds fence, idle, and output settings. `readsb.host` and `record.enabled` are omitted in the committed file so Linux still defaults to `localhost` + record on, and macOS to `sdrpi` + record off.

Env (still work): `DUMP1090_HOST`, `DUMP1090_PORT` (default 30003), `MOTORID_RECORD` (`1`/`0`).

Flags: `--config`, `--host`, `--port`, `--lat`, `--lon`, `--radius-km`, `--alt-max-ft`, `--idle-seconds`, `--output-dir`, `--record` / `--no-record`.

| | |
|---|---|
| Center | 42.52862, −71.34803 |
| Radius | 8.8 km |
| Altitude | known `alt_baro_ft` ≤ 7500 ft (blank altitude is not 0 and does not capture) |
| Record | idle 90 s, one session at a time, extend on a new capture-enter |
| Stream | SBS-1 `MSG,3` only |
| Files | `recordings/<uuid>.wav` and `recordings/<uuid>.json` |

The sidecar lists each flight’s `icao24`, `callsign`, and `first_packet_at` (receive time of the first in-fence position that associated that aircraft with this session). `--no-record` still writes the sidecar.

WAV is 32 kHz mono 32-bit. Mic check: `.venv/bin/python audiorecord_cmd.py --duration 5 --filename recording.wav`. `--icao` on the recorder is alphanumeric, max 10.

`requirements.txt` is `numpy`, `PyYAML`, and `sounddevice`. Python **3.12 or 3.13**: current numpy 2.5 needs ≥3.12; 3.13 needs numpy ≥2.1. `sounddevice` is ≥3.7. Tests: `python3 -m unittest discover -s tests`.

---

## Linux

Pi has the ADS-B stick, readsb, and the mic. Default host `localhost`. Records on capture-enter.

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

Watch only: `MOTORID_RECORD=0 .venv/bin/python geofence.py` or `.venv/bin/python geofence.py --no-record`

- Connection refused → start readsb/dump1090
- PortAudio / no input → `libportaudio2` or the USB card; geofence still writes the sidecar
- Recorder not found → run from the repo with `.venv/bin/python`

---

## macOS

No local dump1090 or field mic. Default host `sdrpi` (Tailscale). Does not record. Sidecars still write if you pass `--record` (uses the Mac mic) or you can watch with `--no-record` (the default).

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
nc -vz sdrpi 30003
.venv/bin/python geofence.py
```

3.13 is fine if that is what you have. `python3` works if it is already 3.12+.

`sdrpi` must be MagicDNS (`100.69.136.21`), not `.local`. If `ssh` to `sdrpi` works, the stream will too.

```bash
.venv/bin/python geofence.py --host 100.69.136.21
DUMP1090_HOST=100.69.136.21 .venv/bin/python geofence.py
.venv/bin/python geofence.py --record
```

`--record` uses whatever mic the Mac has. For that, `brew install portaudio` before pip.

- Connection refused → Tailscale down, or `nc -vz sdrpi 30003` fails
- Recorder not found → run from the repo with `.venv/bin/python`
