# Install and run

`geofence.py` reads SBS1 on port 30003. A catalog take opens on a breach inside 4 km and ≤ 10000 ft. The mic is separate: it tracks out to 8.8 km and ≤ 7500 ft, and records 90 s when the predicted closest approach is inside 4 km, opening about 45 s before that point. One venv for both scripts; always use `.venv/bin/python`.

## Shared

| | |
|---|---|
| Center | `config.yaml` (`center_lat`, `center_lon`). The committed site is 42.52862, −71.34803 |
| Catalog gate | 4 km, ≤ 10000 ft |
| Track radius | 8.8 km, ≤ 7500 ft |
| Record | 90 s, centered on a closest approach inside 4 km |
| Re-arm | that aircraft must open 0.6 km past the pass minimum; a hover inside 4 km records once until it leaves past 4.6 km |
| Mic | one take, no queue |
| Stream | SBS-1, all MSG types archived; mic uses `MSG,3` and `MSG,4` |
| Catalog | `motorid.sqlite` in the cwd (`MOTORID_DB` overrides). WAV stays a file. |

Env: `DUMP1090_HOST`, `DUMP1090_PORT` (default 30003), `MOTORID_RECORD` (`1`/`0`), `MOTORID_AUDIO_DEVICE` (capture index or name substring), `MOTORID_DB`, `MOTORID_FAA_DB` (optional FAA sqlite; missing file does not stop recording), `MOTORID_STC_DB` (optional STC title index; a missing file leaves titles blank), `MOTORID_ADSBDB` (default off), `MOTORID_AIRCRAFT_JSON` (default `/run/readsb/aircraft.json`, file only), `MOTORID_JOIN_DB` (optional extra SQLite, path-separator list), `MOTORID_NASR` (optional directory of NASR CSV files). A breach prints ICAO, flight, alt, lat/lon, distance and opens a catalog take. Every SBS line for that hex (pre-roll plus the rest of the take) is stored raw. The mic opens later, on closest approach. Climbing through 7500 ft or leaving the 8.8 km track fence ends the recording early. If ADS-B drops out, the 90 s cap still finishes the file. Ctrl+C stops. WAV is mono 32-bit, named `recording_<ICAO>_…_mean_X_range_Y.wav`. New files go to `/mnt/ssd/motorID_data` when that directory exists and is writable, and otherwise to the cwd. Existing files stay where they are. The catalog stores an SSD path only when the review API can read it. Sample rate is **32 kHz** when the card supports it natively; otherwise **48 kHz** (or the USB device default). `--icao` on the recorder is alphanumeric, max 10. `--device` selects the capture device; `geofence.py` passes it through from `MOTORID_AUDIO_DEVICE`. Make/model/submodel are derived from `aircraft.json` `t` plus `data/icao_type_designators.json` and never replace the raw lines.

`requirements.txt` is `numpy` and `sounddevice` for the recorder. `geofence.py` and `pass_tracker.py` are stdlib. Python **3.12 or 3.13**: current numpy 2.5 needs ≥3.12; 3.13 needs numpy ≥2.1. `sounddevice` is ≥3.7.

