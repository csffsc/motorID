"""Durable adsbdb queue, cache primitives, and asynchronous worker."""

import os
import signal
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import patch

import geofence
from adsbdb_enrichment import AdsbdbEnricher, retry_delay, utc_now
from catalog import Catalog
from tests.sbs_lines import msg3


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
            if worker._catalog is not None:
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

        self.assertTrue(worker.run_once())
        busy_timeout = worker._catalog._conn.execute(
            "PRAGMA busy_timeout"
        ).fetchone()[0]
        self.assertEqual(busy_timeout, 0)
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
        fetched = []
        worker = self._worker(
            lambda hex_code: fetched.append(hex_code) or HIT,
        )
        self.assertFalse(worker.run_once())
        self._take()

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
        fetch_transactions = []
        worker = None

        def fetch(_hex_code):
            fetch_transactions.append(worker._catalog._conn.in_transaction)
            return None

        worker = self._worker(fetch)
        self.assertFalse(worker.run_once())
        self._take()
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

    def test_closed_take_notification_is_persisted_and_processed_by_worker(self):
        worker = self._worker(
            lambda hex_code: HIT if hex_code == "deadbe" else None,
        )
        self.assertFalse(worker.run_once())
        take_id = self.catalog.open_take("deadbe", "t", 4.0, 10000)
        self.catalog.upsert_derived(take_id, {"addr_non_icao": 0})

        worker.notify_take_closed(take_id)

        self.assertTrue(worker.run_once())
        self.assertEqual(self.catalog.adsbdb_cached("deadbe"), HIT)

    def test_catalog_initialization_failure_is_lazy_and_retried_by_worker(self):
        attempts = []
        opened = threading.Event()
        real_catalog = Catalog

        def flaky_catalog(*args, **kwargs):
            attempts.append(None)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            catalog = real_catalog(*args, **kwargs)
            opened.set()
            return catalog

        with patch("adsbdb_enrichment.Catalog", side_effect=flaky_catalog):
            worker = AdsbdbEnricher(
                self.path,
                faa_db_path=None,
                type_table={},
                fetch=lambda _hex_code: None,
            )
            self.workers.append(worker)
            worker.start()
            self.assertTrue(opened.wait(timeout=1.0))

        self.assertGreaterEqual(len(attempts), 2)

    def test_startup_recovery_failure_is_retried_by_worker(self):
        worker_catalog = Catalog(self.path, sqlite_timeout=0.0)
        recovered = threading.Event()
        recovery_calls = []
        real_recovery = worker_catalog.enqueue_missing_adsbdb

        def flaky_recovery():
            recovery_calls.append(None)
            if len(recovery_calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            result = real_recovery()
            recovered.set()
            return result

        worker_catalog.enqueue_missing_adsbdb = flaky_recovery
        with patch("adsbdb_enrichment.Catalog", return_value=worker_catalog):
            worker = AdsbdbEnricher(
                self.path,
                faa_db_path=None,
                type_table={},
                fetch=lambda _hex_code: None,
            )
            self.workers.append(worker)
            worker.start()
            self.assertTrue(recovered.wait(timeout=1.0))

        self.assertEqual(len(recovery_calls), 2)

    def test_busy_enrichment_persistence_does_not_delay_capture_or_audio(self):
        worker = self._worker(lambda _hex_code: HIT)
        self.assertFalse(worker.run_once())
        recorder_starts = []
        session = geofence.CaptureSession(
            self.catalog,
            type_table={},
            record_audio=True,
            on_take_closed=worker.notify_take_closed,
        )
        with patch.object(
            geofence,
            "trigger_action",
            side_effect=lambda *args, **kwargs: recorder_starts.append(args[0]),
        ), patch("sys.stdout", StringIO()):
            first = session.ingest(msg3())
            session.close_take("ac90a8", first)
            recorder_starts.clear()

            persistence_entered = threading.Event()
            release_persistence = threading.Event()

            def locked_enqueue(_take_id, _requested_at):
                persistence_entered.set()
                release_persistence.wait(timeout=1.0)
                raise sqlite3.OperationalError("database is locked")

            with patch.object(
                worker._catalog,
                "enqueue_adsbdb_for_take",
                side_effect=locked_enqueue,
            ):
                persistence = threading.Thread(target=worker.run_once)
                persistence.start()
                self.assertTrue(persistence_entered.wait(timeout=1.0))
                second = session.ingest(
                    msg3(
                        icao="A12F75",
                        alt=5000,
                        lat=geofence.FENCE_CENTER_LAT,
                        lon=geofence.FENCE_CENTER_LON,
                    )
                )
                self.assertIsNotNone(second)
                self.assertEqual(recorder_starts, ["a12f75"])
                self.assertEqual(self.catalog.take_count(), 2)
                self.assertFalse(release_persistence.is_set())
                release_persistence.set()
                persistence.join(timeout=1.0)
                self.assertFalse(persistence.is_alive())

        self.assertTrue(worker.run_once())
        self.assertEqual(self.catalog.adsbdb_cached("ac90a8"), HIT)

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


class MonitorLifecycleTests(unittest.TestCase):
    def _run_monitor(self, adsbdb_is_enabled, worker_start_error=None, recv_error=None):
        events = []
        captured = {}

        class FakeCatalog:
            path = "catalog.sqlite"

            def non_icao_take_ids(self):
                events.append("non-icao-ids")
                return [17]

            def refresh_derived(self, take_id, type_table):
                events.append(("refresh", take_id, type_table))

            def enqueue_missing_adsbdb(self):
                events.append("enqueue-missing")

            def enqueue_adsbdb_for_take(self, take_id):
                events.append(("enqueue-take", take_id))

            def close(self):
                events.append("catalog-close")

        class FakeEnricher:
            def __init__(self, path, faa_db_path, type_table):
                events.append(("worker-init", path, faa_db_path, type_table))

            def start(self):
                events.append("worker-start")
                if worker_start_error is not None:
                    raise worker_start_error

            def stop(self):
                events.append("worker-stop")

            def notify_take_closed(self, take_id):
                events.append(("worker-notify", take_id))

        class FakeSession:
            def __init__(self, catalog, **kwargs):
                captured["on_take_closed"] = kwargs.get("on_take_closed")
                events.append("session-init")

            def ingest(self, line):
                events.append(("ingest", line))
                callback = captured["on_take_closed"]
                if callback is not None:
                    callback(42)

        class FakeSocket:
            def __init__(self):
                self._chunks = [b"line\n", b""]

            def connect(self, address):
                events.append(("connect", address))

            def recv(self, _size):
                if recv_error is not None:
                    raise recv_error
                return self._chunks.pop(0)

            def close(self):
                events.append("socket-close")

        catalog = FakeCatalog()
        with patch.object(geofence, "Catalog", return_value=catalog), patch.object(
            geofence, "AdsbdbEnricher", FakeEnricher, create=True
        ), patch.object(
            geofence,
            "adsbdb_enabled",
            return_value=adsbdb_is_enabled,
            create=True,
        ), patch.object(
            geofence, "CaptureSession", FakeSession
        ), patch.object(
            geofence.socket, "socket", return_value=FakeSocket()
        ), patch.object(
            geofence, "resolve_faa_db_path", return_value="faa.sqlite"
        ), patch.object(
            geofence, "resolve_db_path", return_value="catalog.sqlite"
        ), patch.object(
            geofence, "aircraft_json_path", return_value=None
        ), patch.object(
            geofence, "load_type_table", return_value={"B738": {}}
        ), patch(
            "sys.stdout", StringIO()
        ):
            captured["exit_code"] = geofence.monitor_network()
        return events, captured

    def test_disabled_repairs_non_icao_rows_without_recovery_or_worker(self):
        events, captured = self._run_monitor(False)

        self.assertEqual(events[:2], [
            "non-icao-ids",
            ("refresh", 17, {"B738": {}}),
        ])
        self.assertIsNone(captured["on_take_closed"])
        self.assertNotIn("enqueue-missing", events)
        self.assertNotIn(
            ("worker-init", "catalog.sqlite", "faa.sqlite", {"B738": {}}),
            events,
        )
        self.assertNotIn("worker-start", events)
        self.assertNotIn("worker-stop", events)
        self.assertLess(events.index(("refresh", 17, {"B738": {}})), events.index("session-init"))

    def test_enabled_starts_notifies_closed_takes_and_stops(self):
        events, captured = self._run_monitor(True)

        self.assertIsNotNone(captured["on_take_closed"])
        self.assertNotIn("enqueue-missing", events)
        self.assertEqual(events.count("worker-start"), 1)
        self.assertEqual(events.count(("worker-notify", 42)), 1)
        self.assertNotIn(("enqueue-take", 42), events)
        self.assertEqual(events.count("worker-stop"), 1)
        self.assertLess(events.index(("refresh", 17, {"B738": {}})), events.index("worker-start"))
        self.assertLess(events.index("worker-stop"), events.index("catalog-close"))

    def test_worker_start_failure_does_not_stop_socket_capture(self):
        events, captured = self._run_monitor(
            True,
            worker_start_error=RuntimeError("thread unavailable"),
        )

        self.assertIn("worker-start", events)
        self.assertIn(("connect", (geofence.DUMP1090_HOST, geofence.DUMP1090_PORT)), events)
        self.assertIn(("ingest", "line"), events)
        self.assertIsNone(captured.get("on_take_closed"))

    def test_closed_stream_returns_failure_so_systemd_restarts(self):
        _events, captured = self._run_monitor(False)
        self.assertEqual(captured["exit_code"], 1)

    def test_keyboard_interrupt_returns_success(self):
        _events, captured = self._run_monitor(False, recv_error=KeyboardInterrupt)
        self.assertEqual(captured["exit_code"], 0)

    def test_main_maps_sigterm_to_a_clean_stop(self):
        handlers = {}

        def fake_signal(signum, handler):
            handlers[signum] = handler

        with patch.object(geofence.signal, "signal", fake_signal), patch.object(
            geofence, "monitor_network", return_value=0
        ):
            self.assertEqual(geofence.main(), 0)
        self.assertIs(handlers[signal.SIGTERM], geofence._sigterm_as_interrupt)
        with self.assertRaises(KeyboardInterrupt):
            geofence._sigterm_as_interrupt(signal.SIGTERM, None)

    def test_blocking_worker_fetch_does_not_delay_ingest_or_recorder_start(self):
        folder = tempfile.TemporaryDirectory()
        db_path = os.path.join(folder.name, "motorid.sqlite")
        seed = Catalog(db_path)
        old_take = seed.open_take("A46310", "t", 4.0, 10000)
        seed.upsert_derived(old_take, {"addr_non_icao": 0})
        seed.close()

        fetch_entered = threading.Event()
        release_fetch = threading.Event()
        ingest_started = threading.Event()
        recorder_started = threading.Event()
        workers = []

        def blocking_fetch(_hex_code):
            fetch_entered.set()
            release_fetch.wait(timeout=2.0)
            return None

        def worker_factory(path, faa_db_path, type_table):
            worker = AdsbdbEnricher(
                path,
                faa_db_path=faa_db_path,
                type_table=type_table,
                fetch=blocking_fetch,
            )
            workers.append(worker)
            return worker

        class ObservedCaptureSession(geofence.CaptureSession):
            def ingest(self, raw, recv_at=None):
                ingest_started.set()
                return super().ingest(raw, recv_at)

        class FakeSocket:
            def __init__(self):
                self._chunks = [f"{msg3()}\n".encode(), b""]

            def connect(self, _address):
                pass

            def recv(self, _size):
                if self._chunks:
                    if len(self._chunks) == 2:
                        fetch_entered.wait(timeout=1.0)
                    return self._chunks.pop(0)
                return b""

            def close(self):
                pass

        def fake_trigger_action(*_args, **_kwargs):
            recorder_started.set()
            return None

        monitor_thread = threading.Thread(target=geofence.monitor_network)
        try:
            with patch.object(
                geofence, "AdsbdbEnricher", side_effect=worker_factory, create=True
            ), patch.object(
                geofence, "adsbdb_enabled", return_value=True, create=True
            ), patch.object(
                geofence, "CaptureSession", ObservedCaptureSession
            ), patch.object(
                geofence.socket, "socket", return_value=FakeSocket()
            ), patch.object(
                geofence,
                "resolve_faa_db_path",
                return_value=os.path.join(folder.name, "faa.sqlite"),
            ), patch.object(
                geofence, "resolve_db_path", return_value=db_path
            ), patch.object(
                geofence, "aircraft_json_path", return_value=None
            ), patch.object(
                geofence, "load_type_table", return_value={}
            ), patch.object(
                geofence, "trigger_action", side_effect=fake_trigger_action
            ), patch.object(
                geofence, "RECORD_AUDIO", True
            ), patch(
                "sys.stdout", StringIO()
            ):
                monitor_thread.start()
                self.assertTrue(fetch_entered.wait(timeout=1.0))
                self.assertTrue(ingest_started.wait(timeout=1.0))
                self.assertTrue(recorder_started.wait(timeout=1.0))
                self.assertFalse(release_fetch.is_set())
                release_fetch.set()
                monitor_thread.join(timeout=2.0)
                self.assertFalse(monitor_thread.is_alive())
        finally:
            release_fetch.set()
            monitor_thread.join(timeout=2.0)
            for worker in workers:
                if worker._thread is not None:
                    worker._thread.join(timeout=1.0)
                if worker._catalog is not None:
                    worker._catalog.close()
            folder.cleanup()


if __name__ == "__main__":
    unittest.main()
