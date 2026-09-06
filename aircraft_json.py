"""Best-effort readsb aircraft.json poller."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from sbs import normalize_icao24

FetchFn = Callable[[str], dict[str, Any]]


def is_url(source: str) -> bool:
    parsed = urlparse(source)
    return parsed.scheme in ("http", "https")


def load_aircraft_json(source: str, timeout_s: float = 2.0) -> dict[str, Any]:
    if is_url(source):
        with urllib.request.urlopen(source, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    else:
        with open(source, encoding="utf-8") as handle:
            payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("aircraft.json must be an object")
    return payload


def index_by_icao24(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for ac in payload.get("aircraft") or []:
        if not isinstance(ac, dict):
            continue
        ident = normalize_icao24(str(ac.get("hex") or ""))
        if ident is None:
            continue
        out[ident.icao24] = ac
    return out


class AircraftJsonPoller:
    def __init__(
        self,
        candidates: tuple[str, ...],
        fetch: FetchFn = load_aircraft_json,
        interval_s: float = 1.0,
    ) -> None:
        self.candidates = candidates
        self.fetch = fetch
        self.interval_s = interval_s
        self._lock = threading.Lock()
        self._payload: Optional[dict[str, Any]] = None
        self._source: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def poll_once(self) -> Optional[dict[str, Any]]:
        order = list(self.candidates)
        if self._source and self._source in order:
            order.remove(self._source)
            order.insert(0, self._source)
        last_error: Optional[Exception] = None
        for source in order:
            try:
                payload = self.fetch(source)
            except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
                last_error = exc
                continue
            with self._lock:
                self._payload = payload
                self._source = source
            return payload
        _ = last_error
        return None

    def latest(self) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._payload

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.interval_s)
