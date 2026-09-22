# Install and run

`geofence.py` reads SBS-1 on port 30003 as **untrusted telemetry** (ADS-B is unsigned; this program does not authenticate Mode S). After **three** in-volume position updates (inside 8.8 km, known altitude ≤ 7500 ft) it runs `audiorecord_cmd.py` for **90 s**. A second breach while a take is running is **dropped**, not queued. WAVs land under `recordings/` (created on first record). One venv for both scripts; always use `.venv/bin/python`.

## Shared

| | |
|---|---|
| Center | 42.52862, −71.34803 |
| Radius | 8.8 km |
| Altitude | ≤ 7500 ft; **blank altitude is unknown and does not capture** |
| ICAO | 6 hex digits, optional leading `~` |
| Dwell | 3 in-volume `MSG,3` positions before a recording |
| Record | 90 s, one at a time; busy breach is logged and dropped |
| Stream | SBS-1 `MSG,3` only |

Env: `DUMP1090_HOST`, `DUMP1090_PORT` (default 30003), `MOTORID_RECORD` (`1`/`0`). A position print includes ICAO, flight, alt (or `unknown`), lat/lon, distance. Leave the cylinder or climb above 7500 ft resets dwell. Ctrl+C stops. If `:30003` is down at start, the monitor prints an error and exits non-zero. If the socket closes later, it reconnects with backoff.

WAV is 32 kHz mono 32-bit, named `recording_<ICAO>_…_mean_X_range_Y.wav` under `recordings/`. `--filename` must be a `.wav` **basename** in that directory (no `..`, no absolute path). `--icao` is 6 hex. `--duration` is **1–120** seconds (geofence always passes 90).

`requirements.txt` is `numpy` and `sounddevice` for the recorder. `geofence.py` is stdlib. Python **3.12 or 3.13**: current numpy 2.5 needs ≥3.12; 3.13 needs numpy ≥2.1. `sounddevice` is ≥3.7.

Tests (no stick or mic): `python3 -m unittest discover -s tests -v`. This is a checkpoint for parse, dwell, drop, path jail, and reconnect. A later commit will cover PortAudio capture and WAV write when the SDR stick and USB ADC are plugged in.

---

## Linux (sdrpi)

Pi has the ADS-B stick, readsb/dump1090, and the mic. Default host `localhost`. Records on breach.

Bind the decoder’s SBS port to **loopback** so it is not on `0.0.0.0`. For readsb/dump1090 that is typically `--net-bind-address 127.0.0.1` (or the equivalent in the unit/config). Confirm it is local-only:

```bash
ss -lntp | grep 30003
```

You want `127.0.0.1:30003`, not `0.0.0.0:30003`.

```bash
sudo apt install libportaudio2
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

sdrpi’s `/usr/bin/python3` is 3.13.5; `python3` works if that is what `python3 --version` shows.

```bash
.venv/bin/python -c "import sounddevice as sd; print(sd.query_devices())"
.venv/bin/python audiorecord_cmd.py --duration 5 --filename recording.wav
.venv/bin/python geofence.py
```

Need an input with `max_input_channels > 0`. Electret goes into a USB ADC with plug-in power (Pi 3.5 mm is out only). Stick + sound card: use a solid 5.1 V / 3 A USB-C supply.

Watch only: `MOTORID_RECORD=0 .venv/bin/python geofence.py`

- Connection refused → start readsb/dump1090 and confirm it is bound to `127.0.0.1:30003`
- PortAudio / no input → `libportaudio2` or the USB card
- Recorder not found → run from the repo with `.venv/bin/python`
- Stream drops → geofence reconnects with backoff; check the decoder

---

## macOS watch box

No local dump1090 or field mic. Default host `sdrpi` (Tailscale **MagicDNS**). Does not record.

Do **not** treat the Tailscale CGNAT address as the hostname. Use MagicDNS (`sdrpi`) or `localhost` through a tunnel.

Because SBS on the Pi should listen on localhost only, the Mac should not dial `:30003` on a public or CGNAT IP. Prefer a local forward:

```bash
ssh -L 30003:127.0.0.1:30003 sdrpi
DUMP1090_HOST=localhost .venv/bin/python geofence.py
```

If you instead expose `30003` on the tailnet, restrict it with a **Tailscale ACL** so only this watch laptop can connect. Still use MagicDNS, not a `100.x` IP in docs or scripts.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
nc -vz localhost 30003
.venv/bin/python geofence.py
```

3.13 is fine if that is what you have. `python3` works if it is already 3.12+.

`MOTORID_RECORD=1 .venv/bin/python geofence.py` uses whatever mic the Mac has. For that, `brew install portaudio` before pip.

- Connection refused → Tailscale/SSH down, or nothing is listening on the forwarded `:30003`
- Recorder not found → run from the repo with `.venv/bin/python`