Tests (no mic or RTL-SDR required): `python3 -m unittest discover -s tests -v`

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
arecord -l
.venv/bin/python -c "import sounddevice as sd; print(sd.query_devices())"
.venv/bin/python audiorecord_cmd.py --duration 5 --filename recording.wav
.venv/bin/python geofence.py
```

Need an input with `max_input_channels > 0`. Use the **USB Audio** device, not `bcm2835`. The outdoor electret is the ETS ML1-WPCF into an MLI-1U USB interface (Pi 3.5 mm is out only). Stick + sound card: use a solid 5.1 V / 3 A USB-C supply, and a powered USB hub if they share the bus.

Watch only: `MOTORID_RECORD=0 .venv/bin/python geofence.py`

- Connection refused → start readsb/dump1090
- PortAudio / no input → `libportaudio2` or the USB card
- Recorder not found → run from the repo with `.venv/bin/python`

---

## Raspberry Pi: MLI-1U + ML1-WPCF

The field recorder is an ETS **ML1-WPCF** outdoor electret into an ETS **MLI-1U** USB microphone interface. The Pi 3.5 mm jack is **output-only**; do not plug the microphone there.

### Hardware

1. Plug the ML1-WPCF **3.5 mm** connector into the MLI-1U **mic** jack.
2. Plug the MLI-1U **USB** cable into the Raspberry Pi. The MLI-1U is class-compliant USB Audio (no vendor driver).
3. Keep the microphone cable **≤ 25 ft** (ML1 limit).
4. If the MLI-1U shares the Pi USB bus with the RTL-SDR stick, put both on a **powered USB hub**. Use a solid 5.1 V / 3 A USB-C supply for the Pi.

On the MLI-1U box:

- **Mute off** (mute indicator not lit).
- Low-cut in the **20–150 Hz** range. For wind, set it near **20–50 Hz**.
- Do **not** use the **200 Hz–1.5 kHz** low-cut range. That band removes engine, prop, and tire rumble.
- **Gain:** start at mid-travel. Leave headroom so a close flyover or a tractor does not clip.

Datasheets: [MLI-1U](https://www.etsnm.com/wp-content/uploads/2024/04/MLI-1U.pdf), [ML1-WPCF](https://www.etsnm.com/wp-content/uploads/2024/04/ML1-WPCF.pdf).

### Pick USB Audio, not bcm2835

```bash
arecord -l
.venv/bin/python -c "import sounddevice as sd; print(sd.query_devices())"
```

Choose the **USB Audio** capture device. `bcm2835` is the Pi analog/HDMI output path.

### Device selection and sample rate

`audiorecord_cmd.py --device` takes a PortAudio **index** or a **name substring**. `geofence.py` passes that through as `--device` from `MOTORID_AUDIO_DEVICE`.

| Spec | Result |
|---|---|
| `--device USB` or `MOTORID_AUDIO_DEVICE=USB` | First capture device whose name contains `USB` |
| `--device 1` or `MOTORID_AUDIO_DEVICE=1` | PortAudio device index 1 |
| `--device "USB Audio"` | Same, quoted so the space is one argument |
| Unset | Prefer a USB capture device if one exists; otherwise PortAudio’s default |

CLI `--device` overrides the env var. If `query_devices()` only shows `pulse`/`default`, set `MOTORID_AUDIO_DEVICE` to the USB `hw:` entry so PortAudio does not resample through Pulse.

motorID asks for **32 kHz**. Many USB Audio Class devices do not offer that rate. If 32 kHz is not native, the recorder uses **48000**, or the device default if 48 kHz is not native either, so PortAudio does not fail or resample badly. Peak-normalization of the WAV is unchanged.

```bash
MOTORID_AUDIO_DEVICE=USB .venv/bin/python geofence.py
.venv/bin/python audiorecord_cmd.py --duration 5 --device USB --filename recording.wav
.venv/bin/python audiorecord_cmd.py --duration 5 --device "USB Audio"
```

---

## Visual console

`.venv/bin/python review_api.py` listens on `127.0.0.1:8765`. Open that address in a browser on the same machine. From a Mac, forward it with `ssh -L 8765:127.0.0.1:8765 sdr@sdrpi` and open `http://127.0.0.1:8765`.

The Filter dialog searches up to the newest 1,000 loaded takes by text,
local date, verdict, aircraft, audio, snapshot, and type-lookup status.
Closest-approach filters use kilometers and feet from one paired ADS-B point:
the valid position nearest the microphone and that same point's elevation.
Older takes are backfilled from archived SBS rows the first time they are
listed. Takes without a valid position/elevation remain visible until a
distance or elevation bound is active.

Take times display in `America/New_York` by default, including automatic
EST/EDT changes. SQLite and API timestamps remain UTC. Set another IANA
timezone when starting the review API:

```bash
MOTORID_TIME_ZONE=UTC .venv/bin/python review_api.py
```

An invalid `MOTORID_TIME_ZONE` stops the review API with a configuration
error instead of silently showing the wrong time.

