import io
import json
import os
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave

from catalog import Catalog
from console_tracks import backfill_closest_metrics, flight_line, path_rollup
from geofence import FENCE_CENTER_LAT, FENCE_CENTER_LON
from review_api import make_server


def _raw_bytes(catalog, take_id):
    conn = sqlite3.connect(catalog.path)
    try:
        rows = conn.execute(
            "SELECT raw FROM sbs_lines WHERE take_id=? ORDER BY id",
            (take_id,),
        ).fetchall()
    finally:
        conn.close()
    return tuple(row[0].encode("utf-8") for row in rows)


def _write_csv(directory, name, header, rows):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(",".join(header) + "\n")
        for row in rows:
            handle.write(",".join(row) + "\n")
    return path


def _nasr_fixture(directory):
    _write_csv(
        directory,
        "FIX_BASE.csv",
        ["FIX_ID", "LAT_DECIMAL", "LONG_DECIMAL"],
        [
            ["ALPHA", "42.530", "-71.350"],
            ["BRAVO", "42.540", "-71.340"],
        ],
    )
    _write_csv(
        directory,
        "NAV_BASE.csv",
        ["NAV_ID", "STATE_CODE", "LAT_DECIMAL", "LONG_DECIMAL"],
        [["BOS", "MA", "42.535", "-71.345"]],
    )
    _write_csv(
        directory,
        "AWY_BASE.csv",
        ["AWY_ID", "AWY_LOCATION", "AIRWAY_STRING"],
        [
            ["V1", "C", "ALPHA BRAVO"],
            ["J5", "C", "ALPHA BOS"],
            ["V2", "C", "ALPHA BRAVO"],
            ["V3", "C", "ALPHA NOWHERE"],
        ],
    )
    seg_header = [
        "AWY_LOCATION",
        "AWY_ID",
        "POINT_SEQ",
        "FROM_POINT",
        "FROM_PT_TYPE",
        "STATE_CODE",
        "TO_POINT",
        "MAG_COURSE",
        "AWY_SEG_GAP_FLAG",
        "GPS_MIN_ENROUTE_ALT",
        "MIN_ENROUTE_ALT",
    ]
    _write_csv(
        directory,
        "AWY_SEG_ALT.csv",
        seg_header,
        [
            ["C", "V1", "10", "ALPHA", "RP", "MA", "BRAVO", "90.00", "N", "3000", ""],
            ["C", "J5", "10", "ALPHA", "RP", "MA", "BOS", "180.00", "N", "18000", ""],
            ["C", "V2", "10", "ALPHA", "RP", "MA", "BRAVO", "90.00", "Y", "3000", ""],
            ["C", "V3", "10", "ALPHA", "RP", "MA", "NOWHERE", "45.00", "N", "4000", ""],
        ],
    )


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self._env = {
            key: os.environ.get(key) for key in ("MOTORID_JOIN_DB", "MOTORID_NASR")
        }
        os.environ.pop("MOTORID_JOIN_DB", None)
        os.environ.pop("MOTORID_NASR", None)
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))
        self.httpd = make_server(self.catalog, "127.0.0.1", 0)
        host, port = self.httpd.server_address
        self.base = f"http://{host}:{port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((host, port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.01)
        else:
            self.fail(f"review API did not listen on {host}:{port}")

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.catalog.close()
        self._dir.cleanup()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def request(self, method, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read(), resp.headers.get_content_type()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get_content_type()

    def _open_position_take(self):
        take_id = self.catalog.open_take("ac90a8", "2026-09-22T04:00:00+00:00", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            take_id,
            [
                {
                    "recv_at": "2026-09-22T04:00:00+00:00",
                    "raw": "MSG,3,first",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": "42.5300",
                        "lon": "-71.3500",
                        "altitude": "1200",
                        "track": "180",
                        "ground_speed": "90",
                    },
                },
                {
                    "recv_at": "2026-09-22T04:00:10+00:00",
                    "raw": "MSG,1,no-position",
                    "msg_type": "1",
                    "parsed": {"msg_type": "1", "callsign": "N123"},
                },
                {
                    "recv_at": "2026-09-22T04:00:30+00:00",
                    "raw": "MSG,3,second",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": "42.5310",
                        "lon": "-71.3490",
                        "altitude": "1300",
                    },
                },
                {
                    "recv_at": "2026-09-22T04:02:00+00:00",
                    "raw": "MSG,3,third",
                    "msg_type": "3",
                    "parsed": {"msg_type": "3", "lat": "42.5400", "lon": "-71.3400"},
                },
            ],
        )
        return take_id

    def test_backfills_legacy_closest_metrics_once(self):
        valid_id = self.catalog.open_take("ac90a8", "valid", 4.0, 10000)
        malformed_id = self.catalog.open_take("a12f75", "malformed", 4.0, 10000)
        ready_id = self.catalog.open_take("a12ae4", "ready", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            valid_id,
            [
                {
                    "recv_at": "valid-1",
                    "raw": "valid-farther-lower",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(FENCE_CENTER_LAT + 0.01),
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": "400",
                    },
                },
                {
                    "recv_at": "valid-2",
                    "raw": "valid-closest",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(FENCE_CENTER_LAT),
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": "2800",
                    },
                },
            ],
        )
        self.catalog.insert_sbs_lines(
            malformed_id,
            [
                {
                    "recv_at": "malformed-1",
                    "raw": "blank-altitude",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(FENCE_CENTER_LAT),
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": None,
                    },
                },
                {
                    "recv_at": "malformed-2",
                    "raw": "malformed-position",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": "not-a-latitude",
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": "100",
                    },
                },
            ],
        )
        self.catalog.insert_sbs_lines(
            ready_id,
            [
                {
                    "recv_at": "ready-1",
                    "raw": "ready-valid-position",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(FENCE_CENTER_LAT),
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": "5000",
                    },
                },
            ],
        )
        self.catalog.mark_closest_metrics_ready(ready_id)
        raw_before = {
            take_id: _raw_bytes(self.catalog, take_id)
            for take_id in (valid_id, malformed_id, ready_id)
        }

        changed = backfill_closest_metrics(
            self.catalog,
            self.catalog.list_review_rows(50),
        )

        self.assertEqual(changed, 2)
        valid = self.catalog.take(valid_id)
        self.assertAlmostEqual(valid["closest_distance_km"], 0.0)
        self.assertEqual(valid["closest_altitude_ft"], 2800)
        self.assertEqual(valid["closest_metrics_ready"], 1)
        malformed = self.catalog.take(malformed_id)
        self.assertIsNone(malformed["closest_distance_km"])
        self.assertIsNone(malformed["closest_altitude_ft"])
        self.assertEqual(malformed["closest_metrics_ready"], 1)
        ready = self.catalog.take(ready_id)
        self.assertIsNone(ready["closest_distance_km"])
        self.assertIsNone(ready["closest_altitude_ft"])
        self.assertEqual(ready["closest_metrics_ready"], 1)
        for take_id, before in raw_before.items():
            self.assertEqual(_raw_bytes(self.catalog, take_id), before)
        self.assertEqual(
            backfill_closest_metrics(
                self.catalog,
                self.catalog.list_review_rows(50),
            ),
            0,
        )

    def test_backfill_logs_one_take_failure_and_continues(self):
        valid_id = self.catalog.open_take("a12f75", "valid", 4.0, 10000)
        failed_id = self.catalog.open_take("ac90a8", "failed", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            valid_id,
            [
                {
                    "recv_at": "valid",
                    "raw": "valid",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(FENCE_CENTER_LAT),
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": "3000",
                    },
                },
            ],
        )
        rows = self.catalog.list_review_rows(50)
        raw_before = _raw_bytes(self.catalog, valid_id)
        original_sbs_lines = self.catalog.sbs_lines

        def isolated_failure(take_id):
            if take_id == failed_id:
                raise RuntimeError("broken archived row")
            return original_sbs_lines(take_id)

        self.catalog.sbs_lines = isolated_failure
        with self.assertLogs("console_tracks", level="ERROR") as captured:
            changed = backfill_closest_metrics(self.catalog, rows)

        self.assertEqual(changed, 1)
        self.assertIn(str(failed_id), "\n".join(captured.output))
        self.assertEqual(self.catalog.take(failed_id)["closest_metrics_ready"], 0)
        self.assertEqual(self.catalog.take(valid_id)["closest_metrics_ready"], 1)
        self.assertEqual(_raw_bytes(self.catalog, valid_id), raw_before)

    def test_backfill_persists_ready_results_in_batched_commits(self):
        take_ids = [
            self.catalog.open_take(f"{index:06x}", f"legacy-{index}", 4.0, 10000)
            for index in range(205)
        ]
        statements = []
        self.catalog._conn.set_trace_callback(statements.append)
        try:
            changed = backfill_closest_metrics(
                self.catalog,
                self.catalog.list_review_rows(1000),
            )
        finally:
            self.catalog._conn.set_trace_callback(None)

        commits = [
            statement
            for statement in statements
            if statement.strip().upper() == "COMMIT"
        ]
        self.assertEqual(changed, 205)
        self.assertEqual(len(commits), 3)
        for take_id in take_ids:
            row = self.catalog.take(take_id)
            self.assertIsNone(row["closest_distance_km"])
            self.assertIsNone(row["closest_altitude_ft"])
            self.assertEqual(row["closest_metrics_ready"], 1)

    def test_takes_route_backfills_and_exposes_metrics(self):
        take_id = self.catalog.open_take("ac90a8", "legacy", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            take_id,
            [
                {
                    "recv_at": "legacy",
                    "raw": "legacy-valid-position",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(FENCE_CENTER_LAT),
                        "lon": str(FENCE_CENTER_LON),
                        "altitude": "3500",
                    },
                },
            ],
        )
        raw_before = _raw_bytes(self.catalog, take_id)

        status, body, _ = self.request("GET", "/takes")

        self.assertEqual(status, 200)
        stored = self.catalog.take(take_id)
        self.assertEqual(stored["closest_metrics_ready"], 1)
        self.assertAlmostEqual(stored["closest_distance_km"], 0.0)
        self.assertEqual(stored["closest_altitude_ft"], 3500)
        summary = json.loads(body)["takes"][0]
        self.assertAlmostEqual(summary["closest_distance_km"], 0.0)
        self.assertEqual(summary["closest_altitude_ft"], 3500)
        self.assertNotIn("closest_metrics_ready", summary)
        self.assertEqual(_raw_bytes(self.catalog, take_id), raw_before)

    def test_track_orders_points_and_splits_a_90_second_gap(self):
        take_id = self._open_position_take()
        before = _raw_bytes(self.catalog, take_id)
        status, body, content_type = self.request("GET", f"/takes/{take_id}/track")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/json")
        payload = json.loads(body)
        self.assertEqual(payload["take_id"], take_id)
        self.assertEqual(payload["fence"]["lat"], 42.52862)
        self.assertEqual(payload["fence"]["lon"], -71.34803)
        self.assertEqual(payload["fence"]["radius_km"], 4.0)
        self.assertEqual([point["id"] for point in payload["points"]], [1, 3, 4])
        self.assertEqual(payload["points"][0]["lat"], 42.53)
        self.assertEqual(payload["points"][0]["lon"], -71.35)
        self.assertEqual(payload["points"][0]["alt_ft"], "1200")
        self.assertEqual(payload["points"][0]["track_deg"], "180")
        self.assertEqual(payload["points"][0]["gs_kt"], "90")
        self.assertEqual(payload["paths"], [[0, 1], [2]])
        self.assertEqual(
            payload.get("flight", {}).get("lines"),
            flight_line(payload["points"])["lines"],
        )
        self.assertEqual(payload["rollup"], path_rollup(payload["points"]))
        self.assertNotIn("no-position", json.dumps(payload["points"]))
        self.assertEqual(_raw_bytes(self.catalog, take_id), before)
        status, _, _ = self.request("GET", "/takes/999/track")
        self.assertEqual(status, 404)

    def test_join_layers_and_snapshot(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.insert_snapshot(
            take_id,
            {"hex": "ac90a8", "lat": 42.529, "lon": -71.347},
            "t",
        )
        join_path = os.path.join(self._dir.name, "extra.sqlite")
        conn = sqlite3.connect(join_path)
        conn.execute(
            """
            CREATE TABLE wind (
                take_id INTEGER,
                icao24 TEXT,
                recv_at TEXT,
                lat REAL,
                lon REAL,
                label TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO wind VALUES (?, 'nope', '2026-09-22T04:00:00+00:00', 42.53, -71.35, 'gust')",
            (take_id,),
        )
        conn.execute(
            "INSERT INTO wind VALUES (999, 'ac90a8', '2026-09-22T04:00:30+00:00', 42.54, -71.34, 'other')"
        )
        conn.execute("CREATE TABLE notes (name TEXT)")
        conn.execute("INSERT INTO notes VALUES ('skip')")
        conn.execute("CREATE TABLE places (lat REAL, lon REAL)")
        conn.execute("INSERT INTO places VALUES (42.5, -71.3)")
        conn.execute(
            "CREATE TABLE marks (take_id INTEGER, lat REAL, lon REAL, note TEXT)"
        )
        conn.execute(
            "INSERT INTO marks VALUES (?, 42.52, -71.36, 'mark')",
            (take_id,),
        )
        conn.commit()
        conn.close()
        missing = os.path.join(self._dir.name, "missing.sqlite")
        os.environ["MOTORID_JOIN_DB"] = missing + os.pathsep + join_path
        before = _raw_bytes(self.catalog, take_id)

        status, body, _ = self.request("GET", f"/layers?take_id={take_id}")
        self.assertEqual(status, 200)
        layers = {layer["name"]: layer for layer in json.loads(body)["layers"]}
        self.assertEqual(layers["sbs-track"]["geometry"], "path")
        self.assertEqual(layers["snapshot"]["points"][0]["label"], "ac90a8")
        self.assertEqual(layers["wind"]["geometry"], "path")
        self.assertEqual(layers["wind"]["join"], "take_id")
        self.assertEqual([point["label"] for point in layers["wind"]["points"]], ["gust"])
        self.assertEqual(layers["wind"]["paths"], [[0]])
        self.assertEqual(layers["marks"]["geometry"], "points")
        self.assertEqual(layers["marks"]["points"][0]["note"], "mark")
        self.assertNotIn("paths", layers["marks"])
        self.assertNotIn("notes", layers)
        self.assertNotIn("places", layers)
        self.assertEqual(_raw_bytes(self.catalog, take_id), before)

        os.environ.pop("MOTORID_JOIN_DB", None)
        status, body, _ = self.request("GET", f"/layers?take_id={take_id}")
        names = [layer["name"] for layer in json.loads(body)["layers"]]
        self.assertEqual(names, ["sbs-track", "snapshot"])
        status, _, _ = self.request("GET", "/layers")
        self.assertEqual(status, 400)
        status, _, _ = self.request("GET", "/layers?take_id=999")
        self.assertEqual(status, 404)

    def test_play_is_16_bit_and_audio_stays_32_bit(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        path = os.path.join(self._dir.name, "clip.wav")
        with wave.open(path, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(4)
            handle.setframerate(32000)
            handle.writeframes(struct.pack("<ii", 2147483647, -2147483648))
        with open(path, "rb") as source:
            original = source.read()
        self.catalog.patch_audio(take_id, "clip.wav", 32000, 90, "USB", 0.1, 0.2)

        status, body, content_type = self.request("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "audio/wav")
        self.assertEqual(body, original)

        status, body, content_type = self.request("GET", f"/takes/{take_id}/play")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "audio/wav")
        self.assertTrue(body.startswith(b"RIFF"))
        self.assertIn(b"WAVE", body[:12])
        with wave.open(io.BytesIO(body), "rb") as handle:
            self.assertEqual(handle.getsampwidth(), 2)
            self.assertEqual(handle.getframerate(), 32000)
            self.assertEqual(handle.getnchannels(), 1)
            frames = handle.readframes(handle.getnframes())
        self.assertEqual(struct.unpack("<hh", frames), (32767, -32768))
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), original)

    def test_play_sends_wav_header_before_converting_frames(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        path = os.path.join(self._dir.name, "clip.wav")
        with wave.open(path, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(4)
            handle.setframerate(32000)
            handle.writeframes(struct.pack("<i", 65536) * 64)
        self.catalog.patch_audio(take_id, "clip.wav", 32000, 90, "USB", 0.1, 0.2)
        host, port = self.httpd.server_address
        release = threading.Event()
        original = wave.Wave_read.readframes

        def blocked(source, count):
            release.wait(2)
            return original(source, count)

        wave.Wave_read.readframes = blocked
        sock = socket.create_connection((host, port), timeout=2)
        try:
            sock.sendall(
                f"GET /takes/{take_id}/play HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
            )
            sock.settimeout(0.5)
            received = b""
            try:
                while b"RIFF" not in received and len(received) < 4096:
                    received += sock.recv(1024)
            except socket.timeout:
                pass
            self.assertIn(b"RIFF", received)
        finally:
            release.set()
            wave.Wave_read.readframes = original
            sock.close()

    def test_nasr_low_airways_skip_gaps_unknowns_and_jets(self):
        nasr = os.path.join(self._dir.name, "nasr")
        os.makedirs(nasr)
        _nasr_fixture(nasr)
        os.environ["MOTORID_NASR"] = nasr
        query = (
            "/airways?min_lat=42.52&max_lat=42.55&min_lon=-71.36&max_lon=-71.33&level=low"
        )
        status, body, _ = self.request("GET", query)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIs(payload["available"], True)
        self.assertEqual(payload["level"], "low")
        self.assertEqual([segment["airway_id"] for segment in payload["segments"]], ["V1"])
        segment = payload["segments"][0]
        self.assertEqual(segment["from_ident"], "ALPHA")
        self.assertEqual(segment["to_ident"], "BRAVO")
        self.assertEqual(segment["mea"], "3000")
        self.assertEqual(segment["course"], "90.00")
        self.assertAlmostEqual(segment["lat1"], 42.53)
        self.assertAlmostEqual(segment["lon2"], -71.34)

        status, body, _ = self.request("GET", query.replace("level=low", "level=all"))
        ids = [segment["airway_id"] for segment in json.loads(body)["segments"]]
        self.assertEqual(ids, ["J5", "V1"])

        os.environ.pop("MOTORID_NASR", None)
        status, body, _ = self.request("GET", "/airways")
        self.assertEqual(json.loads(body), {"available": False, "segments": []})

    def test_page_names_the_chart_services(self):
        status, body, content_type = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        text = body.decode("utf-8")
        self.assertIn("VFR_Sectional", text)
        self.assertIn("IFR_AreaLow", text)
        self.assertIn('value="streets"', text)
        self.assertIn("OpenStreetMap contributors", text)
        self.assertIn("/tiles/{Service}/{z}/{y}/{x}", text)
        self.assertNotIn("tiles.arcgis.com", text)
        self.assertIn("function isChartTile", text)
        self.assertIn("0xff", text)
        self.assertIn("0xd8", text)
        self.assertIn("function fitZoom", text)
        self.assertIn("const publishedMax = ZOOMS[state.basemap][1]", text)
        self.assertIn("if (chosen === publishedMax && chosen > zmin) chosen -= 1", text)

    def test_page_restores_complete_filters_with_closest_bounds(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        for fragment in (
            'id="filter-dialog"',
            "Filter recordings",
            'id="filter-q"',
            'id="filter-from"',
            'name="filter-verdict"',
            'id="filter-manufacturer"',
            'name="filter-audio"',
            'id="filter-duration-min"',
            'name="filter-snapshot"',
            'name="filter-lookup"',
            'id="filter-distance-min"',
            'id="filter-distance-max"',
            'id="filter-elevation-min"',
            'id="filter-elevation-max"',
            "function readFilter",
            "function matchesFilter",
            "function visibleTakes",
            "function localDateKey",
            "function matchesRange",
            "function validateRange",
            "function validateMetricRanges",
            "localDateKey(row.started_at)",
            "row.closest_distance_km",
            "row.closest_altitude_ft",
            "Number.isFinite(value)",
            "checkValidity()",
            "Fix invalid range",
            'getJson("/takes?limit=1000")',
            "payload.time_zone || DEFAULT_TIME_ZONE",
            "payload.total == null",
            'id="filter-clear"',
            "filter-form",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, text)
        for preserved in (
            "detail.engine_model",
            "detail.serial_number",
            "detail.url_photo_thumbnail",
            "detail.stcs",
            "formatTakeTime",
            "VFR_Sectional",
            "IFR_AreaLow",
            'id="layer-box"',
            'id="airway-box"',
        ):
            with self.subTest(preserved=preserved):
                self.assertIn(preserved, text)

    def test_invalid_filter_drafts_do_not_replace_applied_filter(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")

        visible = text[
            text.index("function visibleTakes()"):
            text.index("function takesStatus()")
        ]
        self.assertIn("state.appliedFilter", visible)
        self.assertNotIn("readFilter()", visible)

        self.assertIn("function applyFilterDraft()", text)
        apply_draft = text[
            text.index("function applyFilterDraft()"):
            text.index("function onFilterInput()")
        ]
        invalid = apply_draft.index(
            "if (!validateMetricRanges() || !form.checkValidity())"
        )
        early_return = apply_draft.index("return;", invalid)
        apply_filter = apply_draft.index("state.appliedFilter = filter;")
        self.assertLess(invalid, early_return)
        self.assertLess(early_return, apply_filter)
        self.assertNotIn("renderTakes();", apply_draft)

        refresh = text[
            text.index("function onFilterInput()"):
            text.index("function renderTakes()")
        ]
        self.assertLess(
            refresh.index("applyFilterDraft();"),
            refresh.index("renderTakes();"),
        )

        clear = text[
            text.index('document.getElementById("filter-clear")'):
            text.index("loadTakes().then")
        ]
        self.assertLess(clear.index(".reset()"), clear.index("onFilterInput()"))

    def test_invalid_filter_draft_does_not_block_refreshed_verdict_render(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")

        self.assertIn("function applyFilterDraft()", text)
        apply_draft = text[
            text.index("function applyFilterDraft()"):
            text.index("function onFilterInput()")
        ]
        invalid = apply_draft.index(
            "if (!validateMetricRanges() || !form.checkValidity())"
        )
        early_return = apply_draft.index("return;", invalid)
        apply_filter = apply_draft.index("state.appliedFilter = filter;")
        self.assertLess(early_return, apply_filter)

        refresh = text[
            text.index("function onFilterInput()"):
            text.index("function renderTakes()")
        ]
        self.assertLess(
            refresh.index("applyFilterDraft();"),
            refresh.index("renderTakes();"),
        )

        verdict_handler = text[
            text.index('document.querySelectorAll(".verdict")'):
            text.index('canvas.addEventListener("pointerdown"')
        ]
        self.assertIn("await loadTakes();", verdict_handler)

    def test_missing_wav_does_not_assign_playback_url(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        render = text[
            text.index("function renderDetail()"):
            text.index("async function loadTakes()")
        ]

        self.assertIn("if (detail.wav_path)", render)
        condition = render.index("if (detail.wav_path)")
        assignment = render.index('player.src = "/takes/" + detail.id + "/play";')
        removal = render.index('player.removeAttribute("src");', assignment)
        self.assertLess(condition, assignment)
        self.assertLess(assignment, removal)

    def test_page_formats_configured_take_times(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn('const DEFAULT_TIME_ZONE = "America/New_York"', text)
        self.assertIn("function formatTakeTime", text)
        self.assertIn("timeZone: state.timeZone", text)
        self.assertIn('timeZoneName: "short"', text)
        self.assertIn("formatTakeTime(row.started_at)", text)
        self.assertIn("formatTakeTime(detail.started_at)", text)
        self.assertIn("payload.time_zone || DEFAULT_TIME_ZONE", text)

    def test_wav_badge_and_original_download_link(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")

        anchor = text[
            text.index('<audio id="player"'):
            text.index('<div class="verdict-row">')
        ]
        self.assertIn('id="download-wav"', anchor)
        self.assertIn(" download", anchor)
        self.assertIn(">Download WAV<", anchor)
        self.assertIn('id="player-toggle"', text)
        self.assertIn('id="player-seek"', text)
        self.assertIn('data-verdict="good"', text)
        self.assertIn("background: #166534", text)
        self.assertIn("background: #991b1b", text)
        self.assertIn("background: #a16207", text)
        self.assertNotIn("<audio id=\"player\" controls", text)

        render_takes = text[
            text.index("function renderTakes()"):
            text.index("function renderLayers()")
        ]
        listed = render_takes.index("if (row.wav_path)")
        badge = render_takes.index('className = "wav-badge"')
        label = render_takes.index('badge.textContent = "WAV"')
        self.assertLess(listed, badge)
        self.assertLess(badge, label)
        self.assertIn('setAttribute("aria-label", "Audio file available")', render_takes)
        self.assertIn("function seenBeforeLabel(row)", text)
        self.assertIn('className = "seen-badge"', render_takes)
        self.assertIn('badge.textContent = "Seen " + Number(row.prior_count)', render_takes)
        self.assertIn("seenBeforeLabel(row)", render_takes)
        self.assertIn('id="detail-seen"', text)
        render = text[
            text.index("function renderDetail()"):
            text.index("function formatLatLon(")
        ]
        self.assertIn("seenBeforeLabel(detail)", render)
        self.assertLess(render.index("if (!detail)"), render.index('seen.textContent = ""'))

        render = text[
            text.index("function renderDetail()"):
            text.index("async function loadTakes()")
        ]
        wav_condition = render.index("if (detail.wav_path)")
        play_src = render.index('player.src = "/takes/" + detail.id + "/play";')
        audio_href = render.index('download.href = "/takes/" + detail.id + "/audio";')
        self.assertLess(wav_condition, play_src)
        self.assertLess(wav_condition, audio_href)
        self.assertLess(play_src, audio_href)
        self.assertGreaterEqual(render.count("download.hidden = true"), 2)
        self.assertGreaterEqual(render.count('download.removeAttribute("href")'), 2)
        self.assertLess(render.index("if (!detail)"), render.index('download.removeAttribute("href")'))
        self.assertLess(
            render.index('download.removeAttribute("href")'),
            wav_condition,
        )

    def test_filtered_flight_lines_toggle(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")

        self.assertIn('<input type="checkbox" id="show-filtered-lines">', text)
        self.assertIn("Filtered flights", text)
        self.assertIn("state.showFilteredLines = false", text)

        loader = text[
            text.index("async function loadOverviewTracks()"):
            text.index("function onFilterInput()")
        ]
        self.assertIn("visibleTakes()", loader)
        self.assertIn('"/tracks?ids="', loader)
        self.assertIn("start += 100", loader)
        empty = loader.index("if (!rows.length)")
        request = loader.index('"/tracks?ids="')
        self.assertLess(empty, request)
        self.assertIn("generation !== state.overviewGeneration", loader)

        sync = text[
            text.index("function syncPlottedToFilter()"):
            text.index("function onFilterInput()")
        ]
        self.assertIn("visibleTakes()", sync)
        self.assertIn("state.checkedIds", sync)
        self.assertIn("state.checkedTracks", sync)
        self.assertIn("state.overviewTracks", sync)

        refresh = text[
            text.index("function onFilterInput()"):
            text.index("function renderTakes()")
        ]
        self.assertLess(refresh.index("syncPlottedToFilter();"), refresh.index("renderTakes();"))
        self.assertLess(
            refresh.index("renderTakes();"),
            refresh.index("if (state.showFilteredLines) loadOverviewTracks();"),
        )
        self.assertLess(
            refresh.index("draw();"),
            refresh.index("if (state.showFilteredLines) loadOverviewTracks();"),
        )

        paint = text[
            text.index("function paint()"):
            text.index("function makeProjector(")
        ]
        filtered = paint.index("if (state.showFilteredLines)")
        draw_track = paint.index("drawTrack(ctx, project)")
        self.assertLess(filtered, draw_track)
        self.assertIn("else", paint[filtered:draw_track])

        drawing = text[
            text.index("function drawFilteredLines("):
            text.index("function drawTrack(")
        ]
        self.assertIn('kind: "flight"', drawing)
        self.assertIn("take_id: row.take_id", drawing)
        self.assertIn("row.take_id !== state.selected", drawing)
        self.assertNotIn("row.take_id === state.selected", drawing)
        self.assertIn("const width = 3.5", drawing)
        self.assertNotIn("selected ? 3.5 : 2", text)
        self.assertIn("state.track.flight", drawing)
        self.assertLess(
            drawing.index("function drawSelectedFlight("),
            drawing.index("visibleTakes()"),
        )
        self.assertLess(
            drawing.index("visibleTakes()"),
            drawing.index("state.track.flight"),
        )
        self.assertLess(
            paint.index("drawCheckedLines(ctx, project)"),
            paint.index("drawSelectedFlight(ctx, project)"),
        )

        pointer = text[
            text.index('canvas.addEventListener("pointerup"'):
            text.index('canvas.addEventListener("wheel"')
        ]
        self.assertLess(pointer.index("moved < 8"), pointer.index("selectTake("))
        self.assertLess(pointer.index('hit.kind === "flight"'), pointer.index("selectTake("))
        self.assertIn("drag.hit.take_id", pointer)
        self.assertNotIn("showFilteredLines", pointer)

        self.assertIn('id="detail-flight"', text)
        render = text[
            text.index("function renderDetail()"):
            text.index("async function loadTakes()")
        ]
        self.assertIn("track.flight", render)
        self.assertIn("detail.closest_distance_km", render)
        self.assertIn("detail.closest_altitude_ft", render)
        self.assertIn("detail.audio_duration_s", render)
        self.assertIn('player.src = "/takes/" + detail.id + "/play";', render)
        self.assertIn('getElementById("detail-flight")', render)

        box = text[
            text.index("function trackBox()"):
            text.index("async function loadAirways()")
        ]
        self.assertIn("state.overviewTracks", box)
        self.assertIn("state.showFilteredLines", box)
        self.assertIn("state.track.flight", box)

    def test_sort_groups_type_size_and_flight_color(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("font: 18px/1.45", text)
        self.assertIn("grid-template-columns: 320px 1fr 340px", text)
        self.assertIn("font-size: 22px", text)
        self.assertIn('id="take-sort"', text)
        for value in ("newest", "oldest", "closest", "icao", "callsign"):
            self.assertIn(f'value="{value}"', text)
        self.assertIn('className = "group-break"', text)
        self.assertIn("function flightColor", text)
        self.assertIn("flightColor(row.id)", text)
        self.assertIn("flightColor(detail.id)", text)
        self.assertIn("flightColor(row.take_id)", text)
        self.assertIn("flightColor(track.take_id)", text)
        self.assertIn("state.takeSort", text)
        self.assertIn('if (state.showFilteredLines) loadOverviewTracks();', text)

    def test_path_band_and_checked_flight_lines(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn('id="path-band"', text)
        toolbar = text[text.index('id="toolbar"'):text.index('id="chart"')]
        self.assertIn('id="path-band"', toolbar)
        self.assertIn("grid-template-columns: 1fr 1fr 1fr", text)
        self.assertIn("font-size: 28px", text)
        self.assertIn("font-size: 13px", text)
        for label in ("Time", "Elevation", "Position"):
            self.assertIn(f'class="path-label">{label}<', text)
        band = text[
            text.index("function renderPathBand()"):
            text.index("async function loadTakes()")
        ]
        self.assertIn("band.hidden = true", band)
        self.assertIn("flightColor(detail.id)", band)
        self.assertIn("pathLengthClock(time.start, time.end)", band)
        self.assertIn("formatClock", band)
        self.assertIn('label: "Min"', band)
        self.assertIn('label: "Median"', band)
        self.assertIn('label: "Max"', band)
        self.assertIn("elevation.min_ft", band)
        self.assertIn("elevation.median_ft", band)
        self.assertIn("elevation.max_ft", band)
        self.assertIn("detail.closest_distance_km", band)
        self.assertIn('toFixed(1) + " km"', band)
        self.assertIn("toFixed(4)", text)
        self.assertIn('className = "take-row"', text)
        self.assertIn('className = "plot-path"', text)
        self.assertIn("function setChecked(", text)
        self.assertIn("function loadCheckedTracks(", text)
        self.assertIn('"/tracks?ids="', text[text.index("function loadCheckedTracks("):text.index("function setChecked(")])
        paint = text[
            text.index("function paint()"):
            text.index("function makeProjector(")
        ]
        self.assertLess(paint.index("drawFilteredLines(ctx, project)"), paint.index("drawCheckedLines(ctx, project)"))
        self.assertLess(paint.index("drawCheckedLines(ctx, project)"), paint.index("drawSelectedFlight(ctx, project)"))
        drawing = text[
            text.index("function drawCheckedLines("):
            text.index("function drawFilteredLines(")
        ]
        self.assertIn("row.take_id !== state.selected", drawing)
        self.assertNotIn("row.take_id === state.selected", drawing)
        self.assertIn("strokeFlightLine(ctx, project, row)", drawing)
        self.assertNotIn("strokeFlightLine(ctx, project, row, false)", text)
        self.assertNotIn("strokeFlightLine(ctx, project, row, true)", text)

    def test_path_filter_uses_rollup_overlap(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        for fragment in (
            'id="filter-path-from"',
            'id="filter-path-to"',
            'id="filter-path-elevation-min"',
            'id="filter-path-elevation-max"',
            'id="path-filter"',
            "function openFilterDialog()",
            "function pathBoundsActive(",
            "function matchesPath(",
            "function ensurePathRollups(",
            "localDateKey(time.start)",
            "elevation.min_ft",
            "elevation.max_ft",
            "pathBoundsActive(filter)",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, text)
        loader = text[
            text.index("async function ensurePathRollups()"):
            text.index("function renderTakes()")
        ]
        self.assertLess(
            loader.index("if (!filter || !pathBoundsActive(filter)) return;"),
            loader.index('"/tracks?ids="'),
        )
        self.assertLess(loader.index('"/tracks?ids="'), loader.index("syncPlottedToFilter();"))
        self.assertLess(loader.index("syncPlottedToFilter();"), loader.index("renderTakes();"))
        self.assertIn("start += 100", loader)
        self.assertIn('addEventListener("click", openFilterDialog)', text)
        band = text[text.index('id="path-band"'):text.index('id="map"')]
        self.assertIn('id="filter-path-from"', band)
        self.assertIn('id="filter-path-elevation-min"', band)
        self.assertIn('id="filter-distance-min"', band)
        self.assertIn('id="filter-distance-max"', band)
        self.assertNotIn('id="filter-path-lat-min"', band)
        self.assertIn('form="filter-form"', band)
        self.assertIn('getElementById("path-band").addEventListener("input", onFilterInput)', text)


if __name__ == "__main__":
    unittest.main()
