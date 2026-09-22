import json
import os
import tempfile
import unittest

from aircraft_json import aircraft_json_path, load_aircraft_object


class AircraftJsonPathTests(unittest.TestCase):
    def test_default_is_local_readsb_file(self):
        self.assertEqual(
            aircraft_json_path(environ={}),
            "/run/readsb/aircraft.json",
        )

    def test_http_is_rejected(self):
        with self.assertRaises(ValueError):
            aircraft_json_path(environ={"MOTORID_AIRCRAFT_JSON": "http://sdrpi/aircraft.json"})
        with self.assertRaises(ValueError):
            load_aircraft_object("https://example.test/aircraft.json", "ac90a8")


class LoadAircraftObjectTests(unittest.TestCase):
    def test_full_object_keeps_extra_keys(self):
        payload = {
            "now": 1,
            "aircraft": [
                {
                    "hex": "ac90a8",
                    "flight": "UAL123",
                    "r": "N12345",
                    "t": "B738",
                    "category": "A3",
                    "alt_baro": 9600,
                    "extra_note": "keep-me",
                },
                {"hex": "a12ae4", "t": "C172", "r": "N999"},
            ],
        }
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "aircraft.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            found = load_aircraft_object(path, "AC90A8")
        self.assertEqual(found["extra_note"], "keep-me")
        self.assertEqual(found["t"], "B738")
        self.assertEqual(found["r"], "N12345")
        self.assertIn("alt_baro", found)
        self.assertNotEqual(set(found), {"r", "t"})

    def test_missing_file_and_missing_hex_are_none(self):
        self.assertIsNone(load_aircraft_object("/no/such/aircraft.json", "ac90a8"))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "aircraft.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"aircraft": [{"hex": "aaaaaa", "t": "B738"}]}, handle)
            self.assertIsNone(load_aircraft_object(path, "ac90a8"))


if __name__ == "__main__":
    unittest.main()
