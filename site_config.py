"""Microphone site center from config.yaml. Stdlib only."""

from __future__ import annotations

import os

_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
_REQUIRED = ("center_lat", "center_lon")


def load_center(path: str | None = None) -> tuple[float, float]:
    """Return (lat, lon). A missing or non-numeric file names its path."""
    config_path = _CONFIG_PATH if path is None else path
    if not os.path.isfile(config_path):
        raise FileNotFoundError(f"site config missing: {config_path}")
    values = {}
    with open(config_path, encoding="utf-8") as handle:
        for line in handle:
            text = line.split("#", 1)[0].strip()
            if not text:
                continue
            if ":" not in text:
                raise ValueError(f"invalid site config {config_path}: {text}")
            key, raw = text.split(":", 1)
            key = key.strip()
            try:
                values[key] = float(raw.strip())
            except ValueError as exc:
                raise ValueError(f"invalid site config {config_path}: {key}") from exc
    missing = [key for key in _REQUIRED if key not in values]
    if missing:
        raise ValueError(f"invalid site config {config_path}: missing {missing[0]}")
    return values["center_lat"], values["center_lon"]


CENTER_LAT, CENTER_LON = load_center()
