"""Stdlib checks for the Pi user units. No systemd install required."""

import os
import unittest

from catalog import DATA_RECORDING_DIR

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNIT_DIR = os.path.join(ROOT, "deploy", "user")
GEOFENCE = "motorid-geofence.service"
REVIEW = "motorid-review-api.service"
DUMP978 = "motorid-dump978.service"
WORKDIR = "%h/Code/motorID"
PYTHON = "%h/Code/motorID/.venv/bin/python"


def parse_unit(text):
    sections = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, {})
            continue
        if current is None or "=" not in line:
            raise ValueError(f"invalid unit line: {raw}")
        key, value = line.split("=", 1)
        sections[current].setdefault(key.strip(), []).append(value.strip())
    return sections


def read_unit(name):
    path = os.path.join(UNIT_DIR, name)
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def load_unit(name):
    return parse_unit(read_unit(name))


class SystemdUnitTests(unittest.TestCase):
    def test_only_the_long_running_programs_are_services(self):
        names = sorted(os.listdir(UNIT_DIR))
        self.assertEqual(names, [DUMP978, GEOFENCE, REVIEW])

    def test_dump978_unit_binds_fly978_on_loopback(self):
        unit = load_unit(DUMP978)
        service = unit["Service"]
        start = " ".join(service["ExecStart"])
        pre = " ".join(service["ExecStartPre"])
        self.assertIn("dump978-fa", start)
        self.assertIn("driver=rtlsdr,serial=fly978", start)
        self.assertIn("127.0.0.1:30978", start)
        self.assertIn("require-fly978", pre)
        self.assertEqual(service["Restart"], ["on-failure"])
        self.assertEqual(unit["Install"]["WantedBy"], ["default.target"])
        blob = read_unit(DUMP978)
        self.assertNotIn("00000001", blob)
        self.assertNotIn("raw_in", blob)
        self.assertNotIn("0.0.0.0", blob)
        self.assertNotIn("rtl_adsb", blob)
        self.assertNotIn("sudo", blob)

    def test_geofence_unit_records_from_usb_in_the_pi_checkout(self):
        unit = load_unit(GEOFENCE)
        service = unit["Service"]
        self.assertEqual(service["WorkingDirectory"], [WORKDIR])
        self.assertEqual(service["ExecStart"], [f"{PYTHON} geofence.py"])
        self.assertIn("MOTORID_AUDIO_DEVICE=USB", service["Environment"])
        self.assertIn(
            f"MOTORID_FAA_DB={DATA_RECORDING_DIR}/faa_registry.sqlite",
            service["Environment"],
        )
        self.assertIn("DUMP1090_HOST=127.0.0.1", service["Environment"])
        self.assertIn("DUMP1090_PORT=30003", service["Environment"])
        self.assertEqual(service["Restart"], ["on-failure"])
        self.assertEqual(unit["Install"]["WantedBy"], ["default.target"])
        blob = read_unit(GEOFENCE)
        self.assertNotIn("MOTORID_RECORD", blob)
        self.assertNotIn("EnvironmentFile", blob)
        self.assertNotIn("tailscale", blob.lower())
        self.assertNotIn("User=", blob)

    def test_review_api_stays_on_the_loopback_default(self):
        unit = load_unit(REVIEW)
        service = unit["Service"]
        self.assertEqual(service["WorkingDirectory"], [WORKDIR])
        self.assertEqual(service["ExecStart"], [f"{PYTHON} review_api.py"])
        self.assertEqual(service["Restart"], ["on-failure"])
        self.assertEqual(unit["Install"]["WantedBy"], ["default.target"])
        blob = read_unit(REVIEW)
        self.assertNotIn("--port", blob)
        self.assertNotIn("--host", blob)
        self.assertNotIn("8766", blob)
        self.assertNotIn("0.0.0.0", blob)
        self.assertNotIn("tailscale", blob.lower())
        self.assertNotIn("EnvironmentFile", blob)
        self.assertNotIn("MOTORID_RECORD", blob)

    def test_install_instructions_cover_enable_start_and_stop(self):
        path = os.path.join(ROOT, "installation_instructions.md")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        for snippet in (
            "deploy/user/motorid-geofence.service",
            "deploy/user/motorid-review-api.service",
            "loginctl enable-linger sdr",
            "systemctl --user daemon-reload",
            "systemctl --user enable --now motorid-geofence.service motorid-review-api.service",
            "systemctl --user stop motorid-geofence.service motorid-review-api.service",
            "systemctl --user start motorid-geofence.service motorid-review-api.service",
            "systemctl --user status motorid-geofence.service motorid-review-api.service",
            "MOTORID_AUDIO_DEVICE=USB",
            "127.0.0.1:8765",
        ):
            self.assertIn(snippet, text)
