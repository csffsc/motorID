from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from config import load_config


class LoadConfigTests(unittest.TestCase):
    def _write_yaml(self, body: str) -> str:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".yaml", delete=False, encoding="utf-8"
        )
        handle.write(body)
        handle.close()
        self.addCleanup(lambda: os.unlink(handle.name))
        return handle.name

    def test_linux_code_defaults_when_no_yaml_env_or_flags(self) -> None:
        empty = tempfile.mkdtemp()
        self.addCleanup(lambda: os.rmdir(empty))
        cfg = load_config(
            argv=[],
            environ={},
            platform="linux",
            search_dirs=[Path(empty)],
        )
        self.assertEqual(cfg.readsb.host, "localhost")
        self.assertEqual(cfg.readsb.port, 30003)
        self.assertEqual(cfg.geofence.lat, 42.52862)
        self.assertEqual(cfg.geofence.lon, -71.34803)
        self.assertEqual(cfg.geofence.radius_km, 8.8)
        self.assertEqual(cfg.geofence.alt_baro_max_ft, 7500)
        self.assertTrue(cfg.record.enabled)
        self.assertEqual(cfg.record.idle_seconds, 90)
        self.assertEqual(cfg.record.output_dir, "recordings")
        self.assertEqual(cfg.record.sample_rate_hz, 32000)

    def test_darwin_defaults_host_sdrpi_and_record_off(self) -> None:
        empty = tempfile.mkdtemp()
        self.addCleanup(lambda: os.rmdir(empty))
        cfg = load_config(
            argv=[],
            environ={},
            platform="darwin",
            search_dirs=[Path(empty)],
        )
        self.assertEqual(cfg.readsb.host, "sdrpi")
        self.assertFalse(cfg.record.enabled)

    def test_yaml_overrides_code_defaults(self) -> None:
        path = self._write_yaml(
            "\n".join(
                [
                    "readsb:",
                    "  host: yamlhost",
                    "  port: 39999",
                    "geofence:",
                    "  lat: 1.25",
                    "  lon: 2.5",
                    "  radius_km: 3.0",
                    "  alt_baro_max_ft: 1000",
                    "record:",
                    "  enabled: false",
                    "  idle_seconds: 12",
                    "  output_dir: /tmp/motorid-out",
                    "  sample_rate_hz: 16000",
                ]
            )
        )
        cfg = load_config(
            argv=["--config", path],
            environ={},
            platform="linux",
        )
        self.assertEqual(cfg.readsb.host, "yamlhost")
        self.assertEqual(cfg.readsb.port, 39999)
        self.assertEqual(cfg.geofence.lat, 1.25)
        self.assertEqual(cfg.geofence.lon, 2.5)
        self.assertEqual(cfg.geofence.radius_km, 3.0)
        self.assertEqual(cfg.geofence.alt_baro_max_ft, 1000)
        self.assertFalse(cfg.record.enabled)
        self.assertEqual(cfg.record.idle_seconds, 12)
        self.assertEqual(cfg.record.output_dir, "/tmp/motorid-out")
        self.assertEqual(cfg.record.sample_rate_hz, 16000)

    def test_env_overrides_yaml(self) -> None:
        path = self._write_yaml("readsb:\n  host: yamlhost\n")
        cfg = load_config(
            argv=["--config", path],
            environ={"DUMP1090_HOST": "envhost", "DUMP1090_PORT": "30111", "MOTORID_RECORD": "0"},
            platform="linux",
        )
        self.assertEqual(cfg.readsb.host, "envhost")
        self.assertEqual(cfg.readsb.port, 30111)
        self.assertFalse(cfg.record.enabled)

    def test_flag_overrides_env_and_yaml(self) -> None:
        path = self._write_yaml(
            "readsb:\n  host: yamlhost\n  port: 30003\nrecord:\n  enabled: false\n  idle_seconds: 90\n"
        )
        cfg = load_config(
            argv=[
                "--config",
                path,
                "--host",
                "flaghost",
                "--port",
                "30555",
                "--idle-seconds",
                "45",
                "--record",
            ],
            environ={"DUMP1090_HOST": "envhost", "MOTORID_RECORD": "0"},
            platform="linux",
        )
        self.assertEqual(cfg.readsb.host, "flaghost")
        self.assertEqual(cfg.readsb.port, 30555)
        self.assertEqual(cfg.record.idle_seconds, 45)
        self.assertTrue(cfg.record.enabled)

    def test_no_record_flag_disables_recording(self) -> None:
        cfg = load_config(
            argv=["--no-record"],
            environ={},
            platform="linux",
            search_dirs=[Path(tempfile.mkdtemp())],
        )
        self.assertFalse(cfg.record.enabled)

    def test_missing_config_path_raises(self) -> None:
        missing = str(Path(tempfile.mkdtemp()) / "nope.yaml")
        with self.assertRaises(FileNotFoundError):
            load_config(argv=["--config", missing], environ={}, platform="linux")


if __name__ == "__main__":
    unittest.main()
