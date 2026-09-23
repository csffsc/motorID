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

from catalog import Catalog
from review_api import make_server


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


class ReviewApiTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))
        self.httpd = make_server(self.catalog, "127.0.0.1", 0)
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

    def test_binds_loopback_only(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")
        with self.assertRaises(ValueError):
            make_server(self.catalog, "0.0.0.0", 0)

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

        status, body, _ = self.request("GET", "/takes?limit=50")
        self.assertEqual(status, 200)
        listed = json.loads(body)["takes"]
        self.assertEqual([row["id"] for row in listed], [take_id, older])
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
        self.assertIsNone(row["verdict"])
        self.assertEqual(row["callsign"], "UAL123")
        self.assertEqual(row["reg"], "N12345")
        self.assertIs(row["lookup_hit"], True)
        self.assertIs(row["has_snapshot"], True)
        self.assertIsNone(row["note"])
        self.assertAlmostEqual(row["audio_duration_s"], 90)
        self.assertEqual(json.loads(body)["total"], 2)
        older_row = listed[1]
        self.assertIsNone(older_row["callsign"])
        self.assertIsNone(older_row["lookup_hit"])
        self.assertIs(older_row["has_snapshot"], False)

        status, body, _ = self.request("GET", "/takes?limit=1")
        self.assertEqual([item["id"] for item in json.loads(body)["takes"]], [take_id])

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

        os.makedirs(os.path.join(self._dir.name, "clips"))
        self.catalog.patch_audio(take_id, "clips", 32000, 90, "USB", 0.5, 0.25)
        status, body, _ = self.request("GET", f"/takes/{take_id}/audio")
        self.assertEqual(status, 404)
        self.assertNotIn(b"recording_ac90a8.wav", body)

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

    def test_non_icao_detail_excludes_stcs(self):
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        row = _derived_row()
        row["addr_non_icao"] = 1
        self.catalog.upsert_derived(take_id, row)
        conn = sqlite3.connect(self.catalog.path)
        try:
            conn.execute(
                """
                INSERT INTO airframe_stcs (
                    hex, stc_number, title, holder, source_name, parsed_at
                ) VALUES (
                    'a46310', 'SA02261AT', 'PowerFlow exhaust, quiet kit',
                    'PowerFlow Systems Inc.', 'N382DN/alteration.txt', 't'
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self.request("GET", f"/takes/{take_id}")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["stcs"], [])

    def test_detail_without_derived_row_excludes_stcs(self):
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        conn = sqlite3.connect(self.catalog.path)
        try:
            conn.execute(
                """
                INSERT INTO airframe_stcs (
                    hex, stc_number, title, holder, source_name, parsed_at
                ) VALUES (
                    'a46310', 'SA02261AT', 'PowerFlow exhaust, quiet kit',
                    'PowerFlow Systems Inc.', 'N382DN/alteration.txt', 't'
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self.request("GET", f"/takes/{take_id}")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["stcs"], [])


if __name__ == "__main__":
    unittest.main()