The page lists takes, draws each ADS-B position and the path between them, and plays the WAV. The chart toggle is FAA sectional, FAA IFR enroute low, OpenStreetMap streets, or a plain plot. The browser asks the review API for tiles, so a laptop forwarded to the Pi does not need its own route to the chart servers.

Download sectional and IFR low once, for 30 km around `config.yaml`, at the same zooms the console uses (sectional 8–12, IFR 7–12). When `/mnt/ssd/motorID_data` is mounted, the files go there. A missing tile is fetched once while the network works and then kept. `MOTORID_CHART_FETCH=0` serves only what is already on disk.

```bash
cd /home/sdr/Code/motorID
.venv/bin/python -m chart_tiles
```

Streets use the same zoom band as the sectional. The public OpenStreetMap tile server does not allow a bulk download, so those tiles are saved as you view them and then stay on disk. The credit line stays on the map.

The Filtered flights checkbox draws the current filtered list as fitted lines. Choosing a line opens that take's audio and characteristics. The checkbox starts off. No new setting or migration is required.

`MOTORID_JOIN_DB` adds layers. A table needs `lat`, `lon`, and `take_id` or `icao24`. `recv_at`, `seq`, or `id` makes it a path. `label`, `alt`, and `note` show on hover.

`MOTORID_NASR` is a directory you download from the FAA 28-day NASR subscription. It needs `AWY_BASE.csv`, `AWY_SEG_ALT.csv`, `FIX_BASE.csv`, and `NAV_BASE.csv` in that directory. The console then draws low airways that cross the selected take. Jet and Q routes are a second toggle. The subscription is not part of this repo. A resolved cache, `nasr-airways.sqlite`, is written beside those CSVs.

## systemd user services

On the Pi, user units for `sdr` keep the long-running programs up. `motorid-geofence.service` runs `geofence.py`. `motorid-review-api.service` runs `review_api.py`. `motorid-dump978.service` runs `dump978-fa` on serial `fly978`. `faa_registry build` stays a command, and so does `stc_records`. There is no separate adsbdb service.

Working directory is `~/Code/motorID`. The interpreter is `.venv/bin/python`. The geofence unit sets `MOTORID_AUDIO_DEVICE=USB` and does not set `MOTORID_RECORD`. Create the venv in that checkout before enabling the units. The review API keeps its default bind, `127.0.0.1:8765`. From a Mac, use the SSH forward in the visual console section.

A dropped SBS connection or a connect error makes `geofence.py` exit non-zero, and `Restart=on-failure` starts it again. `systemctl --user stop` sends SIGTERM, which exits 0 after the catalog closes.

```bash
mkdir -p ~/.config/systemd/user
cp deploy/user/motorid-geofence.service deploy/user/motorid-review-api.service ~/.config/systemd/user/
systemctl --user daemon-reload
sudo loginctl enable-linger sdr
systemctl --user enable --now motorid-geofence.service motorid-review-api.service
cp deploy/user/motorid-dump978.service ~/.config/systemd/user/
systemctl --user enable --now motorid-dump978.service
```

Linger keeps the user manager running after logout, so the units survive logout and start at boot. `systemctl --user` is the on/off switch.

```bash
systemctl --user status motorid-geofence.service motorid-review-api.service
systemctl --user stop motorid-geofence.service motorid-review-api.service
systemctl --user start motorid-geofence.service motorid-review-api.service
```

After a git pull that changes a unit, copy the files again and run `systemctl --user daemon-reload`, then restart the unit. Logs: `journalctl --user -u motorid-geofence.service -f`.

## FlyCatcher

The HAT is two filtered RTL-SDR tuners. `FlyCatcher_ADS_B` serial `fly1090` is 1090ES, the same Mode S frames readsb already turns into SBS on `127.0.0.1:30003`. `FlyCatcher_UAT` is 978 MHz UAT, which `rtl_adsb` does not decode. With the Blog V4 unplugged, `rtl_test -t` lists those two and then fails to open device 0 with `usb_claim_interface error -6`, because readsb already holds `fly1090`. That list is not a frame. The UAT tuner still has serial `00000001`. The Blog V4 uses that same serial when it is plugged in, so nothing in this repo selects `00000001`.

