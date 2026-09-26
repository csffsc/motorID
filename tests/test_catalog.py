import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from catalog import (
    SCHEMA,
    Catalog,
    audio_fields_from_stdout,
    recording_directory,
    resolve_db_path,
    wav_catalog_path,
)
from take_metrics import ClosestMetrics


class _CoordinatedConnection:
    def __init__(self, connection, migration_barrier):
        object.__setattr__(self, "_connection", connection)
        object.__setattr__(self, "_migration_barrier", migration_barrier)

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def __setattr__(self, name, value):
        setattr(self._connection, name, value)

    def execute(self, sql, parameters=()):
        cursor = self._connection.execute(sql, parameters)
        if sql.strip() == "PRAGMA table_info(takes)":
            try:
                self._migration_barrier.wait(timeout=0.25)
            except threading.BrokenBarrierError:
                pass
        return cursor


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
        take_columns = dict(self.catalog.column_types("takes"))
        self.assertEqual(take_columns["closest_distance_km"], "REAL")
        self.assertEqual(take_columns["closest_altitude_ft"], "REAL")
        self.assertEqual(take_columns["closest_metrics_ready"], "INTEGER")

    def test_migrate_adds_metric_columns_without_altering_existing_take(self):
        old_path = os.path.join(self._dir.name, "old.sqlite")
        conn = sqlite3.connect(old_path)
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
            INSERT INTO takes (
                id, started_at, icao24, wav_path,
                fence_radius_km, altitude_breach_ft
            ) VALUES (
                7, '2026-09-22T04:00:00+00:00', 'ac90a8', 'keep.wav',
                4.0, 10000
            );
            """
        )
        conn.commit()
        conn.close()

        migrated = Catalog(old_path)
        try:
            row = migrated.take(7)
            self.assertEqual(row["id"], 7)
            self.assertEqual(row["started_at"], "2026-09-22T04:00:00+00:00")
            self.assertEqual(row["icao24"], "ac90a8")
            self.assertEqual(row["wav_path"], "keep.wav")
            self.assertEqual(row["fence_radius_km"], 4.0)
            self.assertEqual(row["altitude_breach_ft"], 10000)
            self.assertIsNone(row["closest_distance_km"])
            self.assertIsNone(row["closest_altitude_ft"])
            self.assertEqual(row["closest_metrics_ready"], 0)
        finally:
            migrated.close()

    def test_concurrent_migrations_serialize_and_preserve_existing_data(self):
        old_path = os.path.join(self._dir.name, "concurrent.sqlite")
        legacy_schema = (
            SCHEMA.replace("    closest_distance_km REAL,\n", "")
            .replace("    closest_altitude_ft REAL,\n", "")
            .replace(
                "    closest_metrics_ready INTEGER NOT NULL DEFAULT 0\n",
                "    audio_range REAL\n",
            )
            .replace("    audio_range REAL,\n", "", 1)
        )
        conn = sqlite3.connect(old_path)
        conn.executescript(legacy_schema)
        conn.execute(
            """
            INSERT INTO takes (
                id, started_at, icao24, wav_path,
                fence_radius_km, altitude_breach_ft
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (7, "2026-09-22T04:00:00+00:00", "ac90a8", "keep.wav", 4.0, 10000),
        )
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()

        migration_barrier = threading.Barrier(2)
        original_connect = sqlite3.connect
        catalogs = []
        errors = []

        def coordinated_connect(*args, **kwargs):
            kwargs["timeout"] = 1.0
            return _CoordinatedConnection(
                original_connect(*args, **kwargs),
                migration_barrier,
            )

        def open_catalog():
            try:
                catalogs.append(Catalog(old_path))
            except Exception as exc:
                errors.append(exc)

        with mock.patch("catalog.sqlite3.connect", side_effect=coordinated_connect):
            threads = [threading.Thread(target=open_catalog) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)

        try:
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            self.assertEqual(len(catalogs), 2)
            for catalog in catalogs:
                row = catalog.take(7)
                self.assertEqual(row["wav_path"], "keep.wav")
                self.assertIsNone(row["closest_distance_km"])
                self.assertIsNone(row["closest_altitude_ft"])
                self.assertEqual(row["closest_metrics_ready"], 0)
        finally:
            for catalog in catalogs:
                catalog.close()

    def test_journal_mode_is_wal(self):
        self.assertEqual(self.catalog.journal_mode(), "wal")

    def test_sbs_lines_query_uses_take_id_id_index(self):
        conn = sqlite3.connect(self.path)
        try:
            indexes = {
                row[1]
                for row in conn.execute("PRAGMA index_list(sbs_lines)").fetchall()
            }
            plan = conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT * FROM sbs_lines WHERE take_id=? ORDER BY id
                """,
                (1,),
            ).fetchall()
        finally:
            conn.close()

        self.assertIn("idx_sbs_lines_take_id_id", indexes)
        self.assertTrue(
            any(
                "USING INDEX idx_sbs_lines_take_id_id" in row[3]
                for row in plan
            ),
            plan,
        )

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

    def test_closest_metrics_replace_as_one_pair_only_when_closer(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.assertTrue(
            self.catalog.record_closest_metrics(
                take_id,
                ClosestMetrics(2.0, 2000.0),
            )
        )
        self.assertFalse(
            self.catalog.record_closest_metrics(
                take_id,
                ClosestMetrics(3.0, 500.0),
            )
        )
        self.assertTrue(
            self.catalog.record_closest_metrics(
                take_id,
                ClosestMetrics(1.0, 1500.0),
            )
        )
        row = self.catalog.take(take_id)
        self.assertEqual(row["closest_distance_km"], 1.0)
        self.assertEqual(row["closest_altitude_ft"], 1500.0)
        self.assertEqual(row["closest_metrics_ready"], 1)
        review_row = self.catalog.review_row(take_id)
        self.assertEqual(review_row["closest_distance_km"], 1.0)
        self.assertEqual(review_row["closest_altitude_ft"], 1500.0)
        self.assertEqual(review_row["closest_metrics_ready"], 1)

    def test_mark_closest_metrics_ready_leaves_metric_values_null(self):
        take_id = self.catalog.open_take("ac90a8", "t", 4.0, 10000)
        self.catalog.mark_closest_metrics_ready(take_id)
        row = self.catalog.take(take_id)
        self.assertIsNone(row["closest_distance_km"])
        self.assertIsNone(row["closest_altitude_ft"])
        self.assertEqual(row["closest_metrics_ready"], 1)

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


class SeenBeforeTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.catalog = Catalog(os.path.join(self._dir.name, "motorid.sqlite"))

    def tearDown(self):
        self.catalog.close()
        self._dir.cleanup()

    def test_earlier_stable_hex_sets_count_and_previous_time(self):
        first = self.catalog.open_take("ac90a8", "2026-09-22T03:00:00+00:00", 4.0, 10000)
        second = self.catalog.open_take("AC90A8", "2026-09-22T04:00:00+00:00", 4.0, 10000)
        third = self.catalog.open_take("ac90a8", "2026-09-22T05:00:00+00:00", 4.0, 10000)
        other = self.catalog.open_take("a12ae4", "2026-09-22T06:00:00+00:00", 4.0, 10000)

        earliest = self.catalog.review_row(first)
        self.assertFalse(earliest["seen_before"])
        self.assertEqual(earliest["prior_count"], 0)
        self.assertIsNone(earliest["prior_started_at"])

        middle = self.catalog.review_row(second)
        self.assertTrue(middle["seen_before"])
        self.assertEqual(middle["prior_count"], 1)
        self.assertEqual(middle["prior_started_at"], "2026-09-22T03:00:00+00:00")

        latest = self.catalog.review_row(third)
        self.assertTrue(latest["seen_before"])
        self.assertEqual(latest["prior_count"], 2)
        self.assertEqual(latest["prior_started_at"], "2026-09-22T04:00:00+00:00")
        self.assertEqual(self.catalog.take(third)["fence_radius_km"], 4.0)
        self.assertEqual(self.catalog.take(third)["altitude_breach_ft"], 10000)
        self.assertIsNone(self.catalog.take(third)["wav_path"])
        self.assertIsNone(self.catalog.take(third)["audio_duration_s"])

        listed = self.catalog.list_review_rows(1)
        self.assertEqual(listed[0]["id"], other)
        self.assertFalse(listed[0]["seen_before"])
        limited = self.catalog.list_review_rows(2)
        self.assertEqual(limited[1]["id"], third)
        self.assertEqual(limited[1]["prior_count"], 2)
        self.assertEqual(limited[1]["prior_started_at"], "2026-09-22T04:00:00+00:00")

    def test_non_icao_and_unstable_hex_are_not_seen_before(self):
        self.catalog.open_take("ac90a8", "2026-09-22T03:00:00+00:00", 4.0, 10000)
        non_icao = self.catalog.open_take("ac90a8", "2026-09-22T04:00:00+00:00", 4.0, 10000)
        self.catalog.upsert_derived(non_icao, {"addr_non_icao": 1})
        stable = self.catalog.open_take("ac90a8", "2026-09-22T05:00:00+00:00", 4.0, 10000)
        self.catalog.upsert_derived(stable, {"addr_non_icao": 0})

        hidden = self.catalog.review_row(non_icao)
        self.assertFalse(hidden["seen_before"])
        self.assertEqual(hidden["prior_count"], 0)
        self.assertIsNone(hidden["prior_started_at"])

        visible = self.catalog.review_row(stable)
        self.assertTrue(visible["seen_before"])
        self.assertEqual(visible["prior_count"], 1)
        self.assertEqual(visible["prior_started_at"], "2026-09-22T03:00:00+00:00")

        for hex_code in ("not-a-hex", "~ac90a8", "abc12", "abcdefg"):
            self.catalog.open_take(hex_code, "t1", 4.0, 10000)
            again = self.catalog.open_take(hex_code, "t2", 4.0, 10000)
            row = self.catalog.review_row(again)
            self.assertFalse(row["seen_before"], hex_code)
            self.assertEqual(row["prior_count"], 0, hex_code)
            self.assertIsNone(row["prior_started_at"], hex_code)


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

    def test_recording_directory_uses_ssd_when_writable(self):
        with tempfile.TemporaryDirectory() as data, tempfile.TemporaryDirectory() as cwd:
            self.assertEqual(recording_directory(cwd=cwd, data_dir=data), data)

    def test_recording_directory_falls_back_when_missing_or_not_writable(self):
        with tempfile.TemporaryDirectory() as cwd:
            missing = os.path.join(cwd, "missing")
            self.assertEqual(recording_directory(cwd=cwd, data_dir=missing), cwd)
            os.makedirs(missing)
            os.chmod(missing, 0o555)
            try:
                self.assertEqual(recording_directory(cwd=cwd, data_dir=missing), cwd)
            finally:
                os.chmod(missing, 0o755)

    def test_ssd_saved_path_stays_absolute_for_the_api(self):
        with tempfile.TemporaryDirectory() as data:
            name = "recording_ac90a8_mean_1.000_range_2.000.wav"
            printed = os.path.join(data, name)
            with mock.patch("catalog.DATA_RECORDING_DIR", data):
                stored = wav_catalog_path(printed)
                fields = audio_fields_from_stdout(
                    f"Recording stopped and saved to {printed}\n",
                    "USB",
                    90,
                )
            self.assertEqual(stored, os.path.abspath(printed))
            self.assertEqual(fields["wav_path"], os.path.abspath(printed))
            self.assertTrue(os.path.isabs(fields["wav_path"]))


if __name__ == "__main__":
    unittest.main()
