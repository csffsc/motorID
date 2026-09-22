"""Localhost review API for training takes.

Reads the catalog and the WAV next to it. Posting a verdict writes the reviews
table only and does not rewrite sbs_lines or derived. Binds 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from catalog import Catalog, resolve_db_path

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
VERDICTS = frozenset({"good", "bad", "unsure"})
_MAX_BODY = 65536


class WavPathError(Exception):
    def __init__(self, status: int):
        self.status = status


def resolve_wav(catalog_dir: str, wav_path) -> str:
    """Resolve a stored wav_path under catalog_dir, or refuse it."""
    if wav_path is None:
        raise WavPathError(404)
    text = str(wav_path).strip()
    if not text or os.path.isabs(text):
        raise WavPathError(404 if not text else 403)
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


def _summary(row: dict) -> dict:
    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "icao24": row["icao24"],
        "wav_path": row["wav_path"],
        "audio_mean": row["audio_mean"],
        "audio_range": row["audio_range"],
        "manufacturer": row["manufacturer"],
        "model": row["model"],
        "submodel": row["submodel"],
        "icao_type": row["icao_type"],
        "verdict": row["verdict"],
    }


def _detail(row: dict) -> dict:
    body = _summary(row)
    body["callsign"] = row["callsign"]
    body["reg"] = row["reg"]
    body["lookup_hit"] = bool(row["lookup_hit"])
    body["has_snapshot"] = bool(row["has_snapshot"])
    body["note"] = row["note"]
    body["reviewed_at"] = row["reviewed_at"]
    return body


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ReviewHandler(BaseHTTPRequestHandler):
    catalog: Catalog
    catalog_dir: str

    def do_GET(self) -> None:
        parts, query = _split(self.path)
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
        self._json(200, {"takes": [_summary(row) for row in rows]})

    def _detail_route(self, take_id: int) -> None:
        row = self.catalog.review_row(take_id)
        if row is None:
            self._json(404, {"error": "take not found"})
            return
        self._json(200, _detail(row))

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

    def _audio(self, take_id: int) -> None:
        row = self.catalog.review_row(take_id)
        if row is None:
            self._json(404, {"error": "take not found"})
            return
        try:
            path = resolve_wav(self.catalog_dir, row["wav_path"])
        except WavPathError as exc:
            if exc.status == 403:
                self._json(403, {"error": "path not allowed"})
            else:
                self._json(404, {"error": "audio not found"})
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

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

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _split(path: str):
    parsed = urllib.parse.urlsplit(path)
    parts = [part for part in parsed.path.split("/") if part]
    query = urllib.parse.parse_qs(parsed.query)
    return parts, query


def _take_id(text: str):
    if not text.isdigit():
        return None
    return int(text)


def make_server(catalog: Catalog, host: str = LOOPBACK, port: int = DEFAULT_PORT):
    if host != LOOPBACK:
        raise ValueError("review API binds 127.0.0.1 only")
    catalog_dir = os.path.dirname(os.path.abspath(catalog.path))

    class BoundReviewHandler(ReviewHandler):
        pass

    BoundReviewHandler.catalog = catalog
    BoundReviewHandler.catalog_dir = catalog_dir
    server = ThreadingHTTPServer((host, port), BoundReviewHandler)
    bound_host = server.server_address[0]
    if bound_host != LOOPBACK:
        server.server_close()
        raise ValueError("review API binds 127.0.0.1 only")
    return server


def main(argv=None) -> int:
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
