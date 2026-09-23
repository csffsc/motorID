"""Durable adsbdb queue, cache primitives, and asynchronous worker."""

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from adsbdb_enrichment import AdsbdbEnricher, retry_delay, utc_now
from catalog import Catalog


NOW = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)
HIT = {
    "hit": True,
    "aircraft": {"registration": "N323EZ", "type": "A321 211SL"},
}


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


class AdsbdbEnricherTests(unittest.TestCase):
    def setUp(self):
        self._old_adsbdb = os.environ.get("MOTORID_ADSBDB")
        os.environ["MOTORID_ADSBDB"] = "1"
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "motorid.sqlite")
        self.catalog = Catalog(self.path)
        self.workers = []

    def tearDown(self):
        for worker in self.workers:
            worker.stop(join_timeout=1.0)
            worker._catalog.close()
        self.catalog.close()
        self._dir.cleanup()
        if self._old_adsbdb is None:
            os.environ.pop("MOTORID_ADSBDB", None)
        else:
            os.environ["MOTORID_ADSBDB"] = self._old_adsbdb

    def _take(self, hex_code="deadbe"):
        take_id = self.catalog.open_take(hex_code, "t", 4.0, 10000)
        self.catalog.upsert_derived(take_id, {"addr_non_icao": 0})
        self.catalog.enqueue_adsbdb_for_take(take_id, NOW.isoformat())
        return take_id

    def _worker(self, fetch, clock=lambda: NOW):
        worker = AdsbdbEnricher(
            self.path,
            faa_db_path=None,
            type_table={},
            fetch=fetch,
            clock=clock,
        )
        self.workers.append(worker)
        return worker

    def test_retry_delay_caps_at_last_interval(self):
        self.assertEqual(retry_delay(1), 60)
        self.assertEqual(retry_delay(2), 300)
        self.assertEqual(retry_delay(3), 1800)
        self.assertEqual(retry_delay(20), 1800)

    def test_utc_now_is_timezone_aware_utc(self):
        now = utc_now()
        self.assertIs(now.tzinfo, timezone.utc)

    def test_hit_is_cached_recomputed_and_job_deleted_without_transaction_around_fetch(self):
        take_id = self._take()
        fetched = []
        worker = None

        def fetch(hex_code):
            fetched.append(hex_code)
            self.assertFalse(worker._catalog._conn.in_transaction)
            return HIT

        worker = self._worker(fetch)
        busy_timeout = worker._catalog._conn.execute(
            "PRAGMA busy_timeout"
        ).fetchone()[0]

        self.assertEqual(busy_timeout, 0)
        self.assertTrue(worker.run_once())
        self.assertEqual(fetched, ["deadbe"])
        self.assertEqual(self.catalog.adsbdb_cached("deadbe"), HIT)
        self.assertEqual(self.catalog.derived(take_id)["reg"], "N323EZ")
        self.assertIsNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(days=1)).isoformat())
        )

    def test_authoritative_miss_is_cached_and_job_deleted(self):
        self._take()
        miss = {"hit": False, "aircraft": None}
        worker = self._worker(lambda _hex_code: miss)

        self.assertTrue(worker.run_once())
        self.assertEqual(self.catalog.adsbdb_cached("deadbe"), miss)
        self.assertIsNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(days=1)).isoformat())
        )

    def test_transient_response_defers_with_exact_backoff(self):
        self._take()
        fetched = []
        worker = self._worker(lambda hex_code: fetched.append(hex_code))

        self.assertTrue(worker.run_once())
        self.assertEqual(fetched, ["deadbe"])
        self.assertIsNone(self.catalog.adsbdb_cached("deadbe"))
        self.assertIsNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(seconds=59)).isoformat())
        )
        job = self.catalog.next_adsbdb_job(
            (NOW + timedelta(seconds=60)).isoformat()
        )
        self.assertEqual(job["attempts"], 1)
        self.assertEqual(
            job["next_attempt_at"],
            (NOW + timedelta(seconds=60)).isoformat(),
        )

    def test_duplicate_hexes_fetch_once_and_refresh_every_real_take(self):
        first = self._take("DEADBE")
        second = self._take(" deadbe ")
        fetched = []
        worker = self._worker(
            lambda hex_code: fetched.append(hex_code) or HIT,
        )

        self.assertTrue(worker.run_once())
        self.assertEqual(fetched, ["deadbe"])
        self.assertEqual(self.catalog.derived(first)["reg"], "N323EZ")
        self.assertEqual(self.catalog.derived(second)["reg"], "N323EZ")

    def test_restart_processes_persisted_transient_job(self):
        self._take()
        first = self._worker(lambda _hex_code: None)
        self.assertTrue(first.run_once())
        first._catalog.close()
        self.workers.remove(first)

        later = NOW + timedelta(seconds=60)
        fetched = []
        restarted = self._worker(
            lambda hex_code: fetched.append(hex_code) or HIT,
            clock=lambda: later,
        )

        self.assertTrue(restarted.run_once())
        self.assertEqual(fetched, ["deadbe"])
        self.assertEqual(self.catalog.adsbdb_cached("deadbe"), HIT)
        self.assertIsNone(
            self.catalog.next_adsbdb_job((later + timedelta(days=1)).isoformat())
        )

    def test_locked_terminal_write_preserves_job_and_reuses_outcome(self):
        self._take()
        fetched = []
        worker = self._worker(
            lambda hex_code: fetched.append(hex_code) or HIT,
        )

        with patch.object(
            worker._catalog,
            "store_adsbdb_result",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertTrue(worker.run_once())

        self.assertEqual(fetched, ["deadbe"])
        self.assertIsNone(self.catalog.adsbdb_cached("deadbe"))
        self.assertIsNotNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(days=1)).isoformat())
        )

        self.assertTrue(worker.run_once())
        self.assertEqual(fetched, ["deadbe"])
        self.assertEqual(self.catalog.adsbdb_cached("deadbe"), HIT)
        self.assertIsNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(days=1)).isoformat())
        )

    def test_real_locked_defer_rolls_back_before_retry_fetch(self):
        self._take()
        fetch_transactions = []
        worker = None

        def fetch(_hex_code):
            fetch_transactions.append(worker._catalog._conn.in_transaction)
            return None

        worker = self._worker(fetch)
        locker = sqlite3.connect(self.path, timeout=0.0)
        locker.execute("BEGIN IMMEDIATE")
        try:
            self.assertTrue(worker.run_once())
            transaction_after_lock = worker._catalog._conn.in_transaction
        finally:
            locker.rollback()
            locker.close()

        self.assertTrue(worker.run_once())
        self.assertFalse(transaction_after_lock)
        self.assertEqual(fetch_transactions, [False, False])

    def test_stale_job_is_deleted_without_fetch(self):
        take_id = self._take()
        self.catalog.upsert_derived(take_id, {"addr_non_icao": 1})
        worker = self._worker(
            lambda _hex_code: self.fail("stale job performed HTTP"),
        )

        self.assertTrue(worker.run_once())
        self.assertIsNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(days=1)).isoformat())
        )

    def test_terminal_cache_is_applied_without_fetch(self):
        take_id = self._take()
        self.catalog.store_adsbdb_result("deadbe", HIT)
        self.catalog._conn.execute(
            "UPDATE adsbdb_cache SET fetched_at = 'original-fetch'"
        )
        self.catalog._conn.commit()
        worker = self._worker(
            lambda _hex_code: self.fail("cached job performed HTTP"),
        )

        self.assertTrue(worker.run_once())
        self.assertEqual(self.catalog.derived(take_id)["reg"], "N323EZ")
        fetched_at = self.catalog._conn.execute(
            "SELECT fetched_at FROM adsbdb_cache WHERE hex = 'deadbe'"
        ).fetchone()[0]
        self.assertEqual(fetched_at, "original-fetch")
        self.assertIsNone(
            self.catalog.next_adsbdb_job((NOW + timedelta(days=1)).isoformat())
        )

    def test_no_due_job_returns_false(self):
        worker = self._worker(
            lambda _hex_code: self.fail("empty queue performed HTTP"),
        )
        self.assertFalse(worker.run_once())

    def test_daemon_start_is_idempotent_and_loop_continues_after_exception(self):
        worker = self._worker(
            lambda _hex_code: self.fail("empty queue performed HTTP"),
        )
        calls = []

        def run_once():
            calls.append(None)
            if len(calls) == 1:
                raise RuntimeError("worker failure")
            worker._stop.set()
            return False

        with (
            patch.object(worker, "run_once", side_effect=run_once),
            self.assertLogs("adsbdb_enrichment", level="ERROR"),
        ):
            worker.start()
            thread = worker._thread
            worker.start()
            thread.join(timeout=1.0)

        self.assertIs(worker._thread, thread)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 2)

    def test_stop_returns_within_timeout_while_worker_is_blocked(self):
        worker = self._worker(
            lambda _hex_code: self.fail("empty queue performed HTTP"),
        )
        entered = threading.Event()
        release = threading.Event()

        def blocked_run_once():
            entered.set()
            release.wait(timeout=1.0)
            return False

        with patch.object(worker, "run_once", side_effect=blocked_run_once):
            worker.start()
            self.assertTrue(entered.wait(timeout=1.0))
            started = time.monotonic()
            worker.stop(join_timeout=0.01)
            elapsed = time.monotonic() - started

            self.assertLess(elapsed, 0.2)
            self.assertTrue(worker._thread.is_alive())
            release.set()
            worker._thread.join(timeout=1.0)

        self.assertFalse(worker._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
