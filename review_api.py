"""Localhost review API and visual console for training takes.

Reads the catalog and the WAV next to it. Posting a verdict writes the reviews
table only and does not rewrite sbs_lines or derived. Binds 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import urllib.parse
import wave
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import chart_tiles
from catalog import DATA_RECORDING_DIR, Catalog, resolve_db_path
from console_tracks import (
    Pcm16Wav,
    backfill_closest_metrics,
    layer_list,
    overview_tracks,
    track_payload,
)
from nasr_airways import airways_in_box, nasr_directory

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_TIME_ZONE = "America/New_York"
VERDICTS = frozenset({"good", "bad", "unsure"})
_MAX_BODY = 65536
_MAX_TRACK_IDS = 100
CONSOLE_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "console", "index.html")


class WavPathError(Exception):
    def __init__(self, status: int):
        self.status = status


def resolve_time_zone(environ=None) -> str:
    env = os.environ if environ is None else environ
    value = str(env.get("MOTORID_TIME_ZONE") or "").strip()
    if not value:
        value = DEFAULT_TIME_ZONE
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid MOTORID_TIME_ZONE: {value}") from exc
    return value


def resolve_wav(catalog_dir: str, wav_path) -> str:
    """Resolve a stored wav_path under catalog_dir, or under the SSD directory."""
    if wav_path is None:
        raise WavPathError(404)
    text = str(wav_path).strip()
    if not text:
        raise WavPathError(404)
    if os.path.isabs(text):
        return _resolve_data_wav(text)
    parts = text.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        raise WavPathError(403)
    root = os.path.realpath(catalog_dir)
    candidate = os.path.realpath(os.path.join(root, *parts))
    try:
        inside = os.path.commonpath([root, candidate]) == root
    except ValueError:
        inside = False
    if not inside:
        raise WavPathError(403)
    if not os.path.isfile(candidate):
        raise WavPathError(404)
    return candidate


def _resolve_data_wav(text: str) -> str:
    parts = text.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        raise WavPathError(403)
    root = os.path.realpath(DATA_RECORDING_DIR)
    if not os.path.isdir(root):
        raise WavPathError(403)
    candidate = os.path.realpath(text)
    try:
        inside = os.path.commonpath([root, candidate]) == root and candidate != root
    except ValueError:
        inside = False
    if not inside:
        raise WavPathError(403)
    if not os.path.isfile(candidate):
        raise WavPathError(404)
    return candidate


def _attachment_disposition(path: str) -> str:
    """Build a single-line attachment header from a resolved WAV path."""
    name = os.path.basename(path)
    cleaned = "".join(
        ch for ch in name if ch.isprintable() and ch not in '"\\'
    ).strip()
    if not cleaned or cleaned in {".", ".."}:
        cleaned = "audio.wav"
    return f'attachment; filename="{cleaned}"'


def _flag(value):
    if value is None:
        return None
    return bool(value)


def _summary(row: dict) -> dict:
    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "icao24": row["icao24"],
        "wav_path": row["wav_path"],
        "audio_duration_s": row["audio_duration_s"],
        "audio_mean": row["audio_mean"],
        "audio_range": row["audio_range"],
        "manufacturer": row["manufacturer"],
        "model": row["model"],
        "submodel": row["submodel"],
        "icao_type": row["icao_type"],
        "callsign": row["callsign"],
        "reg": row["reg"],
        "lookup_hit": _flag(row["lookup_hit"]),
        "has_snapshot": bool(row["has_snapshot"]),
        "note": row["note"],
        "closest_distance_km": row["closest_distance_km"],
        "closest_altitude_ft": row["closest_altitude_ft"],
        "serial_number": row["serial_number"],
        "n_engines": row["n_engines"],
        "tc_data_sheet": row["tc_data_sheet"],
        "engine_manufacturer": row["engine_manufacturer"],
        "engine_model": row["engine_model"],
        "engine_type": row["engine_type"],
        "engine_thrust_lb": row["engine_thrust_lb"],
        "engine_horsepower": row["engine_horsepower"],
        "registry_hit": bool(row["registry_hit"]),
        "verdict": row["verdict"],
        "seen_before": bool(row.get("seen_before")),
        "prior_count": int(row.get("prior_count") or 0),
        "prior_started_at": row.get("prior_started_at"),
    }


def _http_url(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    lowered = text.lower()
    if lowered.startswith("https://") or lowered.startswith("http://"):
        return text
    return None


def _detail(row: dict, stcs=None, aircraft=None) -> dict:
    body = _summary(row)
    body["reviewed_at"] = row["reviewed_at"]
    body["enthusiast_type"] = row.get("enthusiast_type")
    body["stcs"] = [] if stcs is None else stcs
    photo = aircraft if isinstance(aircraft, dict) else {}
    body["url_photo"] = _http_url(photo.get("url_photo"))
    body["url_photo_thumbnail"] = _http_url(photo.get("url_photo_thumbnail"))
    return body


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ReviewHandler(BaseHTTPRequestHandler):
    catalog: Catalog
    catalog_dir: str
    time_zone: str

    def do_GET(self) -> None:
        parts, query = _split(self.path)
        if not parts:
            self._page()
            return
        if len(parts) == 5 and parts[0] == "tiles":
            self._tile(parts[1], parts[2], parts[3], parts[4])
            return
        if parts == ["tracks"]:
            self._tracks(query)
            return
        if parts == ["layers"]:
            self._layers(query)
            return
        if parts == ["airways"]:
            self._airways(query)
            return
        if parts == ["takes"]:
            self._list(query)
            return
        if len(parts) == 2 and parts[0] == "takes":
            take_id = _take_id(parts[1])
            if take_id is None:
                self._json(404, {"error": "take not found"})
                return
            self._detail_route(take_id)
            return
        if len(parts) == 3 and parts[0] == "takes":
            take_id = _take_id(parts[1])
            if take_id is None:
                self._json(404, {"error": "take not found"})
                return
            action = parts[2]
            if action == "sbs":
                self._sbs(take_id)
            elif action == "snapshot":
                self._snapshot(take_id)
            elif action == "audio":
                self._audio(take_id)
            elif action == "track":
                self._track(take_id)
            elif action == "play":
                self._play(take_id)
            else:
                self._json(404, {"error": "not found"})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        parts, _query = _split(self.path)
        if len(parts) != 3 or parts[0] != "takes" or parts[2] != "verdict":
            self._json(404, {"error": "not found"})
            return
        take_id = _take_id(parts[1])
        if take_id is None:
            self._json(404, {"error": "take not found"})
            return
        payload = self._read_json()
        if payload is None:
            return
        verdict = payload.get("verdict")
        if verdict not in VERDICTS:
            self._json(400, {"error": "verdict must be good, bad, or unsure"})
            return
        note = payload.get("note")
        if note is not None and not isinstance(note, str):
            self._json(400, {"error": "note must be a string"})
            return
        try:
            row = self.catalog.replace_review(take_id, verdict, note, _utc_now())
        except KeyError:
            self._json(404, {"error": "take not found"})
            return
        self._json(200, row)

    def _list(self, query) -> None:
        raw = query.get("limit", ["50"])
        try:
            limit = int(raw[0])
        except (TypeError, ValueError):
            limit = 0
        if limit < 1:
            self._json(400, {"error": "limit must be a positive integer"})
            return
        rows = self.catalog.list_review_rows(limit)
        changed = backfill_closest_metrics(self.catalog, rows)
        if changed:
            rows = self.catalog.list_review_rows(limit)
        self._json(
            200,
            {
                "takes": [_summary(row) for row in rows],
                "total": self.catalog.take_count(),
                "time_zone": self.time_zone,
            },
        )

    def _detail_route(self, take_id: int) -> None:
        row = self.catalog.review_row(take_id)
        if row is None:
            self._json(404, {"error": "take not found"})
            return
        aircraft = self.catalog.cached_aircraft(row["icao24"])
        self._json(200, _detail(row, self.catalog.stcs_for_hex(row["icao24"]), aircraft))

    def _sbs(self, take_id: int) -> None:
        if self.catalog.review_row(take_id) is None:
            self._json(404, {"error": "take not found"})
            return
        lines = [item["raw"] for item in self.catalog.sbs_lines(take_id)]
        self._json(200, {"lines": lines})

    def _snapshot(self, take_id: int) -> None:
        if self.catalog.review_row(take_id) is None:
            self._json(404, {"error": "take not found"})
            return
        snap = self.catalog.snapshot(take_id)
        if snap is None:
            self._json(404, {"error": "snapshot not found"})
            return
        self._json(200, snap["payload"])

    def _page(self) -> None:
        if not os.path.isfile(CONSOLE_PAGE):
            self._json(404, {"error": "not found"})
            return
        with open(CONSOLE_PAGE, "rb") as handle:
            body = handle.read()
        self._bytes(200, body, "text/html; charset=utf-8")

    def _layers(self, query) -> None:
        take_id = _query_take_id(query)
        if take_id is None:
            self._json(400, {"error": "take_id must be a positive integer"})
            return
        payload = layer_list(self.catalog, take_id)
        if payload is None:
            self._json(404, {"error": "take not found"})
            return
        self._json(200, payload)

    def _tracks(self, query) -> None:
        ids = _track_ids(query)
        if ids is None:
            self._json(400, {"error": "ids must be 1 to 100 positive integers"})
            return
        self._json(200, overview_tracks(self.catalog, ids))

    def _track(self, take_id: int) -> None:
        payload = track_payload(self.catalog, take_id)
        if payload is None:
            self._json(404, {"error": "take not found"})
            return
        self._json(200, payload)

    def _airways(self, query) -> None:
        directory = nasr_directory()
        if directory is None:
            self._json(200, {"available": False, "segments": []})
            return
        box = _query_box(query)
        if box is None:
            self._json(400, {"error": "min_lat, max_lat, min_lon, and max_lon are required"})
            return
        level = query.get("level", ["low"])[0]
        if level not in ("low", "all"):
            self._json(400, {"error": "level must be low or all"})
            return
        try:
            segments = airways_in_box(directory, *box, level)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        if segments is None:
            self._json(200, {"available": False, "segments": []})
            return
        self._json(200, {"available": True, "level": level, "segments": segments})

    def _wav_file(self, take_id: int):
        row = self.catalog.review_row(take_id)
        if row is None:
            self._json(404, {"error": "take not found"})
            return None
        try:
            return resolve_wav(self.catalog_dir, row["wav_path"])
        except WavPathError as exc:
            if exc.status == 403:
                self._json(403, {"error": "path not allowed"})
            else:
                self._json(404, {"error": "audio not found"})
            return None

    def _audio(self, take_id: int) -> None:
        path = self._wav_file(take_id)
        if path is None:
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Disposition", _attachment_disposition(path))
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _play(self, take_id: int) -> None:
        path = self._wav_file(take_id)
        if path is None:
            return
        try:
            stream = Pcm16Wav(path)
        except (wave.Error, EOFError):
            self._json(500, {"error": "audio not playable"})
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(stream.content_length))
            self.end_headers()
            for chunk in stream:
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (wave.Error, EOFError):
            return
        finally:
            stream.close()

    def _read_json(self):
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._json(400, {"error": "expected a JSON object"})
            return None
        if length < 0 or length > _MAX_BODY:
            self._json(400, {"error": "expected a JSON object"})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "expected a JSON object"})
            return None
        if not isinstance(payload, dict):
            self._json(400, {"error": "expected a JSON object"})
            return None
        return payload

    def _bytes(self, status: int, body: bytes, content_type: str, headers=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _tile(self, service: str, z_text: str, y_text: str, x_text: str) -> None:
        opened = chart_tiles.open_tile(service, z_text, y_text, x_text)
        if opened is None:
            self._json(404, {"error": "tile not found"})
            return
        body, content_type = opened
        self._bytes(200, body, content_type, {"Cache-Control": "public, max-age=86400"})

    def _json(self, status: int, payload) -> None:
        self._bytes(status, json.dumps(payload).encode("utf-8"), "application/json")


def _split(path: str):
    parsed = urllib.parse.urlsplit(path)
    parts = [part for part in parsed.path.split("/") if part]
    query = urllib.parse.parse_qs(parsed.query)
    return parts, query


def _take_id(text: str):
    if not text.isdigit():
        return None
    return int(text)


def _track_ids(query):
    raw_values = query.get("ids")
    if not raw_values:
        return None
    text = str(raw_values[0]).strip()
    if not text:
        return None
    parts = [part.strip() for part in text.split(",")]
    if not parts or len(parts) > _MAX_TRACK_IDS:
        return None
    ids = []
    for part in parts:
        if not part.isdigit():
            return None
        take_id = int(part)
        if take_id < 1:
            return None
        ids.append(take_id)
    return ids


def _query_take_id(query):
    raw = query.get("take_id", [None])[0]
    if raw is None or not str(raw).isdigit() or int(raw) < 1:
        return None
    return int(raw)


def _query_box(query):
    keys = ("min_lat", "max_lat", "min_lon", "max_lon")
    values = []
    for key in keys:
        raw = query.get(key, [None])[0]
        if raw is None:
            return None
        try:
            values.append(float(raw))
        except ValueError:
            return None
    return tuple(values)


def make_server(
    catalog: Catalog,
    host: str = LOOPBACK,
    port: int = DEFAULT_PORT,
    time_zone=None,
):
    if host != LOOPBACK:
        raise ValueError("review API binds 127.0.0.1 only")
    catalog_dir = os.path.dirname(os.path.abspath(catalog.path))
    configured_time_zone = (
        resolve_time_zone()
        if time_zone is None
        else resolve_time_zone({"MOTORID_TIME_ZONE": time_zone})
    )

    class BoundReviewHandler(ReviewHandler):
        pass

    BoundReviewHandler.catalog = catalog
    BoundReviewHandler.catalog_dir = catalog_dir
    BoundReviewHandler.time_zone = configured_time_zone
    server = ThreadingHTTPServer((host, port), BoundReviewHandler)
    bound_host = server.server_address[0]
    if bound_host != LOOPBACK:
        server.server_close()
        raise ValueError("review API binds 127.0.0.1 only")
    return server


def _sigterm_as_interrupt(_signum, _frame):
    """systemctl stop sends SIGTERM. Treat it like Ctrl+C so cleanup runs."""
    raise KeyboardInterrupt


def main(argv=None) -> int:
    signal.signal(signal.SIGTERM, _sigterm_as_interrupt)
    parser = argparse.ArgumentParser(description="Localhost take review API")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    catalog = Catalog(resolve_db_path())
    server = make_server(catalog, LOOPBACK, args.port)
    host, port = server.server_address
    print(f"listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
        catalog.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
