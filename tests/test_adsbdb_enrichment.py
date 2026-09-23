"""Durable adsbdb queue and cache-only catalog primitives."""

import os
import tempfile
import unittest

from catalog import Catalog


class AdsbdbCatalogTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "motorid.sqlite")
        self.catalog = Catalog(self.path)

    def tearDown(self):
        if self.catalog is not None:
            self.catalog.close()
        self._dir.cleanup()

    def _take(self, icao24, addr_non_icao=0):
        take_id = self.catalog.open_take(icao24, "t", 4.0, 10000)
        self.catalog.upsert_derived(
            take_id,
            {"addr_non_icao": addr_non_icao},
        )
        return take_id

    def test_schema_and_job_survive_reopen(self):
        take_id = self._take("A46310")
        self.assertIn("adsbdb_jobs", self.catalog.table_names())
        self.assertTrue(
            self.catalog.enqueue_adsbdb_for_take(
                take_id,
                "2026-09-23T00:00:00+00:00",
            )
        )
        self.catalog.close()
        self.catalog = None

        reopened = Catalog(self.path)
        try:
            self.assertEqual(
                reopened.next_adsbdb_job("2026-09-23T00:00:01+00:00")["hex"],
                "a46310",
            )
        finally:
            reopened.close()

    def test_enqueue_for_take_is_idempotent_and_skips_ineligible_rows(self):
        take_id = self._take(" A46310 ")
        requested_at = "2026-09-23T00:00:00+00:00"
        self.assertTrue(self.catalog.enqueue_adsbdb_for_take(take_id, requested_at))
        self.catalog.defer_adsbdb_job(
            "a46310",
            attempts=3,
            next_attempt_at="2026-09-23T00:10:00+00:00",
            error="retry",
        )
        self.assertFalse(self.catalog.enqueue_adsbdb_for_take(take_id, requested_at))
        unchanged = self.catalog.next_adsbdb_job(
            "2026-09-23T00:10:00+00:00"
        )
        self.assertEqual(unchanged["attempts"], 3)
        self.assertEqual(unchanged["last_error"], "retry")
        self.assertEqual(unchanged["requested_at"], requested_at)

        cached_take = self._take("DEADBE")
        self.catalog.store_adsbdb_result(
            "deadbe",
            {"hit": False, "aircraft": None},
        )
        self.assertFalse(
            self.catalog.enqueue_adsbdb_for_take(cached_take, requested_at)
        )

        non_icao_take = self._take("ABC123", addr_non_icao=1)
        self.assertFalse(
            self.catalog.enqueue_adsbdb_for_take(non_icao_take, requested_at)
        )

        missing_derived = self.catalog.open_take("AC90A8", "t", 4.0, 10000)
        self.assertFalse(
            self.catalog.enqueue_adsbdb_for_take(missing_derived, requested_at)
        )

    def test_enqueue_missing_uses_one_job_per_uncached_real_address(self):
        self._take("A46310")
        self._take(" a46310 ")
        self._take("A46310", addr_non_icao=1)
        self._take("ABC123")
        self._take("DEADBE")
        self.catalog.store_adsbdb_result(
            "deadbe",
            {"hit": True, "aircraft": {"registration": "N1"}},
        )
        requested_at = "2026-09-23T00:00:00+00:00"

        self.assertEqual(self.catalog.enqueue_missing_adsbdb(requested_at), 2)
        self.assertEqual(self.catalog.enqueue_missing_adsbdb(requested_at), 0)
        self.assertEqual(
            self.catalog.next_adsbdb_job(requested_at)["hex"],
            "a46310",
        )

    def test_due_jobs_defer_in_order_and_delete_by_normalized_hex(self):
        first = self._take("ABC123")
        second = self._take("DEADBE")
        self.catalog.enqueue_adsbdb_for_take(
            second,
            "2026-09-23T00:00:01+00:00",
        )
        self.catalog.enqueue_adsbdb_for_take(
            first,
            "2026-09-23T00:00:00+00:00",
        )
        now = "2026-09-23T00:00:02+00:00"

        job = self.catalog.next_adsbdb_job(now)
        self.assertEqual(job["hex"], "abc123")
        self.assertEqual(job["attempts"], 0)
        self.assertIsNone(job["last_error"])

        self.catalog.defer_adsbdb_job(
            " ABC123 ",
            attempts=2,
            next_attempt_at="2026-09-23T00:05:00+00:00",
            error="timeout",
        )
        self.assertEqual(self.catalog.next_adsbdb_job(now)["hex"], "deadbe")
        deferred = self.catalog.next_adsbdb_job("2026-09-23T00:05:00+00:00")
        self.assertEqual(deferred["hex"], "deadbe")

        self.catalog.delete_adsbdb_job(" DEADBE ")
        deferred = self.catalog.next_adsbdb_job("2026-09-23T00:05:00+00:00")
        self.assertEqual(deferred["hex"], "abc123")
        self.assertEqual(deferred["attempts"], 2)
        self.assertEqual(deferred["last_error"], "timeout")
        self.catalog.delete_adsbdb_job("ABC123")
        self.assertIsNone(
            self.catalog.next_adsbdb_job("2026-09-23T00:05:00+00:00")
        )

    def test_cache_methods_normalize_keys_and_overwrite_terminal_results(self):
        outcome = {
            "hit": True,
            "aircraft": {"registration": "N323EZ", "type": "A321 211SL"},
        }
        self.catalog.store_adsbdb_result(" A46310 ", outcome)
        self.assertEqual(self.catalog.adsbdb_cached("a46310"), outcome)

        miss = {"hit": False, "aircraft": None}
        self.catalog.store_adsbdb_result("A46310", miss)
        self.assertEqual(self.catalog.adsbdb_cached(" a46310 "), miss)

    def test_real_icao_queries_exclude_non_icao_rows_with_same_hex(self):
        non_icao_first = self._take("A46310", addr_non_icao=1)
        real_first = self._take("a46310")
        non_icao_second = self._take(" a46310 ", addr_non_icao=1)
        real_second = self._take(" A46310 ")
        only_non_icao = self._take("DEADBE", addr_non_icao=1)

        self.assertEqual(
            self.catalog.take_ids_for_hex(" A46310 "),
            [real_first, real_second],
        )
        self.assertTrue(self.catalog.has_real_icao_take("A46310"))
        self.assertFalse(self.catalog.has_real_icao_take("deadbe"))
        self.assertEqual(
            self.catalog.non_icao_take_ids(),
            [non_icao_first, non_icao_second, only_non_icao],
        )


if __name__ == "__main__":
    unittest.main()
