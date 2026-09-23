"""STC index, 337 import, and adsbdb suffix. No network, no real FAA zip, no real 337 PDF."""

import csv
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from io import StringIO
from unittest.mock import patch
from urllib.error import URLError

from adsbdb import enthusiast_suffix, fetch_aircraft
from catalog import Catalog
from faa_registry import build
from review_api import make_server
from stc_records import (
    _recorded_hexes,
    build_drs,
    import_337,
    lookup,
    resolve_stc_db_path,
    stc_numbers,
)

from tests.sbs_lines import msg1
from tests.test_faa_registry import TYPE_TABLE, _write_zip

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _raw_bytes(path, take_id):
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(
            "SELECT raw FROM sbs_lines WHERE take_id=? ORDER BY id",
            (take_id,),
        ).fetchall()
    finally:
        conn.close()
    return tuple(row[0].encode("utf-8") for row in rows)


def _derived_snapshot(path, take_id):
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            """
            SELECT callsign, reg, model, enthusiast_type
            FROM derived WHERE take_id=?
            """,
            (take_id,),
        ).fetchone()
    finally:
        conn.close()
    return row


def _stc_csv():
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Document ID", "Description", "STC Holder", "STC Number", "Status"])
    writer.writerow(
        [
            "SB04567NY",
            "PowerFlow exhaust, quiet kit",
            "PowerFlow Systems Inc.",
            "sa02261at",
            "Current",
        ]
    )
    writer.writerow(["NONE", "Interior completion", "Someone Else", "ST01418NY", "Current"])
    return buffer.getvalue()


def _write_stc_zip(path):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("DOCINDEX.txt", "CODE,NOTE\nSB04567NY,not-an-stc\n")
        archive.writestr("nested/stc.csv", _stc_csv())


_FORM = """\
Major Repair and Alteration
STC SA02261AT installed.
See also sa02261at.
A second alteration cites SR10000AK.
Document ID SB04567NY.
Tracking number 337-2019-00421.
Type certificate A28NM.
"""


class StcImportTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))
        self.stc_db = os.path.join(self._dir.name, "stc_index.sqlite")
        self.zip_path = os.path.join(self._dir.name, "STC_08312026.zip")
        _write_stc_zip(self.zip_path)
        self.assertEqual(build_drs(self.zip_path, self.stc_db), 2)

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()

    def _take(self, icao="a46310", reg="N382DN"):
        take_id = self.catalog.open_take(icao, "t", 4.0, 10000)
        raw = msg1(icao=icao, callsign="DAL2614")
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw,
                "msg_type": "1",
                "parsed": {"msg_type": "1", "callsign": "DAL2614", "icao24": icao},
            }],
        )
        self.catalog.upsert_derived(take_id, {"callsign": "DAL2614", "reg": reg, "model": "A321-211"})
        return take_id, raw

    def _forms(self, read_pdf=None):
        root = os.path.join(self._dir.name, "337s")
        tail = os.path.join(root, "N382DN")
        os.makedirs(tail)
        with open(os.path.join(tail, "alteration.txt"), "w", encoding="utf-8") as handle:
            handle.write(_FORM)
        with open(os.path.join(tail, "scan.bin"), "wb") as handle:
            handle.write(b"\x00\x01not-text")
        with open(os.path.join(tail, "form.pdf"), "wb") as handle:
            handle.write(b"%PDF-1.4 not a real pdf")
        other = os.path.join(root, "N00000")
        os.makedirs(other)
        with open(os.path.join(other, "skip.txt"), "w", encoding="utf-8") as handle:
            handle.write("STC SA11111NY is for a tail we never recorded.\n")
        return root

    def test_import_stores_indexed_title_and_untitled_number_only(self):
        first, raw = self._take()
        second, second_raw = self._take()
        before = _raw_bytes(self.catalog.path, first)
        second_before = _raw_bytes(self.catalog.path, second)
        derived_before = _derived_snapshot(self.catalog.path, first)
        self.assertEqual(before, (raw.encode("utf-8"),))
        forms = self._forms()
        result = import_337(
            forms,
            self.catalog.path,
            self.stc_db,
            read_pdf=lambda path: None,
            faa_db_path="",
        )
        self.assertEqual(result["stored"], 2)
        self.assertEqual(result["tails"], 1)
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["unmatched"], 1)
        self.assertEqual(_raw_bytes(self.catalog.path, first), before)
        self.assertEqual(_raw_bytes(self.catalog.path, second), second_before)
        self.assertEqual(second_before, (second_raw.encode("utf-8"),))
        self.assertEqual(_derived_snapshot(self.catalog.path, first), derived_before)
        rows = self.catalog.stcs_for_hex("A46310")
        self.assertEqual(self.catalog.stcs_for_hex("a46310"), rows)
        self.assertEqual(
            rows,
            [
                {
                    "number": "SA02261AT",
                    "title": "PowerFlow exhaust, quiet kit",
                    "holder": "PowerFlow Systems Inc.",
                },
                {"number": "SR10000AK", "title": None, "holder": None},
            ],
        )
        conn = sqlite3.connect(self.catalog.path)
        try:
            stored = conn.execute(
                "SELECT hex, stc_number, source_name FROM airframe_stcs ORDER BY stc_number"
            ).fetchall()
            count = conn.execute("SELECT COUNT(*) FROM sbs_lines").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(
            stored,
            [
                ("a46310", "SA02261AT", "N382DN/alteration.txt"),
                ("a46310", "SR10000AK", "N382DN/alteration.txt"),
            ],
        )
        self.assertEqual(count, 2)
        self.assertNotIn("SB04567NY", [row[1] for row in stored])
        self.assertNotIn("ST01418NY", [row[1] for row in stored])
        self.assertNotIn("SA11111NY", [row[1] for row in stored])
        indexed = lookup(self.stc_db, "SA02261AT")
        self.assertEqual(indexed["title"], "PowerFlow exhaust, quiet kit")
        self.assertIsNone(lookup(self.stc_db, "SB04567NY"))
        later = self.catalog.open_take("a46310", "t2", 4.0, 10000)
        self.assertEqual(self.catalog.stcs_for_hex(self.catalog.take(later)["icao24"]), rows)

    def test_pdf_text_is_imported_and_missing_reader_skips(self):
        self._take()
        forms = self._forms()

        def read_pdf(path):
            self.assertTrue(path.endswith("form.pdf"))
            return "Installed SA99999NY on this serial."

        result = import_337(
            forms,
            self.catalog.path,
            self.stc_db,
            read_pdf=read_pdf,
            faa_db_path="",
        )
        self.assertEqual(result["skipped"], 1)
        numbers = [row["number"] for row in self.catalog.stcs_for_hex("a46310")]
        self.assertIn("SA99999NY", numbers)
        self.assertIn("SA02261AT", numbers)
        skipped = import_337(
            forms,
            self.catalog.path,
            self.stc_db,
            read_pdf=lambda path: None,
            faa_db_path="",
        )
        self.assertEqual(skipped["skipped"], 2)
        numbers = [row["number"] for row in self.catalog.stcs_for_hex("a46310")]
        self.assertNotIn("SA99999NY", numbers)

    def test_faa_hex_matches_when_derived_reg_is_empty(self):
        faa_zip = os.path.join(self._dir.name, "ReleasableAircraft.zip")
        faa_db = os.path.join(self._dir.name, "faa_registry.sqlite")
        _write_zip(faa_zip)
        build(faa_zip, faa_db)
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        raw = msg1(icao="A46310", callsign="DAL2614")
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw,
                "msg_type": "1",
                "parsed": {"msg_type": "1", "callsign": "DAL2614", "icao24": "a46310"},
            }],
        )
        self.catalog.upsert_derived(take_id, {"addr_non_icao": 0})
        before = _raw_bytes(self.catalog.path, take_id)
        forms = self._forms()
        result = import_337(forms, self.catalog.path, self.stc_db, read_pdf=lambda path: None, faa_db_path=faa_db)
        self.assertEqual(result["stored"], 2)
        self.assertEqual(self.catalog.stcs_for_hex("a46310")[0]["number"], "SA02261AT")
        self.assertEqual(_raw_bytes(self.catalog.path, take_id), before)

    def test_non_icao_registration_is_not_a_recorded_hex(self):
        take_id, _raw = self._take()
        self.catalog.upsert_derived(
            take_id,
            {"reg": "N382DN", "addr_non_icao": 1},
        )
        conn = sqlite3.connect(self.catalog.path)
        try:
            found = _recorded_hexes(conn, "N382DN", "")
        finally:
            conn.close()
        self.assertEqual(found, [])

    def test_non_icao_faa_match_is_not_a_recorded_hex(self):
        faa_zip = os.path.join(self._dir.name, "ReleasableAircraft.zip")
        faa_db = os.path.join(self._dir.name, "faa_registry.sqlite")
        _write_zip(faa_zip)
        build(faa_zip, faa_db)
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        self.catalog.upsert_derived(take_id, {"addr_non_icao": 1})
        conn = sqlite3.connect(self.catalog.path)
        try:
            found = _recorded_hexes(conn, "N382DN", faa_db)
        finally:
            conn.close()
        self.assertEqual(found, [])

    def test_decoy_ids_are_not_stc_numbers(self):
        self.assertEqual(stc_numbers(_FORM), ["SA02261AT", "SR10000AK"])
        self.assertEqual(stc_numbers("SA03825AT-D and SB04567NY"), ["SA03825AT-D"])

    def test_cli_build_writes_the_default_name(self):
        folder = self._dir.name
        env = os.environ.copy()
        env.pop("MOTORID_STC_DB", None)
        env["PYTHONPATH"] = ROOT
        proc = subprocess.run(
            [sys.executable, "-m", "stc_records", "build-drs", self.zip_path],
            cwd=folder,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        db_path = os.path.join(folder, "stc_index.sqlite")
        self.assertTrue(os.path.isfile(db_path))
        self.assertEqual(lookup(db_path, "sa02261at")["holder"], "PowerFlow Systems Inc.")

    def test_resolve_stc_db_path(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(
                resolve_stc_db_path(environ={}, cwd=folder),
                os.path.join(folder, "stc_index.sqlite"),
            )
            custom = os.path.join(folder, "custom.sqlite")
            self.assertEqual(
                resolve_stc_db_path(environ={"MOTORID_STC_DB": custom}, cwd=folder),
                custom,
            )


class SuffixAndRouteTests(unittest.TestCase):
    def setUp(self):
        self._old_adsb = os.environ.get("MOTORID_ADSBDB")
        os.environ.pop("MOTORID_ADSBDB", None)
        self._dir = tempfile.TemporaryDirectory()
        self.faa_zip = os.path.join(self._dir.name, "ReleasableAircraft.zip")
        self.faa_db = os.path.join(self._dir.name, "faa_registry.sqlite")
        _write_zip(self.faa_zip)
        build(self.faa_zip, self.faa_db)
        self.catalog = Catalog(
            os.path.join(self._dir.name, "motorid.sqlite"),
            faa_db_path=self.faa_db,
        )
        self.calls = []

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()
        if self._old_adsb is None:
            os.environ.pop("MOTORID_ADSBDB", None)
        else:
            os.environ["MOTORID_ADSBDB"] = self._old_adsb

    def _take(self):
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        raw = msg1(icao="A46310", callsign="DAL2614")
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw,
                "msg_type": "1",
                "parsed": {"msg_type": "1", "callsign": "DAL2614", "icao24": "a46310"},
            }],
        )
        self.catalog.insert_snapshot(take_id, {"hex": "a46310", "t": "A321", "r": "NWRONG"}, "t")
        return take_id, raw

    def test_suffix_is_extra_token_and_model_stays_faa(self):
        self.assertIsNone(enthusiast_suffix(None, None))
        self.assertIsNone(enthusiast_suffix("", "A321 211SL"))
        self.assertIsNone(enthusiast_suffix("A321-211", "  "))
        self.assertIsNone(enthusiast_suffix("A321-211", "A321-211"))
        self.assertEqual(enthusiast_suffix("A321-211", "A321 211SL"), "SL")
        os.environ["MOTORID_ADSBDB"] = "1"

        def explode(hex_code):
            raise AssertionError("network")

        self.catalog.adsbdb_fetch = explode
        take_id, raw = self._take()
        before = _raw_bytes(self.catalog.path, take_id)
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            first = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(first["model"], "A321-211")
        self.assertIsNone(first["enthusiast_type"])
        self.catalog._adsbdb_store(
            "a46310",
            {"hit": True, "aircraft": {"type": "A321 211SL"}},
        )
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(_raw_bytes(self.catalog.path, take_id), before)
        self.assertEqual(before, (raw.encode("utf-8"),))
        self.assertEqual(row["model"], "A321-211")
        self.assertEqual(row["reg"], "N382DN")
        self.assertEqual(row["enthusiast_type"], "SL")
        self.assertNotEqual(row["model"], "A321 211SL")
        stored = self.catalog.derived(take_id)
        stored.pop("take_id")
        self.assertEqual(stored, self.catalog.recompute_derived(take_id, TYPE_TABLE))

    def test_transport_failure_is_cached(self):
        os.environ["MOTORID_ADSBDB"] = "1"
        self.catalog.faa_db_path = None
        calls = []

        def opener(request, timeout=None):
            calls.append((request.full_url, timeout))
            raise URLError("down")

        def fetch(hex_code):
            return fetch_aircraft(hex_code, opener=opener)

        self.catalog.adsbdb_fetch = fetch
        take_id = self.catalog.open_take("deadbe", "t", 4.0, 10000)
        raw = msg1(icao="DEADBE", callsign="UAL123")
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw,
                "msg_type": "1",
                "parsed": {"msg_type": "1", "callsign": "UAL123", "icao24": "deadbe"},
            }],
        )
        before = _raw_bytes(self.catalog.path, take_id)
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            first = self.catalog.refresh_derived(take_id, TYPE_TABLE)
            second = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(calls, [("https://api.adsbdb.com/v0/aircraft/deadbe", 3.0)])
        self.assertNotIn("?", calls[0][0])
        self.assertNotIn("callsign", calls[0][0])
        self.assertEqual(_raw_bytes(self.catalog.path, take_id), before)
        self.assertIsNone(first["reg"])
        self.assertIsNone(first["enthusiast_type"])
        self.assertIsNone(second["model"])
        conn = sqlite3.connect(self.catalog.path)
        try:
            cached = conn.execute(
                "SELECT hit, aircraft_json, fetched_at FROM adsbdb_cache WHERE hex = ?",
                ("deadbe",),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(cached[0], 0)
        self.assertIsNone(cached[1])
        self.assertTrue(cached[2])

    def test_detail_route_returns_stcs_and_suffix(self):
        take_id, _raw = self._take()
        self.catalog.upsert_derived(
            take_id,
            {
                "callsign": "DAL2614",
                "reg": "N382DN",
                "model": "A321-211",
                "manufacturer": "AIRBUS",
                "engine_manufacturer": "CFM INTL",
                "engine_model": "CFM56-5B3/3",
                "enthusiast_type": "SL",
                "registry_hit": 1,
            },
        )
        conn = sqlite3.connect(self.catalog.path)
        try:
            conn.execute(
                """
                INSERT INTO airframe_stcs (hex, stc_number, title, holder, source_name, parsed_at)
                VALUES ('a46310', 'SA02261AT', 'PowerFlow exhaust, quiet kit', 'PowerFlow Systems Inc.', 'N382DN/alteration.txt', 't')
                """
            )
            conn.commit()
        finally:
            conn.close()
        httpd = make_server(self.catalog, "127.0.0.1", 0)
        host, port = httpd.server_address
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection((host, port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.01)
            else:
                self.fail(f"review API did not listen on {host}:{port}")
            with urllib.request.urlopen(f"http://{host}:{port}/takes/{take_id}") as response:
                body = json.loads(response.read().decode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        self.assertEqual(body["model"], "A321-211")
        self.assertEqual(body["enthusiast_type"], "SL")
        self.assertEqual(
            body["stcs"],
            [{
                "number": "SA02261AT",
                "title": "PowerFlow exhaust, quiet kit",
                "holder": "PowerFlow Systems Inc.",
            }],
        )
        self.assertEqual(body["engine_model"], "CFM56-5B3/3")


class ConsoleStcMarkupTests(unittest.TestCase):
    def test_suffix_sits_with_engine_and_empty_stc_list_is_blank(self):
        with open(os.path.join(ROOT, "console", "index.html"), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("detail.engine_model", text)
        self.assertIn("detail.enthusiast_type", text)
        self.assertIn("detail.stcs", text)
        self.assertIn("detail-stcs", text)
        self.assertIn("stcs.replaceChildren()", text)
        self.assertNotIn("No STC", text)


if __name__ == "__main__":
    unittest.main()