Stop the geofence first so a dropped SBS socket does not restart it mid-probe. Stop readsb with whichever `systemctl` form already shows it active (`systemctl status readsb` or `systemctl --user status readsb`). motorID units stay `systemctl --user`.

```bash
cd /home/sdr/Code/motorID
systemctl --user stop motorid-geofence.service
.venv/bin/python -m flycatcher
.venv/bin/python -m flycatcher capture-1090
.venv/bin/python -m flycatcher write-uat-serial
.venv/bin/python -m flycatcher capture-978
```

`python -m flycatcher` only prints those steps. `capture-1090` runs `timeout 15 rtl_adsb -d fly1090` and passes only when a checksum-valid DF11 or DF17 frame prints its ICAO. A `*` line that fails the checksum does not pass. `write-uat-serial` runs `rtl_eeprom -d <index> -s fly978` only when that index's product is `FlyCatcher_UAT` and the serial is still `00000001`. The new serial is stored immediately and shows up on `rtl_test -t` after a reboot. `capture-978` runs `dump978-fa --sdr driver=rtlsdr,serial=fly978 --raw-stdout` and does not call `rtl_adsb`. If `fly978` is absent it exits without opening a tuner.

`dump978-fa` comes from the distro package (`dump978-fa` and `soapysdr-module-rtlsdr`). The user unit listens on `127.0.0.1:30978` and will not start until sysfs shows product `FlyCatcher_UAT` with serial `fly978`. Do not enable `motorid-dump978.service` for the 1090 setup.

readsb owns serial `fly1090` and publishes SBS on `127.0.0.1:30003`. The geofence unit sets `DUMP1090_HOST=127.0.0.1` and `DUMP1090_PORT=30003`. The review API does not open the radio. Merge `deploy/readsb/flycatcher.conf` into the environment file readsb already uses. That merge does not add a 978 connector.

```bash
.venv/bin/python -m flycatcher show-readsb --file /etc/default/readsb
sudo .venv/bin/python -m flycatcher show-readsb --file /etc/default/readsb --write
```

`--write` is the step that changes the file. `/etc/default/readsb` is owned by root, so the write needs `sudo`. A GitHub password will not update this checkout: `git pull` over HTTPS needs an SSH key or a personal access token, not the account password. Restart readsb with the same `systemctl` form that owns it, copy the geofence unit, then:

```bash
cp deploy/user/motorid-geofence.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start motorid-geofence.service motorid-review-api.service
systemctl --user status motorid-geofence.service motorid-review-api.service
```

A few SBS lines on `127.0.0.1:30003` with a six-digit ICAO, and the same hex in `/run/readsb/aircraft.json`, are the check. Refresh the console. A 978-only aircraft still does not appear.

To move the checkout onto this branch, stop both motorID units first:

```bash
systemctl --user stop motorid-geofence.service motorid-review-api.service
cd /home/sdr/Code/motorID
git fetch origin csffsc/flycatcher-978-6191
git checkout csffsc/flycatcher-978-6191
git pull --ff-only origin csffsc/flycatcher-978-6191
```

## FAA registry

