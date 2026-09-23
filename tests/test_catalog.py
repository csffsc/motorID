import os
import sqlite3
import tempfile
import unittest

from catalog import (
    Catalog,
    audio_fields_from_stdout,
    resolve_db_path,
    wav_catalog_path,
)


class ResolveDbPathTests(unittest.TestCase):
    def test_default_is_motorid_sqlite_in_cwd(self):
        with tempfile.TemporaryDirectory() as folder:
            path = resolve_db_path(environ={}, cwd=folder)
        self.assertEqual(path, os.path.join(folder, "motorid.sqlite"))

    def test_motorid_db_overrides_cwd(self):
        with tempfile.TemporaryDirectory() as folder:
            custom = os.path.join(folder, "custom.sqlite")
            path = resolve_db_path(environ={"MOTORID_DB": custom}, cwd=folder)
        self.assertEqual(path, custom)

    def test_blank_motorid_db_falls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            path = resolve_db_path(environ={"MOTORID_DB": "  "}, cwd=folder)
        self.assertEqual(os.path.basename(path), "motorid.sqlite")


class CatalogSchemaTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "motorid.sqlite")
        self.catalog = Catalog(self.path)

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()

    def test_migrate_creates_tables_and_is_idempotent(self):
        self.catalog.migrate()
        self.catalog.migrate()
        self.assertEqual(
            self.catalog.table_names(),
            [
                "adsbdb_cache",
                "adsbdb_jobs",
                "aircraft_json_snapshots",
                "airframe_stcs",
                "derived",
                "reviews",
                "sbs_lines",
                "takes",
            ],
        )
        self.assertEqual(
            self.catalog.column_types("reviews"),
            [
                ("take_id", "INTEGER"),
                ("verdict", "TEXT"),
                ("note", "TEXT"),
                ("reviewed_at", "TEXT"),
            ],
        )

    def test_journal_mode_is_wal(self):
        self.assertEqual(self.catalog.journal_mode(), "wal")

    def test_no_blob_columns(self):
        for table in self.catalog.table_names():
            for name, declared in self.catalog.column_types(table):
                self.assertNotIn("BLOB", declared.upper(), f"{table}.{name}")

    def test_wav_path_starts_null_and_patch_fills_stats(self):
        take_id = self.catalog.open_take("ac90a8", "2026-09-22T04:00:00+00:00", 4.0, 10000)
        self.assertIsNone(self.catalog.take(take_id)["wav_path"])
        self.catalog.patch_audio(
            take_id,
            "recording_ac90a8_mean_0.010_range_0.500.wav",
            32000,
            90,
            "USB",
            0.010,
            0.500,
        )
        row = self.catalog.take(take_id)
        self.assertEqual(row["wav_path"], "recording_ac90a8_mean_0.010_range_0.500.wav")
        self.assertEqual(row["audio_fs"], 32000)
        self.assertEqual(row["audio_duration_s"], 90)
        self.assertEqual(row["audio_device"], "USB")
        self.assertAlmostEqual(row["audio_mean"], 0.010)
        self.assertAlmostEqual(row["audio_range"], 0.500)
        self.assertEqual(row["fence_radius_km"], 4.0)
        self.assertEqual(row["altitude_breach_ft"], 10000)

    def test_wav_bytes_are_not_stored(self):
        wav = os.path.join(self._dir.name, "recording_ac90a8.wav")
        with open(wav, "wb") as handle:
            handle.write(b"\x00" * (256 * 1024))
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.patch_audio(take_id, os.path.basename(wav), 32000, 90, "USB", 0.0, 0.1)
        self.catalog.close()
        db_size = os.path.getsize(self.path)
        wav_size = os.path.getsize(wav)
        self.assertGreater(wav_size, 200 * 1024)
        self.assertLess(db_size, wav_size / 4)
        conn = sqlite3.connect(self.path)
        try:
            stored = conn.execute("SELECT wav_path FROM takes").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(stored, "recording_ac90a8.wav")
        with open(self.path, "rb") as handle:
            blob = handle.read()
        self.assertNotIn(b"RIFF", blob)
        self.assertLess(blob.count(b"\x00" * 64), wav_size)

    def test_second_take_does_not_share_lines(self):
        first = self.catalog.open_take("ac90a8", "t1", 4.0, 10000)
        second = self.catalog.open_take("ac90a8", "t2", 4.0, 10000)
        self.catalog.insert_sbs_lines(
            first,
            [{"recv_at": "t", "raw": "MSG,1,first", "msg_type": "1", "parsed": None}],
        )
        self.catalog.insert_sbs_lines(
            second,
            [{"recv_at": "t", "raw": "MSG,3,second", "msg_type": "3", "parsed": None}],
        )
        self.assertEqual([row["raw"] for row in self.catalog.sbs_lines(first)], ["MSG,1,first"])
        self.assertEqual([row["raw"] for row in self.catalog.sbs_lines(second)], ["MSG,3,second"])
        self.assertNotEqual(first, second)


class AudioStdoutTests(unittest.TestCase):
    def test_relative_wav_path_mean_range_and_rate(self):
        stdout = (
            "Using input device 1 (USB PnP Audio Device) at 32000 Hz\n"
            "Recording stopped and saved to recording_ac90a8_mean_0.010_range_0.500.wav\n"
        )
        fields = audio_fields_from_stdout(stdout, "USB", 90)
        self.assertEqual(fields["wav_path"], "recording_ac90a8_mean_0.010_range_0.500.wav")
        self.assertEqual(fields["audio_fs"], 32000)
        self.assertEqual(fields["audio_device"], "USB")
        self.assertEqual(fields["audio_duration_s"], 90)
        self.assertAlmostEqual(fields["audio_mean"], 0.010)
        self.assertAlmostEqual(fields["audio_range"], 0.500)

    def test_absolute_saved_path_is_stored_as_basename(self):
        printed = wav_catalog_path("/tmp/takes/recording_ac90a8_mean_1.000_range_2.000.wav")
        self.assertEqual(printed, "recording_ac90a8_mean_1.000_range_2.000.wav")
        self.assertFalse(os.path.isabs(printed))


if __name__ == "__main__":
    unittest.main()
