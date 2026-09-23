import os
import tempfile
import unittest

from catalog import Catalog
from derive import address_is_non_icao, build_derived
from type_designator import DEFAULT_TYPE_TABLE, load_type_table, lookup_type

from tests.sbs_lines import msg1, msg3

TYPE_TABLE = {
    "B738": {"manufacturer": "BOEING", "model": "737-800", "submodel": "737-800"},
}


def _line(raw, msg_type=None, parsed=None):
    return {"recv_at": "t", "raw": raw, "msg_type": msg_type, "parsed": parsed}


class LookupTypeTests(unittest.TestCase):
    def test_b738_expands(self):
        found = lookup_type("b738", TYPE_TABLE)
        self.assertTrue(found["hit"])
        self.assertEqual(found["manufacturer"], "BOEING")
        self.assertEqual(found["model"], "737-800")
        self.assertEqual(found["submodel"], "737-800")

    def test_unknown_and_missing_are_null(self):
        for code in (None, "", "C172", "NOPE"):
            found = lookup_type(code, TYPE_TABLE)
            self.assertFalse(found["hit"])
            self.assertIsNone(found["manufacturer"])
            self.assertIsNone(found["model"])
            self.assertIsNone(found["submodel"])

    def test_vendored_table_has_b738(self):
        table = load_type_table(DEFAULT_TYPE_TABLE)
        found = lookup_type("B738", table)
        self.assertEqual(found["manufacturer"], "BOEING")
        self.assertEqual(found["model"], "737-800")


class BuildDerivedTests(unittest.TestCase):
    def test_non_icao_classification_uses_raw_marker_and_parsed_flag(self):
        raw_only = [_line(msg1(icao="~AC90A8"), "1", {"addr_non_icao": False})]
        parsed_only = [_line(msg1(), "1", {"addr_non_icao": True})]
        self.assertTrue(address_is_non_icao("ac90a8", raw_only))
        self.assertTrue(address_is_non_icao("ac90a8", parsed_only))
        self.assertFalse(address_is_non_icao("ac90a8", [_line(msg1())]))

    def test_callsign_comes_from_msg1_not_msg3(self):
        lines = [
            _line(msg1(callsign="UAL123"), "1", {"msg_type": "1", "callsign": "UAL123", "icao24": "ac90a8", "addr_non_icao": False}),
            _line(msg3(callsign="NOT_THIS"), "3", {"msg_type": "3", "callsign": "NOT_THIS", "icao24": "ac90a8", "addr_non_icao": False}),
        ]
        row = build_derived("ac90a8", lines, {"t": "B738", "r": "N12345", "category": "A3"}, TYPE_TABLE)
        self.assertEqual(row["callsign"], "UAL123")
        self.assertEqual(row["icao_type"], "B738")
        self.assertEqual(row["reg"], "N12345")
        self.assertEqual(row["category"], "A3")
        self.assertEqual(row["manufacturer"], "BOEING")
        self.assertFalse(row["addr_non_icao"])

    def test_msg3_callsign_alone_is_not_invented(self):
        lines = [
            _line(msg3(callsign="ONLY3"), "3", {"msg_type": "3", "callsign": "ONLY3", "icao24": "ac90a8", "addr_non_icao": False}),
        ]
        row = build_derived("ac90a8", lines, None, TYPE_TABLE)
        self.assertIsNone(row["callsign"])
        self.assertIsNone(row["icao_type"])
        self.assertFalse(row["lookup_hit"])

    def test_tilde_flag(self):
        raw = msg1(icao="~AC90A8", callsign="N1")
        lines = [_line(raw, "1", {"msg_type": "1", "callsign": "N1", "addr_non_icao": True, "icao24": "ac90a8"})]
        row = build_derived("ac90a8", lines, {"t": "C172"}, TYPE_TABLE)
        self.assertTrue(row["addr_non_icao"])
        self.assertFalse(row["lookup_hit"])
        self.assertIsNone(row["manufacturer"])


class DerivedRoundTripTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()

    def test_recompute_matches_stored_and_does_not_touch_raw(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        raw_line = msg1()
        self.catalog.insert_sbs_lines(
            take_id,
            [{
                "recv_at": "t",
                "raw": raw_line,
                "msg_type": "1",
                "parsed": {
                    "msg_type": "1",
                    "callsign": "UAL123",
                    "icao24": "ac90a8",
                    "addr_non_icao": False,
                },
            }],
        )
        self.catalog.insert_snapshot(
            take_id,
            {"hex": "ac90a8", "t": "B738", "r": "N12345", "category": "A3", "extra_note": "keep-me"},
            "t",
        )
        before = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.catalog.refresh_derived(take_id, TYPE_TABLE)
        after = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.assertEqual(before, after)
        self.assertEqual(after, [raw_line])
        stored = self.catalog.derived(take_id)
        stored.pop("take_id")
        self.assertEqual(stored, self.catalog.recompute_derived(take_id, TYPE_TABLE))
        self.assertEqual(stored["manufacturer"], "BOEING")
        self.assertEqual(stored["model"], "737-800")
        self.assertEqual(stored["submodel"], "737-800")
        self.assertEqual(stored["lookup_hit"], 1)
        payload = self.catalog.snapshot(take_id)["payload"]
        self.assertEqual(payload["extra_note"], "keep-me")

    def test_type_miss_leaves_raw_rows_and_nulls_b_fields(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            take_id,
            [{"recv_at": "t", "raw": msg3(), "msg_type": "3", "parsed": {"msg_type": "3", "icao24": "ac90a8", "addr_non_icao": False}}],
        )
        self.catalog.insert_snapshot(take_id, {"hex": "ac90a8", "t": "C172"}, "t")
        raws = [row["raw"] for row in self.catalog.sbs_lines(take_id)]
        self.catalog.refresh_derived(take_id, TYPE_TABLE)
        self.assertEqual([row["raw"] for row in self.catalog.sbs_lines(take_id)], raws)
        row = self.catalog.derived(take_id)
        self.assertEqual(row["icao_type"], "C172")
        self.assertEqual(row["lookup_hit"], 0)
        self.assertIsNone(row["manufacturer"])
        self.assertIsNone(row["model"])
        self.assertIsNone(row["submodel"])
        self.assertEqual(self.catalog.take_count(), 1)


if __name__ == "__main__":
    unittest.main()
