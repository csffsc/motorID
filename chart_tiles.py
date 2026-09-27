"""Local chart tiles so the console can draw without a public tile server.

FAA sectional and IFR low are prefetched for a box around the microphone.
OpenStreetMap's public tile server does not allow a bulk download, so streets
tiles are saved one at a time when the console asks and the network answers.
"""

from __future__ import annotations

import argparse
import math
import os
import threading
import time
import urllib.error
import urllib.request

SSD_CHART_DIR = "/mnt/ssd/motorID_data/chart_tiles"
DEFAULT_RADIUS_KM = 30
USER_AGENT = "motorID/1 (personal ADS-B console; local chart cache)"

# Inclusive zoom ranges. The console ZOOMS table uses the same bounds.
FAA_ZOOMS = {
    "VFR_Sectional": (8, 12),
    "IFR_AreaLow": (7, 12),
}
OSM_ZOOMS = (8, 12)
SERVICES = {
    "VFR_Sectional": FAA_ZOOMS["VFR_Sectional"],
    "IFR_AreaLow": FAA_ZOOMS["IFR_AreaLow"],
    "osm": OSM_ZOOMS,
}

_FAA_URL = (
    "https://tiles.arcgis.com/tiles/ssFJjBXIUyZDrSYZ/arcgis/rest/services/"
    "{service}/MapServer/tile/{z}/{y}/{x}"
)
_OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

_upstream_lock = threading.Lock()
_upstream_blocked_until = 0.0


