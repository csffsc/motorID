"""Offline FAA index and the derived join. No download, no live adsbdb."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from email.message import Message
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError

import geofence
from adsbdb import aircraft_url, apply_aircraft, classify_response, enabled, fetch_aircraft
from catalog import Catalog
from faa_registry import (
    backfill,
    backfill_photos,
    build,
    decode_engine_type,
    faa_db_destination,
    lookup,
    resolve_faa_db_path,
    SSD_FAA_DB,
)
from type_designator import load_type_table

from tests.sbs_lines import msg1, msg3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "faa")
TYPE_TABLE = load_type_table()

_POISON = (
    "CODE,MFR,MODEL,TYPE,HORSEPOWER,THRUST\n"
    "13101,NOPE,WRONG-MOTOR,4,99999,00001\n"
)

_ADSB_BODY = {
    "response": {
        "aircraft": {
            "type": "A321 211SL",
            "icao_type": "A321",
            "manufacturer": "Airbus",
            "mode_s": "DEADBE",
            "registration": "N323EZ",
            "registered_owner_country_iso_name": "US",
            "registered_owner_country_name": "United States",
            "registered_owner_operator_flag_code": None,
            "registered_owner": "Example Owner",
            "url_photo": None,
            "url_photo_thumbnail": None,
            "flightroute": {"callsign": "DAL2614", "origin": {"icao_code": "KBOS"}},
        },
        "flightroute": {
            "callsign": "DAL2614",
            "origin": {"icao_code": "KBOS"},
            "destination": {"icao_code": "KATL"},
        },
    }
}


def _write_zip(path, members=None):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("DOCINDEX.txt", _POISON)
        if members is None:
            for name in ("MASTER.txt", "ACFTREF.txt", "ENGINE.txt"):
                archive.write(os.path.join(FIXTURE, name), arcname=f"database/{name}")
        else:
            for name, text in members.items():
                archive.writestr(name, text)


class EngineTypeTests(unittest.TestCase):
    def test_ardata_labels_and_unknown_code_is_not_invented(self):
        expected = {
            "1": "reciprocating",
            "2": "turbo-prop",
            "3": "turbo-shaft",
            "4": "turbo-jet",
            "5": "turbo-fan",
            "6": "ramjet",
            "7": "2 cycle",
            "8": "4 cycle",
            "9": "unknown",
            "10": "electric",
            "11": "rotary",
        }
        for code, label in expected.items():
            self.assertEqual(decode_engine_type(code), (label, code))
        self.assertEqual(decode_engine_type("05"), ("turbo-fan", "5"))
        self.assertEqual(decode_engine_type("99"), (None, "99"))
        self.assertEqual(decode_engine_type(None), (None, None))
        self.assertEqual(decode_engine_type(""), (None, None))
        self.assertIsNone(decode_engine_type("99")[0])


class FaaIndexTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.zip_path = os.path.join(self._dir.name, "ReleasableAircraft.zip")
        self.db_path = os.path.join(self._dir.name, "faa_registry.sqlite")
        _write_zip(self.zip_path)
        self.count = build(self.zip_path, self.db_path)

    def tearDown(self):
        self._dir.cleanup()

    def test_master_fixture_carries_a_bom_and_padded_fields(self):
        with open(os.path.join(FIXTURE, "MASTER.txt"), "rb") as handle:
            raw = handle.read()
        with open(os.path.join(FIXTURE, "ENGINE.txt"), "rb") as handle:
            engine = handle.read()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"A46310    ,", raw)
        self.assertIn(b"032000   ,", engine)

    def test_a46310_joins_engine_and_callsign_is_not_a_key(self):
        self.assertEqual(self.count, 2)
        row = lookup(self.db_path, "a46310")
        self.assertEqual(row["reg"], "N382DN")
        self.assertEqual(row["n_number"], "382DN")
        self.assertEqual(row["mfr"], "AIRBUS")
        self.assertEqual(row["model"], "A321-211")
        self.assertEqual(row["serial_number"], "8854")
        self.assertEqual(row["year_mfr"], "2019")
        self.assertEqual(row["no_eng"], 2)
        self.assertEqual(row["tc_data_sheet"], "A28NM")
        self.assertEqual(row["tc_data_holder"], "AIRBUS SAS")
        self.assertEqual(row["status_code"], "V")
        self.assertEqual(row["engine_mfr"], "CFM INTL")
        self.assertEqual(row["engine_model"], "CFM56-5B3/3")
        self.assertEqual(row["engine_type"], "turbo-fan")
        self.assertEqual(row["engine_type_code"], "5")
        self.assertEqual(row["thrust_lb"], 32000)
        self.assertIsNone(row["horsepower"])
        self.assertEqual(lookup(self.db_path, "A46310"), row)
        self.assertIsNone(lookup(self.db_path, "DAL2614"))
        self.assertIsNone(lookup(self.db_path, "ffffff"))

    def test_piston_keeps_horsepower_and_drops_zero_thrust(self):
        row = lookup(self.db_path, "abc123")
        self.assertEqual(row["reg"], "N12345")
        self.assertEqual(row["mfr"], "CESSNA")
        self.assertEqual(row["model"], "172M")
        self.assertEqual(row["engine_mfr"], "LYCOMING")
        self.assertEqual(row["engine_model"], "O-320-E2D")
        self.assertEqual(row["engine_type"], "reciprocating")
        self.assertEqual(row["horsepower"], 150)
        self.assertIsNone(row["thrust_lb"])

    def test_rebuild_is_idempotent(self):
        before = lookup(self.db_path, "a46310")
        again = build(self.zip_path, self.db_path)
        after = lookup(self.db_path, "A46310")
        self.assertEqual(again, 2)
        self.assertEqual(before, after)
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM faa_aircraft").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)

    def test_header_names_not_column_positions(self):
        master = (
            "PAD,MODE S CODE HEX,STATUS CODE,ENG MFR MDL,SERIAL NUMBER,YEAR MFR,N-NUMBER,MFR MDL CODE\n"
            "IGNORE,A46310,V,13101,8854,2019,382DN,3940005\n"
        )
        with open(os.path.join(FIXTURE, "ACFTREF.txt"), encoding="utf-8") as handle:
            acft = handle.read()
        with open(os.path.join(FIXTURE, "ENGINE.txt"), encoding="utf-8") as handle:
            engine = handle.read()
        path = os.path.join(self._dir.name, "shuffled.zip")
        db_path = os.path.join(self._dir.name, "shuffled.sqlite")
        _write_zip(
            path,
            {
                "nested/MASTER.txt": master,
                "nested/ACFTREF.txt": acft,
                "nested/ENGINE.txt": engine,
            },
        )
        build(path, db_path)
        row = lookup(db_path, "a46310")
        self.assertEqual(row["reg"], "N382DN")
        self.assertEqual(row["model"], "A321-211")
        self.assertEqual(row["engine_model"], "CFM56-5B3/3")
        self.assertNotEqual(row["engine_model"], "WRONG-MOTOR")

    def test_cli_build_writes_the_default_name(self):
        folder = self._dir.name
        env = os.environ.copy()
        env.pop("MOTORID_FAA_DB", None)
        env["PYTHONPATH"] = ROOT
        proc = subprocess.run(
            [sys.executable, "-m", "faa_registry", "build", self.zip_path],
            cwd=folder,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        db_path = os.path.join(folder, "faa_registry.sqlite")
        self.assertTrue(os.path.isfile(db_path))
        self.assertEqual(lookup(db_path, "a46310")["model"], "A321-211")

    def test_resolve_faa_db_path(self):
        with tempfile.TemporaryDirectory() as folder:
            fallback = os.path.join(folder, "faa_registry.sqlite")
            absent = os.path.join(folder, "no-ssd.sqlite")
            self.assertEqual(
                resolve_faa_db_path(environ={}, cwd=folder, ssd_path=absent),
                fallback,
            )
            self.assertEqual(
                resolve_faa_db_path(
                    environ={"MOTORID_FAA_DB": "  "},
                    cwd=folder,
                    ssd_path=absent,
                ),
                fallback,
            )
            custom = os.path.join(folder, "custom.sqlite")
            self.assertEqual(
                faa_db_destination(environ={"MOTORID_FAA_DB": custom}, cwd=folder),
                custom,
            )
            self.assertEqual(
                resolve_faa_db_path(
                    environ={"MOTORID_FAA_DB": custom},
                    cwd=folder,
                    ssd_path=absent,
                ),
                fallback,
            )
            with open(custom, "wb") as handle:
                handle.write(b"")
            self.assertEqual(
                resolve_faa_db_path(
                    environ={"MOTORID_FAA_DB": custom},
                    cwd=folder,
                    ssd_path=absent,
                ),
                custom,
            )
            ssd = os.path.join(folder, "ssd.sqlite")
            with open(ssd, "wb") as handle:
                handle.write(b"")
            self.assertEqual(
                resolve_faa_db_path(environ={}, cwd=folder, ssd_path=ssd),
                ssd,
            )
            self.assertEqual(
                resolve_faa_db_path(
                    environ={"MOTORID_FAA_DB": custom},
                    cwd=folder,
                    ssd_path=ssd,
                ),
                custom,
            )
            self.assertEqual(SSD_FAA_DB, "/mnt/ssd/motorID_data/faa_registry.sqlite")

    def test_backfill_cli_stops_when_the_index_is_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = os.path.join(folder, "missing.sqlite")
            fallback = os.path.join(folder, "faa_registry.sqlite")
            env = os.environ.copy()
            env["MOTORID_FAA_DB"] = missing
            env["PYTHONPATH"] = ROOT
            env.pop("MOTORID_ADSBDB", None)
            proc = subprocess.run(
                [sys.executable, "-m", "faa_registry", "backfill"],
                cwd=folder,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn(f"faa index missing: {fallback}", proc.stderr)
            self.assertFalse(os.path.isfile(os.path.join(folder, "motorid.sqlite")))

    def test_missing_index_does_not_create_a_file(self):
        missing = os.path.join(self._dir.name, "absent.sqlite")
        self.assertIsNone(lookup(missing, "a46310"))
        self.assertFalse(os.path.isfile(missing))


class DerivedJoinTests(unittest.TestCase):
    def setUp(self):
        self._old_adsb = os.environ.get("MOTORID_ADSBDB")
        os.environ.pop("MOTORID_ADSBDB", None)
        self._dir = tempfile.TemporaryDirectory()
        self.zip_path = os.path.join(self._dir.name, "ReleasableAircraft.zip")
        self.db_path = os.path.join(self._dir.name, "faa_registry.sqlite")
        _write_zip(self.zip_path)
        build(self.zip_path, self.db_path)
        self.catalog = Catalog(
            os.path.join(self._dir.name, "motorid.sqlite"),
            faa_db_path=self.db_path,
        )

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()
        if self._old_adsb is None:
            os.environ.pop("MOTORID_ADSBDB", None)
        else:
            os.environ["MOTORID_ADSBDB"] = self._old_adsb

    def test_backfill_rewrites_closed_takes_from_the_faa_index(self):
        os.environ["MOTORID_ADSBDB"] = "1"
        first = self.catalog.open_take("a46310", "t1", 4.0, 10000)
        second = self.catalog.open_take("A46310", "t2", 4.0, 10000)
        self.catalog.upsert_derived(first, {"model": None, "engine_model": None})
        self.catalog.upsert_derived(second, {"model": None, "engine_model": None})

        def explode(_hex_code):
            raise AssertionError("network")

        self.catalog.adsbdb_fetch = explode
        count, hits = backfill(self.catalog, TYPE_TABLE)
        self.assertEqual((count, hits), (2, 2))
        self.assertEqual(self.catalog.derived(first)["engine_model"], "CFM56-5B3/3")
        self.assertEqual(self.catalog.derived(second)["model"], "A321-211")

    def test_backfill_cli_reports_the_index_and_the_hits(self):
        self.catalog.open_take("a46310", "t1", 4.0, 10000)
        self.catalog.open_take("4007f2", "t2", 4.0, 10000)
        catalog_path = os.path.join(self._dir.name, "motorid.sqlite")
        env = os.environ.copy()
        env["MOTORID_FAA_DB"] = self.db_path
        env["MOTORID_DB"] = catalog_path
        env["PYTHONPATH"] = ROOT
        env.pop("MOTORID_ADSBDB", None)
        proc = subprocess.run(
            [sys.executable, "-m", "faa_registry", "backfill"],
            cwd=self._dir.name,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"faa index: {self.db_path}", proc.stdout)
        self.assertIn(f"catalog: {catalog_path}", proc.stdout)
        self.assertIn("rewrote 2 takes, 1 registry hit", proc.stdout)
        stored = {row_id: self.catalog.derived(row_id) for row_id in (1, 2)}
        self.assertEqual(stored[1]["model"], "A321-211")
        self.assertEqual(stored[1]["registry_hit"], 1)
        self.assertEqual(stored[2]["registry_hit"], 0)

    def test_photo_backfill_fetches_an_faa_hit_once(self):
        self.catalog.open_take("a46310", "t1", 4.0, 10000)
        self.catalog.open_take("a46310", "t2", 4.0, 10000)
        calls = []

        def fetch(hex_code):
            calls.append(hex_code)
            return {
                "hit": True,
                "aircraft": {
                    "url_photo": "https://example.test/n382dn.jpg",
                    "type": "A321 211SL",
                },
            }

        fetched, skipped = backfill_photos(self.catalog, fetch)
        self.assertEqual((fetched, skipped), (1, 0))
        self.assertEqual(calls, ["a46310"])
        again, skipped_again = backfill_photos(self.catalog, fetch)
        self.assertEqual((again, skipped_again), (0, 1))
        self.assertEqual(len(calls), 1)
        os.environ["MOTORID_ADSBDB"] = "1"
        self.assertEqual(backfill(self.catalog, TYPE_TABLE)[0], 2)
        self.assertEqual(
            self.catalog.derived(self.catalog.take_ids()[0])["enthusiast_type"],
            "SL",
        )

    def test_photo_backfill_skips_non_icao_and_retries_transient_failure(self):
        hidden = self.catalog.open_take("ac90a8", "t1", 4.0, 10000)
        self.catalog.upsert_derived(hidden, {"addr_non_icao": 1})
        self.catalog.open_take("not-a-hex", "t2", 4.0, 10000)
        self.catalog.open_take("~ac90a8", "t3", 4.0, 10000)
        calls = []

        def fetch(hex_code):
            calls.append(hex_code)
            return None

        fetched, skipped = backfill_photos(self.catalog, fetch)
        self.assertEqual((fetched, skipped, calls), (0, 0, []))

        self.catalog.open_take("a46310", "t4", 4.0, 10000)
        fetched, skipped = backfill_photos(self.catalog, fetch)
        self.assertEqual((fetched, skipped), (0, 0))
        self.assertEqual(calls, ["a46310"])
        self.assertIsNone(self.catalog.cached_aircraft("a46310"))
        backfill_photos(self.catalog, fetch)
        self.assertEqual(calls, ["a46310", "a46310"])

    def _take(self, icao24, snapshot, callsign="DAL2614"):
        take_id = self.catalog.open_take(icao24, "t", 4.0, 10000)
        raw = msg1(icao=icao24, callsign=callsign)
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw,
                "msg_type": "1",
                "parsed": {
                    "msg_type": "1",
                    "callsign": callsign,
                    "icao24": icao24.lower(),
                    "addr_non_icao": False,
                },
            }],
        )
        if snapshot is not None:
            self.catalog.insert_snapshot(take_id, snapshot, "t")
        self.catalog.replace_review(take_id, "good", "keep", "t")
        return take_id, raw

    def test_a46310_wins_over_type_table_and_leaves_sbs_alone(self):
        self.assertEqual(TYPE_TABLE["A321"]["submodel"], "A321-200")
        take_id, raw = self._take(
            "a46310",
            {"hex": "a46310", "t": "A321", "r": "NWRONG", "category": "A3"},
        )
        before = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual([row["raw"] for row in self.catalog.sbs_lines(take_id)], before)
        self.assertEqual(before, [raw])
        stored = self.catalog.derived(take_id)
        stored.pop("take_id")
        self.assertEqual(stored, self.catalog.recompute_derived(take_id, TYPE_TABLE))
        self.assertEqual(stored["callsign"], "DAL2614")
        self.assertEqual(stored["reg"], "N382DN")
        self.assertEqual(stored["icao_type"], "A321")
        self.assertEqual(stored["manufacturer"], "AIRBUS")
        self.assertEqual(stored["model"], "A321-211")
        self.assertEqual(stored["lookup_hit"], 1)
        self.assertEqual(stored["registry_hit"], 1)
        self.assertEqual(stored["serial_number"], "8854")
        self.assertEqual(stored["year_mfr"], "2019")
        self.assertEqual(stored["n_engines"], 2)
        self.assertEqual(stored["tc_data_sheet"], "A28NM")
        self.assertEqual(stored["tc_data_holder"], "AIRBUS SAS")
        self.assertEqual(stored["faa_status"], "V")
        self.assertEqual(stored["engine_manufacturer"], "CFM INTL")
        self.assertEqual(stored["engine_model"], "CFM56-5B3/3")
        self.assertEqual(stored["engine_type"], "turbo-fan")
        self.assertEqual(stored["engine_thrust_lb"], 32000)
        self.assertIsNone(stored["engine_horsepower"])
        review = self.catalog.review_row(take_id)
        self.assertEqual(review["verdict"], "good")
        self.assertEqual(review["note"], "keep")

    def test_uppercase_hex_matches(self):
        take_id, _raw = self._take(
            "A46310",
            {"hex": "A46310", "t": "A321", "r": "NWRONG"},
        )
        row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(row["reg"], "N382DN")
        self.assertEqual(row["model"], "A321-211")
        self.assertEqual(row["registry_hit"], 1)

    def test_unknown_hex_keeps_type_table(self):
        take_id, raw = self._take(
            "ac90a8",
            {"hex": "ac90a8", "t": "B738", "r": "N12345"},
            callsign="UAL123",
        )
        before = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual([line["raw"] for line in self.catalog.sbs_lines(take_id)], before)
        self.assertEqual(before, [raw])
        self.assertEqual(row["registry_hit"], 0)
        self.assertEqual(row["lookup_hit"], 1)
        self.assertEqual(row["manufacturer"], "BOEING")
        self.assertEqual(row["model"], "737-800")
        self.assertEqual(row["reg"], "N12345")
        self.assertEqual(row["callsign"], "UAL123")
        self.assertIsNone(row["engine_model"])
        self.assertIsNone(row["engine_thrust_lb"])

    def test_missing_faa_db_does_not_break_refresh(self):
        missing = os.path.join(self._dir.name, "missing.sqlite")
        self.catalog.faa_db_path = missing
        take_id, raw = self._take(
            "ac90a8",
            {"hex": "ac90a8", "t": "B738", "r": "N12345"},
            callsign="UAL123",
        )
        before = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertFalse(os.path.isfile(missing))
        self.assertEqual([line["raw"] for line in self.catalog.sbs_lines(take_id)], before)
        self.assertEqual(before, [raw])
        self.assertEqual(row["manufacturer"], "BOEING")
        self.assertEqual(row["model"], "737-800")
        self.assertEqual(row["registry_hit"], 0)
        self.assertEqual(self.catalog.review_row(take_id)["verdict"], "good")

    def test_piston_derived_thrust_stays_null(self):
        take_id, _raw = self._take("abc123", {"hex": "abc123", "t": "C172"}, callsign="N12345")
        row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(row["engine_horsepower"], 150)
        self.assertIsNone(row["engine_thrust_lb"])
        self.assertEqual(row["engine_type"], "reciprocating")
        self.assertEqual(row["model"], "172M")
        self.assertEqual(row["registry_hit"], 1)


class AdsbdbTests(unittest.TestCase):
    def setUp(self):
        self._old_adsb = os.environ.get("MOTORID_ADSBDB")
        os.environ.pop("MOTORID_ADSBDB", None)
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))
        self.calls = []

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()
        if self._old_adsb is None:
            os.environ.pop("MOTORID_ADSBDB", None)
        else:
            os.environ["MOTORID_ADSBDB"] = self._old_adsb

    def _fetch(self, outcome):
        def fake(hex_code):
            self.calls.append(hex_code)
            return outcome
        self.catalog.adsbdb_fetch = fake

    def _empty_take(self, icao24="deadbe", snapshot=None):
        take_id = self.catalog.open_take(icao24, "t", 4.0, 10000)
        raw = msg1(icao=icao24, callsign="UAL123")
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw,
                "msg_type": "1",
                "parsed": {"msg_type": "1", "callsign": "UAL123", "icao24": icao24},
            }],
        )
        if snapshot is not None:
            self.catalog.insert_snapshot(take_id, snapshot, "t")
        return take_id, raw

    def test_url_has_no_callsign_query(self):
        url = aircraft_url("A46310")
        self.assertEqual(url, "https://api.adsbdb.com/v0/aircraft/a46310")
        self.assertNotIn("callsign", url)
        self.assertNotIn("?", url)

    def test_default_is_off(self):
        self.assertFalse(enabled({}))
        self.assertFalse(enabled({"MOTORID_ADSBDB": "0"}))
        self.assertTrue(enabled({"MOTORID_ADSBDB": "1"}))
        self._fetch({"hit": True, "aircraft": {"registration": "N323EZ", "type": "A321 211SL"}})
        take_id, _raw = self._empty_take()
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(self.calls, [])
        self.assertIsNone(row["reg"])
        self.assertIsNone(row["model"])

    def test_200_fills_reg_and_ignores_flightroute(self):
        os.environ["MOTORID_ADSBDB"] = "1"
        body = json.dumps(_ADSB_BODY).encode("utf-8")
        self._fetch(classify_response(200, body))
        parsed = classify_response(200, body)
        self.assertNotIn("flightroute", parsed["aircraft"])
        self.assertNotIn("KBOS", json.dumps(parsed))
        take_id, raw = self._empty_take(
            snapshot={"hex": "deadbe", "t": "B738"},
        )
        before = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
            self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(self.calls, ["deadbe"])
        self.assertEqual([line["raw"] for line in self.catalog.sbs_lines(take_id)], before)
        self.assertEqual(before, [raw])
        self.assertEqual(row["reg"], "N323EZ")
        self.assertEqual(row["manufacturer"], "BOEING")
        self.assertEqual(row["model"], "737-800")
        self.assertNotEqual(row["model"], "A321 211SL")
        self.assertEqual(row["icao_type"], "B738")
        self.assertEqual(row["callsign"], "UAL123")
        self.assertEqual(row["registry_hit"], 0)
        stored = self.catalog.derived(take_id)
        stored.pop("take_id")
        self.assertEqual(stored, self.catalog.recompute_derived(take_id, TYPE_TABLE))
        conn = sqlite3.connect(self.catalog.path)
        try:
            cached = conn.execute("SELECT aircraft_json FROM adsbdb_cache").fetchone()[0]
        finally:
            conn.close()
        self.assertNotIn("flightroute", cached)
        self.assertNotIn("DAL2614", cached)
        self.assertNotIn("KBOS", cached)

    def test_empty_fields_may_fill_from_aircraft_not_from_type(self):
        os.environ["MOTORID_ADSBDB"] = "1"
        self._fetch(classify_response(200, json.dumps(_ADSB_BODY).encode("utf-8")))
        take_id, _raw = self._empty_take()
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            row = self.catalog.refresh_derived(take_id, {})
        self.assertEqual(row["reg"], "N323EZ")
        self.assertEqual(row["manufacturer"], "Airbus")
        self.assertEqual(row["icao_type"], "A321")
        self.assertIsNone(row["model"])
        self.assertEqual(row["callsign"], "UAL123")

    def test_404_leaves_reg_empty_and_caches_the_miss(self):
        os.environ["MOTORID_ADSBDB"] = "1"
        self._fetch(classify_response(404, b'{"response":"unknown aircraft"}'))
        take_id, _raw = self._empty_take()
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            first = self.catalog.refresh_derived(take_id, TYPE_TABLE)
            second = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertIsNone(first["reg"])
        self.assertIsNone(second["reg"])
        self.assertEqual(self.calls, ["deadbe"])
        self.assertIsNone(first["model"])

    def test_fetch_opener_gets_the_aircraft_url_only(self):
        seen = []

        def opener(request, timeout=None):
            seen.append((request.full_url, timeout))
            raise HTTPError(
                request.full_url,
                404,
                "Not Found",
                Message(),
                BytesIO(b'{"response":"unknown aircraft"}'),
            )

        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            result = fetch_aircraft("DEADBE", opener=opener)
        self.assertEqual(result, {"hit": False, "aircraft": None})
        self.assertEqual(seen, [("https://api.adsbdb.com/v0/aircraft/deadbe", 3.0)])

    def test_apply_does_not_copy_type_onto_model(self):
        row = {"reg": None, "manufacturer": "BOEING", "model": "737-800", "icao_type": "B738", "callsign": "UAL123"}
        apply_aircraft(row, {"registration": "N323EZ", "type": "A321 211SL", "manufacturer": "Airbus", "icao_type": "A321"})
        self.assertEqual(row["reg"], "N323EZ")
        self.assertEqual(row["model"], "737-800")
        self.assertEqual(row["manufacturer"], "BOEING")
        self.assertEqual(row["icao_type"], "B738")
        self.assertEqual(row["callsign"], "UAL123")

    def test_faa_hit_does_not_call_adsbdb(self):
        os.environ["MOTORID_ADSBDB"] = "1"
        zip_path = os.path.join(self._dir.name, "ReleasableAircraft.zip")
        db_path = os.path.join(self._dir.name, "faa_registry.sqlite")
        _write_zip(zip_path)
        build(zip_path, db_path)
        self.catalog.faa_db_path = db_path
        self._fetch(classify_response(200, json.dumps(_ADSB_BODY).encode("utf-8")))
        take_id = self.catalog.open_take("a46310", "t", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": msg1(icao="A46310", callsign="DAL2614"),
                "msg_type": "1",
                "parsed": {"msg_type": "1", "callsign": "DAL2614", "icao24": "a46310"},
            }],
        )
        self.catalog.insert_snapshot(take_id, {"hex": "a46310", "t": "A321"}, "t")
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            row = self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual(self.calls, [])
        self.assertEqual(row["model"], "A321-211")
        self.assertEqual(row["reg"], "N382DN")
        self.assertNotEqual(row["model"], "A321 211SL")


class MigrateTests(unittest.TestCase):
    def test_alter_adds_engine_columns_without_rewriting_rows(self):
        folder = tempfile.TemporaryDirectory()
        path = os.path.join(folder.name, "old.sqlite")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE takes (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                icao24 TEXT NOT NULL,
                wav_path TEXT,
                fence_radius_km REAL NOT NULL,
                altitude_breach_ft INTEGER NOT NULL,
                audio_fs INTEGER,
                audio_duration_s REAL,
                audio_device TEXT,
                audio_mean REAL,
                audio_range REAL
            );
            CREATE TABLE sbs_lines (
                id INTEGER PRIMARY KEY,
                take_id INTEGER NOT NULL,
                recv_at TEXT NOT NULL,
                raw TEXT NOT NULL,
                msg_type TEXT,
                parsed_json TEXT
            );
            CREATE TABLE derived (
                take_id INTEGER PRIMARY KEY,
                callsign TEXT,
                reg TEXT,
                icao_type TEXT,
                category TEXT,
                addr_non_icao INTEGER NOT NULL,
                manufacturer TEXT,
                model TEXT,
                submodel TEXT,
                lookup_hit INTEGER NOT NULL
            );
            CREATE TABLE reviews (
                take_id INTEGER PRIMARY KEY,
                verdict TEXT NOT NULL,
                note TEXT,
                reviewed_at TEXT NOT NULL
            );
            INSERT INTO takes (id, started_at, icao24, fence_radius_km, altitude_breach_ft)
            VALUES (1, 't', 'a46310', 4.0, 10000);
            INSERT INTO sbs_lines (take_id, recv_at, raw, msg_type)
            VALUES (1, 't', 'MSG,1,keep-me', '1');
            INSERT INTO derived (take_id, callsign, addr_non_icao, lookup_hit)
            VALUES (1, 'DAL2614', 0, 1);
            INSERT INTO reviews (take_id, verdict, note, reviewed_at)
            VALUES (1, 'good', 'keep', 't');
            """
        )
        conn.commit()
        conn.close()
        catalog = Catalog(path)
        try:
            names = [name for name, _decl in catalog.column_types("derived")]
            for column in (
                "serial_number",
                "year_mfr",
                "n_engines",
                "tc_data_sheet",
                "tc_data_holder",
                "faa_status",
                "engine_manufacturer",
                "engine_model",
                "engine_type",
                "engine_horsepower",
                "engine_thrust_lb",
                "registry_hit",
                "enthusiast_type",
            ):
                self.assertIn(column, names)
            stored = catalog.derived(1)
            self.assertEqual(stored["callsign"], "DAL2614")
            self.assertEqual(stored["registry_hit"], 0)
            self.assertIsNone(stored["engine_model"])
            self.assertEqual(catalog.sbs_lines(1)[0]["raw"], "MSG,1,keep-me")
            self.assertEqual(catalog.review_row(1)["verdict"], "good")
            self.assertEqual(catalog.review_row(1)["note"], "keep")
        finally:
            catalog.close()
            folder.cleanup()


class MissingIndexSessionTests(unittest.TestCase):
    def test_recording_path_still_refreshes(self):
        folder = tempfile.TemporaryDirectory()
        missing = os.path.join(folder.name, "missing.sqlite")
        catalog = Catalog(os.path.join(folder.name, "motorid.sqlite"), faa_db_path=missing)
        try:
            session = geofence.CaptureSession(
                catalog,
                type_table=TYPE_TABLE,
                record_audio=False,
            )
            with patch("sys.stdout", StringIO()):
                take_id = session.ingest(msg3())
            self.assertFalse(os.path.isfile(missing))
            self.assertTrue(catalog.sbs_lines(take_id))
            self.assertEqual(catalog.derived(take_id)["registry_hit"], 0)
        finally:
            catalog.close()
            folder.cleanup()


class ConsoleMarkupTests(unittest.TestCase):
    def test_detail_meta_adds_engine_and_tail(self):
        with open(os.path.join(ROOT, "console", "index.html"), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("row.manufacturer, row.model", text)
        self.assertIn("detail.engine_manufacturer", text)
        self.assertIn("detail.engine_model", text)
        self.assertIn("detail.reg", text)


if __name__ == "__main__":
    unittest.main()