The nightly FAA file is a comma-delimited zip, not an API. Download it from the [releasable aircraft download page](https://www.faa.gov/licenses_certificates/aircraft_certification/aircraft_registry/releasable_aircraft_download): <!-- pragma: allowlist secret -->

https://registry.faa.gov/database/ReleasableAircraft.zip <!-- pragma: allowlist secret -->

Build the index yourself. A take does not download it, and the tests do not either.

```bash
python -m faa_registry build path/to/ReleasableAircraft.zip
```

That writes `faa_registry.sqlite` in the cwd. On the Pi, build it on the SSD:

```bash
python -m faa_registry build path/to/ReleasableAircraft.zip --db /mnt/ssd/motorID_data/faa_registry.sqlite
```

`motorid-geofence.service` sets `MOTORID_FAA_DB` to that SSD path. When the file is there, the join uses it. When the SSD is not connected, the join uses `faa_registry.sqlite` in the working directory. The Pi does not need the zip. The join key is the Mode S hex (`takes.icao24`). A callsign such as `DAL2614` is never the key.

Stop the recorder, then rewrite takes that already closed. Run this from the repo so the catalog is the same `motorid.sqlite` the review API reads. A shell does not inherit `MOTORID_FAA_DB` from the geofence unit. When `/mnt/ssd/motorID_data/faa_registry.sqlite` is mounted, backfill opens that file. When it is not, set the variable or use `faa_registry.sqlite` in the working directory. A missing index prints `faa index missing` and does not rewrite takes.

```bash
cd /home/sdr/Code/motorID
systemctl --user stop motorid-geofence.service
MOTORID_FAA_DB=/mnt/ssd/motorID_data/faa_registry.sqlite \
  .venv/bin/python -m faa_registry backfill
systemctl --user start motorid-geofence.service
```

The line it prints, `rewrote N takes, M registry hits`, is the check. `M` is how many takes matched the US FAA index. A hex outside `a00000`–`afffff`, such as a British Airways flight, stays unmatched. Refresh the console and open one of the `a…` takes.

`MOTORID_ADSBDB=1 MOTORID_FAA_DB=/mnt/ssd/motorID_data/faa_registry.sqlite .venv/bin/python -m faa_registry backfill --photos` also caches one aircraft record per stable hex, including the photo URLs. It does not call `?callsign=` and does not store flight routes. Without `MOTORID_ADSBDB=1`, `--photos` still rewrites the FAA fields and skips the network.

If that index file is missing, recording still runs. Derived make/model stay on `aircraft.json` `t` plus the type table.

`MOTORID_ADSBDB=1` asks `api.adsbdb.com` for a registration only when the FAA index missed and `reg` is still empty. The default is off. That client does not call `?callsign=` and does not store flight routes.

## STC numbers on recorded tails

The FAA registry index does not list installed STCs. Download Form 337s yourself from CARES for tails that already have a WAV. The program only reads files you put on disk. It does not log in to CARES.

Download the DRS bulk zip of certificates that exist (the page cites `STC_08312026.zip`) from the [Dynamic Regulatory System STC page](https://drs.faa.gov/browse/STC/doctypeDetails). Form 337s are part of the aircraft record ([request copies](https://www.faa.gov/licenses_certificates/aircraft_certification/aircraft_registry/copies_aircraft_records), [CARES](https://cares.faa.gov)). Do not commit the zip or the 337 files.

Put each tail's 337 text in a folder named with its N-number (`N382DN/form.txt`). A `.pdf` is read with `pdftotext` when that program is on `PATH`. A file that is not text, and has no `pdftotext`, is skipped.

```bash
python -m stc_records build-drs path/to/STC_08312026.zip
python -m stc_records import-337 path/to/337s
```

`build-drs` writes `stc_index.sqlite` in the cwd. `MOTORID_STC_DB` selects another path. The zip needs a CSV whose header names the STC number, the holder, and a title or description. Column order does not matter. `import-337` stores STC numbers on the take's hex in `motorid.sqlite` and copies the certificate title and holder from that index when the number matches. A number with no index row is still kept. The import does not rewrite raw SBS lines or derived labels.

The console shows those numbers on the take. When `MOTORID_ADSBDB=1` and a cached adsbdb type adds a token the FAA model does not have, that token (the `SL` in `A321 211SL`) is stored as `enthusiast_type` and shown next to the engine. It does not replace `model`. A failed adsbdb fetch is cached and not retried for that hex. The client still does not call `?callsign=` and does not store flight routes.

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

`MOTORID_RECORD=1` uses whatever mic the Mac has (`MOTORID_AUDIO_DEVICE` / `--device` still apply). For that, `brew install portaudio` before pip.

- Connection refused → Tailscale down, or `nc -vz sdrpi 30003` fails
- Recorder not found → run from the repo with `.venv/bin/python`