def chart_tile_root(environ=None, cwd=None, ssd_dir=None) -> str:
    """MOTORID_CHART_TILES, else the SSD directory when that disk is mounted, else cwd."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_CHART_TILES")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    ssd = SSD_CHART_DIR if ssd_dir is None else ssd_dir
    parent = os.path.dirname(ssd)
    if parent and os.path.isdir(parent):
        return ssd
    base = os.getcwd() if cwd is None else cwd
    return os.path.join(base, "chart_tiles")


def fetch_enabled(environ=None) -> bool:
    """Missing tiles are fetched once when this is on. MOTORID_CHART_FETCH=0 keeps the disk only."""
    env = os.environ if environ is None else environ
    raw = env.get("MOTORID_CHART_FETCH")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no"}


def lon_tile(lon: float, zoom: int) -> float:
    return ((lon + 180) / 360) * 2 ** zoom


def lat_tile(lat: float, zoom: int) -> float:
    rad = lat * math.pi / 180
    merc = math.log(math.tan(rad) + 1 / math.cos(rad))
    return (1 - merc / math.pi) / 2 * 2 ** zoom


def box_around(lat: float, lon: float, radius_km: float):
    """Return min_lat, max_lat, min_lon, max_lon. Same km constants as the console fence."""
    d_lat = radius_km / 110.54
    d_lon = radius_km / (111.32 * math.cos(math.radians(lat)))
    return lat - d_lat, lat + d_lat, lon - d_lon, lon + d_lon


def iter_tiles(min_lat, max_lat, min_lon, max_lon, zoom: int):
    limit = 2 ** zoom
    x0 = math.floor(lon_tile(min_lon, zoom))
    x1 = math.floor(lon_tile(max_lon, zoom))
    y0 = math.floor(lat_tile(max_lat, zoom))
    y1 = math.floor(lat_tile(min_lat, zoom))
    for x in range(max(0, x0), min(limit - 1, x1) + 1):
        for y in range(max(0, y0), min(limit - 1, y1) + 1):
            yield x, y


def tile_counts(lat: float, lon: float, radius_km: float, service: str) -> int:
    z0, z1 = SERVICES[service]
    min_lat, max_lat, min_lon, max_lon = box_around(lat, lon, radius_km)
    total = 0
    for zoom in range(z0, z1 + 1):
        total += sum(1 for _ in iter_tiles(min_lat, max_lat, min_lon, max_lon, zoom))
    return total


def is_jpeg(data: bytes) -> bool:
    return len(data) >= 3 and data[0] == 0xFF and data[1] == 0xD8


def is_png(data: bytes) -> bool:
    return data.startswith(b"\x89PNG\r\n\x1a\n")


def _extension(data: bytes):
    if is_jpeg(data):
        return ".jpg"
    if is_png(data):
        return ".png"
    return None


def _content_type(data: bytes):
    if is_jpeg(data):
        return "image/jpeg"
    if is_png(data):
        return "image/png"
    return None


def _tile_directory(root: str, service: str, zoom: int, y: int) -> str:
    return os.path.join(root, service, str(zoom), str(y))


def stored_tile_path(root: str, service: str, zoom: int, y: int, x: int):
    directory = _tile_directory(root, service, zoom, y)
    for ext in (".jpg", ".png"):
        path = os.path.join(directory, f"{x}{ext}")
        if os.path.isfile(path):
            return path
    return None


def tile_is_empty(root: str, service: str, zoom: int, y: int, x: int) -> bool:
    path = os.path.join(_tile_directory(root, service, zoom, y), f"{x}.empty")
    return os.path.isfile(path)


def mark_empty(root: str, service: str, zoom: int, y: int, x: int) -> None:
    directory = _tile_directory(root, service, zoom, y)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{x}.empty")
    with open(path, "wb") as handle:
        handle.write(b"")


def store_tile(root: str, service: str, zoom: int, y: int, x: int, data: bytes) -> bool:
    ext = _extension(data)
    if ext is None:
        return False
    directory = _tile_directory(root, service, zoom, y)
    os.makedirs(directory, exist_ok=True)
    dest = os.path.join(directory, f"{x}{ext}")
    temporary = dest + ".partial"
    with open(temporary, "wb") as handle:
        handle.write(data)
    os.replace(temporary, dest)
    return True


def faa_url(service: str, zoom: int, y: int, x: int) -> str:
    return _FAA_URL.format(service=service, z=zoom, y=y, x=x)


def osm_url(zoom: int, y: int, x: int) -> str:
    return _OSM_URL.format(z=zoom, x=x, y=y)


def http_bytes(url: str, timeout: float = 20, opener=None):
    """Return ('ok', body), ('empty', b''), or ('error', b'')."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    open_url = urllib.request.urlopen if opener is None else opener
    try:
        with open_url(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return "empty", b""
        return "error", b""
    except (urllib.error.URLError, TimeoutError, OSError):
        return "error", b""
    if status != 200:
        return "error", body
    return "ok", body


def _parse_index(service: str, z_text, y_text, x_text):
    if service not in SERVICES:
        return None
    if not all(str(part).isdigit() for part in (z_text, y_text, x_text)):
        return None
    zoom, y, x = int(z_text), int(y_text), int(x_text)
    if zoom > 22:
        return None
    limit = 2 ** zoom
    if y >= limit or x >= limit:
        return None
    return zoom, y, x


def upstream_allowed() -> bool:
    return time.monotonic() >= _upstream_blocked_until


def block_upstream(seconds: float = 30) -> None:
    global _upstream_blocked_until
    with _upstream_lock:
        _upstream_blocked_until = time.monotonic() + seconds


def reset_upstream() -> None:
    global _upstream_blocked_until
    with _upstream_lock:
        _upstream_blocked_until = 0.0


def open_tile(service: str, z_text, y_text, x_text, root=None, opener=None, environ=None):
    """Return (bytes, content_type) for a stored tile, fetching one miss when allowed."""
    parsed = _parse_index(service, z_text, y_text, x_text)
    if parsed is None:
        return None
    zoom, y, x = parsed
    directory = chart_tile_root(environ=environ) if root is None else root
    path = stored_tile_path(directory, service, zoom, y, x)
    if path is not None:
        with open(path, "rb") as handle:
            data = handle.read()
        content_type = _content_type(data)
        if content_type is None:
            return None
        return data, content_type
    if tile_is_empty(directory, service, zoom, y, x):
        return None
    if not fetch_enabled(environ):
        return None
    if not upstream_allowed():
        return None
    url = osm_url(zoom, y, x) if service == "osm" else faa_url(service, zoom, y, x)
    status, body = http_bytes(url, timeout=2 if service == "osm" else 15, opener=opener)
    if status != "ok":
        block_upstream()
        return None
    content_type = _content_type(body)
    if service != "osm" and not is_jpeg(body):
        mark_empty(directory, service, zoom, y, x)
        return None
    if content_type is None or not store_tile(directory, service, zoom, y, x, body):
        return None
    return body, content_type


def download_faa(root: str, lat: float, lon: float, radius_km: float, opener=None) -> dict:
    """Save JPEG chart tiles. A placeholder PNG is an empty level, not a failure."""
    min_lat, max_lat, min_lon, max_lon = box_around(lat, lon, radius_km)
    summary = {}
    for service, (z0, z1) in FAA_ZOOMS.items():
        tiles = []
        for zoom in range(z0, z1 + 1):
            tiles.extend((zoom, y, x) for x, y in iter_tiles(min_lat, max_lat, min_lon, max_lon, zoom))
        saved = skipped = empty = failed = 0
        total = len(tiles)
        print(f"{service} z{z0}-{z1}: {total} tiles", flush=True)
        for index, (zoom, y, x) in enumerate(tiles, start=1):
            if stored_tile_path(root, service, zoom, y, x) is not None or tile_is_empty(
                root, service, zoom, y, x
            ):
                skipped += 1
            else:
                status, body = http_bytes(faa_url(service, zoom, y, x), opener=opener)
                if status == "empty" or (status == "ok" and not is_jpeg(body)):
                    mark_empty(root, service, zoom, y, x)
                    empty += 1
                elif status != "ok" or not store_tile(root, service, zoom, y, x, body):
                    failed += 1
                else:
                    saved += 1
            if index == total or index % 25 == 0:
                print(
                    f"{service} {index}/{total} saved {saved} skipped {skipped} empty {empty} failed {failed}",
                    flush=True,
                )
        summary[service] = {
            "saved": saved,
            "skipped": skipped,
            "empty": empty,
            "failed": failed,
        }
    return summary


def main(argv=None) -> int:
    from site_config import load_center

    parser = argparse.ArgumentParser(description="Download FAA chart tiles for offline use")
    parser.add_argument("--radius-km", type=float, default=DEFAULT_RADIUS_KM)
    parser.add_argument("--root", default=None)
    args = parser.parse_args(argv)
    if not math.isfinite(args.radius_km) or args.radius_km <= 0 or args.radius_km > 80:
        print("chart_tiles: radius must be between 0 and 80 km", flush=True)
        return 1
    lat, lon = load_center()
    root = args.root or chart_tile_root()
    print(f"chart tiles: {root}", flush=True)
    print(f"center {lat:.5f}, {lon:.5f}, radius {args.radius_km:g} km", flush=True)
    summary = download_faa(root, lat, lon, args.radius_km)
    failed = sum(item["failed"] for item in summary.values())
    for service, item in summary.items():
        print(
            f"{service}: saved {item['saved']}, skipped {item['skipped']}, "
            f"empty {item['empty']}, failed {item['failed']}",
            flush=True,
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
