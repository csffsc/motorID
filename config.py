from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

DEFAULT_PORT = 30003
DEFAULT_FENCE_LAT = 42.52862
DEFAULT_FENCE_LON = -71.34803
DEFAULT_RADIUS_KM = 8.8
DEFAULT_ALT_BARO_MAX_FT = 7500.0
DEFAULT_IDLE_SECONDS = 90
DEFAULT_OUTPUT_DIR = "recordings"
DEFAULT_SAMPLE_RATE_HZ = 32000
CONFIG_FILENAME = "motorid.yaml"


def default_host(platform: str | None = None) -> str:
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return "sdrpi"
    return "localhost"


def default_record_enabled(platform: str | None = None) -> bool:
    plat = sys.platform if platform is None else platform
    return plat != "darwin"


def _env_flag(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ReadsbConfig:
    host: str
    port: int


@dataclass(frozen=True)
class GeofenceSettings:
    lat: float
    lon: float
    radius_km: float
    alt_baro_max_ft: float


@dataclass(frozen=True)
class RecordSettings:
    enabled: bool
    idle_seconds: int
    output_dir: str
    sample_rate_hz: int


@dataclass(frozen=True)
class MotoridConfig:
    readsb: ReadsbConfig
    geofence: GeofenceSettings
    record: RecordSettings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Watch an SBS-1 stream and capture audio on geofence enter."
    )
    parser.add_argument("--config", help="Path to motorid YAML config")
    parser.add_argument("--host", help="readsb/dump1090 SBS-1 host")
    parser.add_argument("--port", type=int, help="readsb/dump1090 SBS-1 port")
    parser.add_argument("--lat", type=float, help="Geofence center latitude")
    parser.add_argument("--lon", type=float, help="Geofence center longitude")
    parser.add_argument("--radius-km", type=float, dest="radius_km", help="Geofence radius km")
    parser.add_argument(
        "--alt-max-ft",
        type=float,
        dest="alt_max_ft",
        help="Max barometric altitude in feet",
    )
    parser.add_argument(
        "--idle-seconds",
        type=int,
        dest="idle_seconds",
        help="Seconds of no new capture-enter before the session ends",
    )
    parser.add_argument("--output-dir", dest="output_dir", help="WAV and sidecar directory")
    parser.add_argument(
        "--record",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Start the mic for a capture session (default: on Linux, off macOS)",
    )
    return parser


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Config {path} must be a mapping")
    return loaded


def _resolve_config_path(
    args: argparse.Namespace,
    search_dirs: list[Path] | None,
) -> Path | None:
    if args.config:
        path = Path(args.config).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Config file not found: {path}")
        return path
    dirs = search_dirs
    if dirs is None:
        dirs = [Path(__file__).resolve().parent, Path.cwd()]
    for directory in dirs:
        candidate = directory / CONFIG_FILENAME
        if candidate.is_file():
            return candidate
    return None


def load_config(
    argv: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
    platform: str | None = None,
    search_dirs: list[Path] | None = None,
) -> MotoridConfig:
    argv_list = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if environ is None else environ
    args = build_parser().parse_args(argv_list)

    host = default_host(platform)
    port = DEFAULT_PORT
    lat = DEFAULT_FENCE_LAT
    lon = DEFAULT_FENCE_LON
    radius_km = DEFAULT_RADIUS_KM
    alt_max_ft = DEFAULT_ALT_BARO_MAX_FT
    record_enabled = default_record_enabled(platform)
    idle_seconds = DEFAULT_IDLE_SECONDS
    output_dir = DEFAULT_OUTPUT_DIR
    sample_rate_hz = DEFAULT_SAMPLE_RATE_HZ

    yaml_path = _resolve_config_path(args, search_dirs)
    if yaml_path is not None:
        data = _load_yaml(yaml_path)
        readsb = _mapping(data.get("readsb"))
        geofence = _mapping(data.get("geofence"))
        record = _mapping(data.get("record"))
        if "host" in readsb and readsb["host"] is not None:
            host = str(readsb["host"])
        if "port" in readsb and readsb["port"] is not None:
            port = int(readsb["port"])
        if "lat" in geofence and geofence["lat"] is not None:
            lat = float(geofence["lat"])
        if "lon" in geofence and geofence["lon"] is not None:
            lon = float(geofence["lon"])
        if "radius_km" in geofence and geofence["radius_km"] is not None:
            radius_km = float(geofence["radius_km"])
        if "alt_baro_max_ft" in geofence and geofence["alt_baro_max_ft"] is not None:
            alt_max_ft = float(geofence["alt_baro_max_ft"])
        if "enabled" in record and record["enabled"] is not None:
            record_enabled = bool(record["enabled"])
        if "idle_seconds" in record and record["idle_seconds"] is not None:
            idle_seconds = int(record["idle_seconds"])
        if "output_dir" in record and record["output_dir"] is not None:
            output_dir = str(record["output_dir"])
        if "sample_rate_hz" in record and record["sample_rate_hz"] is not None:
            sample_rate_hz = int(record["sample_rate_hz"])

    dump_host = env.get("DUMP1090_HOST")
    if dump_host:
        host = dump_host
    dump_port = env.get("DUMP1090_PORT")
    if dump_port:
        port = int(dump_port)
    record_env = env.get("MOTORID_RECORD")
    if record_env is not None and record_env != "":
        record_enabled = _env_flag(record_env)

    if args.host is not None:
        host = args.host
    if args.port is not None:
        port = args.port
    if args.lat is not None:
        lat = args.lat
    if args.lon is not None:
        lon = args.lon
    if args.radius_km is not None:
        radius_km = args.radius_km
    if args.alt_max_ft is not None:
        alt_max_ft = args.alt_max_ft
    if args.idle_seconds is not None:
        idle_seconds = args.idle_seconds
    if args.output_dir is not None:
        output_dir = args.output_dir
    if args.record is not None:
        record_enabled = args.record

    return MotoridConfig(
        readsb=ReadsbConfig(host=host, port=port),
        geofence=GeofenceSettings(
            lat=lat,
            lon=lon,
            radius_km=radius_km,
            alt_baro_max_ft=alt_max_ft,
        ),
        record=RecordSettings(
            enabled=record_enabled,
            idle_seconds=idle_seconds,
            output_dir=output_dir,
            sample_rate_hz=sample_rate_hz,
        ),
    )
