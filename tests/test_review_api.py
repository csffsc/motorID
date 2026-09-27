import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import chart_tiles
from catalog import Catalog
from console_tracks import flight_line, path_rollup, position_points
from review_api import DEFAULT_TIME_ZONE, make_server, resolve_time_zone
from take_metrics import ClosestMetrics


def _derived_row():
    return {
        "callsign": "UAL123",
        "reg": "N12345",
        "icao_type": "B738",
        "category": "A3",
        "addr_non_icao": 0,
        "manufacturer": "BOEING",
        "model": "737-800",
        "submodel": "737-800",
        "lookup_hit": 1,
    }


class TimeZoneConfigTests(unittest.TestCase):
    def test_default_and_blank_use_new_york(self):
        self.assertEqual(resolve_time_zone({}), DEFAULT_TIME_ZONE)
        self.assertEqual(
            resolve_time_zone({"MOTORID_TIME_ZONE": "   "}),
            "America/New_York",
        )

    def test_valid_override_is_returned(self):
        self.assertEqual(
            resolve_time_zone({"MOTORID_TIME_ZONE": "UTC"}),
            "UTC",
        )

    def test_invalid_override_names_the_setting(self):
        with self.assertRaisesRegex(ValueError, "MOTORID_TIME_ZONE"):
            resolve_time_zone({"MOTORID_TIME_ZONE": "Not/A_Zone"})


class ReviewApiTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))
        self.httpd = make_server(
            self.catalog,
            "127.0.0.1",
            0,
            time_zone=DEFAULT_TIME_ZONE,
        )
        host, port = self.httpd.server_address
        self.base = f"http://{host}:{port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self._wait_until_listening(host, port)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.catalog.close()
        self._dir.cleanup()

    def _wait_until_listening(self, host, port):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((host, port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.01)
        self.fail(f"review API did not listen on {host}:{port}")

    def exchange(self, method, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def request(self, method, path, payload=None):
        status, body, headers = self.exchange(method, path, payload)
        return status, body, headers.get_content_type()

    def test_binds_loopback_only(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")
        with self.assertRaises(ValueError):
            make_server(self.catalog, "0.0.0.0", 0)
        server = make_server(
            self.catalog,
            "127.0.0.1",
            0,
            time_zone="UTC",
        )
        try:
            self.assertEqual(server.RequestHandlerClass.time_zone, "UTC")
        finally:
            server.server_close()

    def test_list_empty_then_one_take_with_derived_fields(self):
        status, body, content_type = self.request("GET", "/takes")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/json")
        self.assertEqual(json.loads(body)["takes"], [])

        older = self.catalog.open_take("aaaaaa", "2026-09-22T03:00:00+00:00", 4.0, 10000)
        take_id = self.catalog.open_take("ac90a8", "2026-09-22T04:00:00+00:00", 4.0, 10000)
        self.catalog.patch_audio(take_id, "recording_ac90a8.wav", 32000, 90, "USB", 0.5, 0.25)
        self.catalog.upsert_derived(take_id, _derived_row())
        self.catalog.insert_sbs_lines(
            take_id,
            [{"recv_at": "t", "raw": "MSG,1,UAL123", "msg_type": "1", "parsed": None}],
        )
        self.catalog.insert_snapshot(
            take_id,
            {"hex": "ac90a8", "t": "B738", "r": "N12345", "extra_note": "keep-me"},
            "t",
        )
        self.catalog.record_closest_metrics(
            take_id,
            ClosestMetrics(distance_km=0.42, altitude_ft=1350.0),
        )

        status, body, _ = self.request("GET", "/takes?limit=50")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["time_zone"], "America/New_York")
        self.assertEqual(
            payload["takes"][0]["started_at"],
            "2026-09-22T04:00:00+00:00",
        )
        listed = payload["takes"]
        self.assertEqual([row["id"] for row in listed], [take_id, older])
        self.assertIsNone(listed[1]["lookup_hit"])
        row = listed[0]
        self.assertEqual(row["started_at"], "2026-09-22T04:00:00+00:00")
        self.assertEqual(row["icao24"], "ac90a8")
        self.assertEqual(row["wav_path"], "recording_ac90a8.wav")
        self.assertAlmostEqual(row["audio_mean"], 0.5)
        self.assertAlmostEqual(row["audio_range"], 0.25)
        self.assertEqual(row["manufacturer"], "BOEING")
        self.assertEqual(row["model"], "737-800")
        self.assertEqual(row["submodel"], "737-800")
        self.assertEqual(row["icao_type"], "B738")
        self.assertEqual(row["audio_duration_s"], 90)
        self.assertEqual(row["callsign"], "UAL123")
        self.assertEqual(row["reg"], "N12345")
        self.assertIs(row["lookup_hit"], True)
        self.assertIs(row["has_snapshot"], True)
        self.assertIsNone(row["note"])
        self.assertEqual(row["closest_distance_km"], 0.42)
        self.assertEqual(row["closest_altitude_ft"], 1350.0)
        self.assertIsNone(row["verdict"])

        status, body, _ = self.request("GET", "/takes?limit=1")
        limited_payload = json.loads(body)
        self.assertEqual([item["id"] for item in limited_payload["takes"]], [take_id])
        self.assertEqual(limited_payload["total"], 2)

        status, body, _ = self.request("GET", f"/takes/{take_id}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertEqual(detail["callsign"], "UAL123")
        self.assertEqual(detail["reg"], "N12345")
        self.assertIs(detail["lookup_hit"], True)
        self.assertIs(detail["has_snapshot"], True)
        self.assertNotIn("extra_note", detail)
        self.assertEqual(detail["manufacturer"], "BOEING")

        status, body, _ = self.request("GET", f"/takes/{take_id}/sbs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["lines"], ["MSG,1,UAL123"])

        status, body, _ = self.request("GET", f"/takes/{take_id}/snapshot")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["extra_note"], "keep-me")

    def test_audio_serves_catalog_wav_and_rejects_outside_path(self):
        inside_name = "recording_ac90a8.wav"
        inside_bytes = b"RIFF" + b"\x00" * 4 + b"WAVE-inside"
        with open(os.path.join(self._dir.name, inside_name), "wb") as handle:
            handle.write(inside_bytes)
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.patch_audio(take_id, inside_name, 32000, 90, "USB", 0.5, 0.25)

        status, body, content_type = self.request("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "audio/wav")
        self.assertEqual(body, inside_bytes)

        self.catalog.patch_audio(take_id, "missing.wav", 32000, 90, "USB", 0.5, 0.25)
        status, body, content_type = self.request("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 404)
        self.assertEqual(content_type, "application/json")
        self.assertNotIn(b"recording_ac90a8", body)

        with tempfile.TemporaryDirectory() as outside_dir:
            secret_path = os.path.join(outside_dir, "secret.wav")
            with open(secret_path, "wb") as handle:
                handle.write(b"OUTSIDE-SECRET")
            escaped = os.path.relpath(secret_path, self._dir.name)
            self.assertIn("..", escaped.split(os.sep))
            self.catalog.patch_audio(take_id, escaped, 32000, 90, "USB", 0.5, 0.25)
            status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
            self.assertEqual(status, 403)
            self.assertNotIn(b"OUTSIDE-SECRET", body)

            self.catalog.patch_audio(take_id, secret_path, 32000, 90, "USB", 0.5, 0.25)
            status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
            self.assertEqual(status, 403)
            self.assertNotIn(b"OUTSIDE-SECRET", body)

            link_name = "linked.wav"
            os.symlink(secret_path, os.path.join(self._dir.name, link_name))
            self.catalog.patch_audio(take_id, link_name, 32000, 90, "USB", 0.5, 0.25)
            status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
            self.assertEqual(status, 403)
            self.assertNotIn(b"OUTSIDE-SECRET", body)

        nested = "sub/../" + inside_name
        self.catalog.patch_audio(take_id, nested, 32000, 90, "USB", 0.5, 0.25)
        status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 403)
        self.assertNotEqual(body, inside_bytes)

        with tempfile.TemporaryDirectory() as data_dir:
            ssd_name = "recording_ac90a8_ssd.wav"
            ssd_path = os.path.join(data_dir, ssd_name)
            ssd_bytes = b"RIFF" + b"\x00" * 4 + b"WAVE-ssd"
            with open(ssd_path, "wb") as handle:
                handle.write(ssd_bytes)
            self.catalog.patch_audio(take_id, ssd_path, 32000, 90, "USB", 0.5, 0.25)
            with unittest.mock.patch("review_api.DATA_RECORDING_DIR", data_dir):
                status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
            self.assertEqual(status, 200)
            self.assertEqual(body, ssd_bytes)

        os.makedirs(os.path.join(self._dir.name, "clips"))
        self.catalog.patch_audio(take_id, "clips", 32000, 90, "USB", 0.5, 0.25)
        status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 404)
        self.assertNotIn(b"recording_ac90a8.wav", body)

    def test_audio_download_attaches_original_wav_basename(self):
        name = "recording_ac90a8.wav"
        original = b"RIFF" + b"\x00" * 4 + b"WAVE-original"
        with open(os.path.join(self._dir.name, name), "wb") as handle:
            handle.write(original)
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.patch_audio(take_id, name, 32000, 90, "USB", 0.5, 0.25)

        status, body, headers = self.exchange("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "audio/wav")
        self.assertEqual(body, original)
        self.assertEqual(
            headers.get("Content-Disposition"),
            'attachment; filename="recording_ac90a8.wav"',
        )

    def test_audio_download_strips_header_breaking_characters(self):
        name = 'clip"\r\nX-Injected: yes.wav'
        with open(os.path.join(self._dir.name, name), "wb") as handle:
            handle.write(b"RIFF-hostile")
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.patch_audio(take_id, name, 32000, 90, "USB", 0.5, 0.25)

        status, body, headers = self.exchange("GET", f"/takes/{take_id}/audio")
        disposition = headers.get("Content-Disposition")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"RIFF-hostile")
        self.assertEqual(disposition, 'attachment; filename="clipX-Injected: yes.wav"')
        self.assertNotIn("\r", disposition)
        self.assertNotIn("\n", disposition)
        self.assertIsNone(headers.get("X-Injected"))

    def test_verdict_replaces_and_leaves_raw_lines(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        first_raw = "MSG,1,first-line"
        second_raw = "MSG,3,second-line"
        self.catalog.insert_sbs_lines(
            take_id,
            [
                {"recv_at": "t1", "raw": first_raw, "msg_type": "1", "parsed": {"msg_type": "1"}},
                {"recv_at": "t2", "raw": second_raw, "msg_type": "3", "parsed": None},
            ],
        )
        self.catalog.upsert_derived(take_id, _derived_row())
        before_lines = self.catalog.sbs_lines(take_id)
        before_bytes = tuple(row["raw"].encode("utf-8") for row in before_lines)
        before_derived = self.catalog.derived(take_id)

        status, body, _ = self.request(
            "POST",
            f"/takes/{take_id}/verdict",
            {"verdict": "good", "note": "matches"},
        )
        self.assertEqual(status, 200)
        first = json.loads(body)
        self.assertEqual(first["take_id"], take_id)
        self.assertEqual(first["verdict"], "good")
        self.assertEqual(first["note"], "matches")
        self.assertTrue(first["reviewed_at"])

        status, body, _ = self.request(
            "POST",
            f"/takes/{take_id}/verdict",
            {"verdict": "bad", "note": "wrong type"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["verdict"], "bad")

        status, body, _ = self.request(
            "POST",
            f"/takes/{take_id}/verdict",
            {"verdict": "unsure", "note": "listen again"},
        )
        self.assertEqual(status, 200)
        second = json.loads(body)
        self.assertEqual(second["verdict"], "unsure")
        self.assertEqual(second["note"], "listen again")
        self.assertNotEqual(second["reviewed_at"], "")

        status, body, _ = self.request("GET", f"/takes/{take_id}")
        detail = json.loads(body)
        self.assertEqual(detail["verdict"], "unsure")
        self.assertEqual(detail["note"], "listen again")

        status, body, _ = self.request("GET", "/takes")
        self.assertEqual(json.loads(body)["takes"][0]["verdict"], "unsure")

        self.assertEqual(self.catalog.sbs_lines(take_id), before_lines)
        self.assertEqual(
            tuple(row["raw"].encode("utf-8") for row in self.catalog.sbs_lines(take_id)),
            before_bytes,
        )
        self.assertEqual(before_bytes, (first_raw.encode("utf-8"), second_raw.encode("utf-8")))
        self.assertEqual(self.catalog.derived(take_id), before_derived)

        status, body, _ = self.request("GET", f"/takes/{take_id}/sbs")
        self.assertEqual(json.loads(body)["lines"], [first_raw, second_raw])

        conn = sqlite3.connect(self.catalog.path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
            stored = conn.execute(
                "SELECT verdict, note FROM reviews WHERE take_id=?",
                (take_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(count, 1)
        self.assertEqual(stored, ("unsure", "listen again"))

    def test_unknown_take_is_404_and_unknown_verdict_is_400(self):
        status, _, _ = self.request("GET", "/takes/999")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/takes/999/sbs")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/takes/999/snapshot")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/takes/999/audio")
        self.assertEqual(status, 404)
        status, _, _ = self.request("POST", "/takes/999/verdict", {"verdict": "good"})
        self.assertEqual(status, 404)

        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        status, _, _ = self.request("POST", f"/takes/{take_id}/verdict", {"verdict": "nope"})
        self.assertEqual(status, 400)
        status, _, _ = self.request("GET", f"/takes/{take_id}/snapshot")
        self.assertEqual(status, 404)
        conn = sqlite3.connect(self.catalog.path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)


    def test_list_and_detail_include_engine_identity(self):
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        row = _derived_row()
        row.update({
            "reg": "N382DN",
            "manufacturer": "AIRBUS",
            "model": "A321-211",
            "serial_number": "8854",
            "n_engines": 2,
            "tc_data_sheet": "A28NM",
            "engine_manufacturer": "CFM INTL",
            "engine_model": "CFM56-5B3/3",
            "engine_type": "turbo-fan",
            "engine_thrust_lb": 32000,
            "engine_horsepower": None,
            "registry_hit": 1,
        })
        self.catalog.upsert_derived(take_id, row)
        status, body, _ = self.request("GET", "/takes?limit=10")
        self.assertEqual(status, 200)
        listed = json.loads(body)["takes"][0]
        self.assertEqual(listed["reg"], "N382DN")
        self.assertEqual(listed["engine_manufacturer"], "CFM INTL")
        self.assertEqual(listed["engine_model"], "CFM56-5B3/3")
        self.assertEqual(listed["engine_type"], "turbo-fan")
        self.assertEqual(listed["engine_thrust_lb"], 32000)
        self.assertIsNone(listed["engine_horsepower"])
        self.assertEqual(listed["serial_number"], "8854")
        self.assertEqual(listed["n_engines"], 2)
        self.assertEqual(listed["tc_data_sheet"], "A28NM")
        self.assertIs(listed["registry_hit"], True)
        self.assertEqual(listed["callsign"], "UAL123")
        status, body, _ = self.request("GET", f"/takes/{take_id}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertEqual(detail["engine_model"], "CFM56-5B3/3")
        self.assertEqual(detail["engine_thrust_lb"], 32000)
        self.assertEqual(detail["reg"], "N382DN")
        self.assertIs(detail["registry_hit"], True)
        self.assertEqual(detail["serial_number"], "8854")

    def _open_position_take(self, icao24, lat, lon, altitude="1200", ground_speed="90"):
        take_id = self.catalog.open_take(icao24, "2026-09-22T04:00:00+00:00", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            take_id,
            [
                {
                    "recv_at": "2026-09-22T04:00:00+00:00",
                    "raw": f"MSG,3,{icao24}-a",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(lat),
                        "lon": str(lon),
                        "altitude": altitude,
                        "ground_speed": ground_speed,
                    },
                },
                {
                    "recv_at": "2026-09-22T04:00:20+00:00",
                    "raw": f"MSG,3,{icao24}-b",
                    "msg_type": "3",
                    "parsed": {
                        "msg_type": "3",
                        "lat": str(lat + 0.01),
                        "lon": str(lon),
                        "altitude": altitude,
                        "ground_speed": ground_speed,
                    },
                },
            ],
        )
        return take_id

    def test_tracks_returns_fitted_lines_for_requested_takes(self):
        first = self._open_position_take("ac90a8", 42.53, -71.35, "1200", "90")
        second = self._open_position_take("a12f75", 42.60, -71.20, "4100", "180")

        status, body, content_type = self.request("GET", f"/tracks?ids={second},{first}")

        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/json")
        tracks = json.loads(body)["tracks"]
        self.assertEqual([row["take_id"] for row in tracks], [second, first])
        for row in tracks:
            expected = flight_line(position_points(self.catalog.sbs_lines(row["take_id"])))
            self.assertEqual(row["lines"], expected["lines"])
            self.assertEqual(row["heading_deg"], expected["heading_deg"])
            self.assertEqual(row["ground_speed_kt"], expected["ground_speed_kt"])
            self.assertEqual(row["altitude_ft"], expected["altitude_ft"])
            points = position_points(self.catalog.sbs_lines(row["take_id"]))
            self.assertEqual(row["rollup"], path_rollup(points))

        status, body, _ = self.request("GET", f"/tracks?ids={first},999999")
        self.assertEqual(status, 200)
        self.assertEqual(
            [row["take_id"] for row in json.loads(body)["tracks"]],
            [first],
        )

        status, body, _ = self.request("GET", f"/tracks?ids={first},{second},{first}")
        self.assertEqual(status, 200)
        self.assertEqual(
            [row["take_id"] for row in json.loads(body)["tracks"]],
            [first, second],
        )

    def test_tracks_rejects_missing_empty_and_oversized_ids(self):
        oversized = ",".join(str(index) for index in range(1, 102))
        for path in (
            "/tracks",
            "/tracks?ids=",
            "/tracks?ids=0",
            "/tracks?ids=abc",
            "/tracks?ids=" + oversized,
        ):
            with self.subTest(path=path):
                status, _, content_type = self.request("GET", path)
                self.assertEqual(status, 400)
                self.assertEqual(content_type, "application/json")

    def test_local_chart_tile_is_served_without_the_network(self):
        folder = os.path.join(self._dir.name, "charts")
        previous_root = os.environ.get("MOTORID_CHART_TILES")
        previous_fetch = os.environ.get("MOTORID_CHART_FETCH")
        os.environ["MOTORID_CHART_TILES"] = folder
        os.environ["MOTORID_CHART_FETCH"] = "0"
        try:
            chart_tiles.store_tile(folder, "VFR_Sectional", 12, 1480, 1234, b"\xff\xd8\xff\xd9")
            status, body, headers = self.exchange(
                "GET",
                "/tiles/VFR_Sectional/12/1480/1234",
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers.get_content_type(), "image/jpeg")
            self.assertEqual(body, b"\xff\xd8\xff\xd9")
            self.assertIn("max-age=86400", headers.get("Cache-Control", ""))
            status, _, content_type = self.request("GET", "/tiles/VFR_Sectional/12/1/1")
            self.assertEqual(status, 404)
            self.assertEqual(content_type, "application/json")
            status, _, _ = self.request("GET", "/tiles/not-a-service/1/0/0")
            self.assertEqual(status, 404)
        finally:
            if previous_root is None:
                os.environ.pop("MOTORID_CHART_TILES", None)
            else:
                os.environ["MOTORID_CHART_TILES"] = previous_root
            if previous_fetch is None:
                os.environ.pop("MOTORID_CHART_FETCH", None)
            else:
                os.environ["MOTORID_CHART_FETCH"] = previous_fetch

    def test_detail_includes_cached_photo_urls(self):
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        self.catalog.upsert_derived(take_id, _derived_row())
        self.catalog._adsbdb_store(
            "a46310",
            {
                "hit": True,
                "aircraft": {
                    "url_photo": "https://example.test/n382dn.jpg",
                    "url_photo_thumbnail": "https://example.test/n382dn-thumb.jpg",
                },
            },
        )
        status, body, _ = self.request("GET", f"/takes/{take_id}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertEqual(detail["url_photo"], "https://example.test/n382dn.jpg")
        self.assertEqual(detail["url_photo_thumbnail"], "https://example.test/n382dn-thumb.jpg")

        bare = self.catalog.open_take("abc123", "t2", 4.0, 10000)
        status, body, _ = self.request("GET", f"/takes/{bare}")
        detail = json.loads(body)
        self.assertIsNone(detail["url_photo"])
        self.assertIsNone(detail["url_photo_thumbnail"])

        self.catalog._adsbdb_store(
            "abc123",
            {"hit": True, "aircraft": {"url_photo": "javascript:alert(1)"}},
        )
        status, body, _ = self.request("GET", f"/takes/{bare}")
        self.assertIsNone(json.loads(body)["url_photo"])

    def test_seen_before_on_list_and_detail(self):
        first = self.catalog.open_take("ac90a8", "2026-09-22T03:00:00+00:00", 4.0, 10000)
        second = self.catalog.open_take("ac90a8", "2026-09-22T04:00:00+00:00", 4.0, 10000)
        self.catalog.patch_audio(second, "recording_ac90a8.wav", 32000, 90, "USB", 0.5, 0.25)
        anonymous = self.catalog.open_take("a12ae4", "2026-09-22T05:00:00+00:00", 4.0, 10000)
        self.catalog.upsert_derived(anonymous, {**_derived_row(), "addr_non_icao": 1})
        plain = self.catalog.open_take("a12ae4", "2026-09-22T06:00:00+00:00", 4.0, 10000)
        repeat = self.catalog.open_take("a12ae4", "2026-09-22T07:00:00+00:00", 4.0, 10000)
        self.catalog.upsert_derived(repeat, {**_derived_row(), "addr_non_icao": 1})

        status, body, _ = self.request("GET", "/takes?limit=10")
        self.assertEqual(status, 200)
        listed = {row["id"]: row for row in json.loads(body)["takes"]}
        self.assertFalse(listed[first]["seen_before"])
        self.assertEqual(listed[first]["prior_count"], 0)
        self.assertIsNone(listed[first]["prior_started_at"])
        self.assertTrue(listed[second]["seen_before"])
        self.assertEqual(listed[second]["prior_count"], 1)
        self.assertEqual(listed[second]["prior_started_at"], "2026-09-22T03:00:00+00:00")
        self.assertEqual(listed[second]["audio_duration_s"], 90)
        self.assertEqual(listed[second]["wav_path"], "recording_ac90a8.wav")
        self.assertFalse(listed[anonymous]["seen_before"])
        self.assertFalse(listed[plain]["seen_before"])
        self.assertEqual(listed[plain]["prior_count"], 0)
        self.assertFalse(listed[repeat]["seen_before"])
        self.assertEqual(listed[repeat]["prior_count"], 0)

        status, body, _ = self.request("GET", f"/takes/{second}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertTrue(detail["seen_before"])
        self.assertEqual(detail["prior_count"], 1)
        self.assertEqual(detail["prior_started_at"], "2026-09-22T03:00:00+00:00")
        self.assertEqual(detail["audio_duration_s"], 90)


if __name__ == "__main__":
    unittest.main()
