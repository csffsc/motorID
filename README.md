# motorID

Field recorder: fuse a local readsb SBS-1 stream, optionally enrich from `aircraft.json`, and capture audio when an aircraft enters the geofence cylinder.

## Field dictionary

| Name | Meaning |
|---|---|
| `icao24` | 24-bit Mode S address, lowercase 6 hex. Not an airport, not an ICAO type. A leading `~` on the wire sets `addr_non_icao` (TIS-B / anonymized). |
| `callsign` | 8-char ADS-B identification (flight ID or registration). Comes from SBS `MSG,1` or JSON `flight`. |
| `icao_type` | Airframe type from tar1090-db (`t`), e.g. `B738`, `C172`. |
| `category` | ADS-B emitter category `A0`–`D7` from JSON only (A1 light, A3 large, A7 rotorcraft, B6 UAV). |
| `alt_baro_ft` | Mode C pressure altitude vs 1013.2 hPa. Gate uses this. Missing value does **not** count as 0. |
| `alt_geom_ft` | GNSS/INS altitude from JSON. Sidecar only; not the gate. |
| `reg` | Registration from tar1090-db (`r`). |
| `gs_kt` / `track_deg` / `baro_rate_fpm` | Ground speed, true track, barometric vertical rate. |
| `src` | JSON `type`: `adsb_icao`, `mlat`, `tisb_*`, … |
| `rssi_dbfs` | Recent average signal power from JSON. |
| `in_volume` | Hexes currently inside the capture-volume gate. |
| `capture_latched` | Hexes that already started a recording this visit. |
| `tracks` | Fused SBS + JSON state keyed by `icao24`. |

`FENCE_CENTER_*` / `FENCE_RADIUS_KM` are the cylinder, not the receiver lat/lon in `receiver.json`.

Log brackets, recording filenames, and sidecar timestamps use `America/New_York` unless `MOTORID_TZ` is set. SBS timestamps without a zone are treated as UTC.

See [installation_instructions.md](installation_instructions.md) to run it.
