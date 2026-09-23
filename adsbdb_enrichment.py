"""Asynchronous processing for durable adsbdb enrichment jobs."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from adsbdb import fetch_aircraft
from catalog import Catalog

BACKOFF_SECONDS = (60, 300, 1800)
_ACTIVE_DELAY_SECONDS = 0.01
_IDLE_DELAY_SECONDS = 0.1

LOGGER = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def retry_delay(attempts: int) -> int:
    index = max(0, min(int(attempts) - 1, len(BACKOFF_SECONDS) - 1))
    return BACKOFF_SECONDS[index]


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    error_code = getattr(exc, "sqlite_errorcode", None)
    if error_code is not None and error_code & 0xFF in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    }:
        return True
    message = str(exc).lower()
    return "locked" in message or "busy" in message


class AdsbdbEnricher:
    def __init__(
        self,
        db_path: str,
        faa_db_path: str | None,
        type_table: dict,
        fetch=fetch_aircraft,
        clock=utc_now,
    ) -> None:
        self._catalog = Catalog(
            db_path,
            faa_db_path=faa_db_path,
            sqlite_timeout=0.0,
        )
        self._type_table = type_table
        self._fetch = fetch
        self._clock = clock
        self._pending = None
        self._stop = threading.Event()
        self._thread = None

    def run_once(self) -> bool:
        try:
            return self._run_once()
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                raise
            self._catalog.rollback()
            LOGGER.debug("adsbdb database is busy; job remains queued")
            return True

    def _run_once(self) -> bool:
        if self._pending is not None:
            self._complete_pending()
            return True

        now = self._clock()
        job = self._catalog.next_adsbdb_job(now.isoformat())
        if job is None:
            return False

        hex_code = job["hex"]
        if not self._catalog.has_real_icao_take(hex_code):
            self._catalog.delete_adsbdb_job(hex_code)
            return True

        cached = self._catalog.adsbdb_cached(hex_code)
        if cached is not None:
            self._refresh_and_delete(job)
            return True

        outcome = self._fetch(hex_code)
        if outcome is None:
            attempts = int(job["attempts"]) + 1
            retry_at = now + timedelta(seconds=retry_delay(attempts))
            self._catalog.defer_adsbdb_job(
                hex_code,
                attempts=attempts,
                next_attempt_at=retry_at.isoformat(),
                error="transient response",
            )
            return True

        self._pending = (job, outcome)
        self._complete_pending()
        return True

    def _complete_pending(self) -> None:
        job, outcome = self._pending
        hex_code = job["hex"]
        self._catalog.store_adsbdb_result(hex_code, outcome)
        self._refresh_and_delete(job)
        self._pending = None

    def _refresh_and_delete(self, job: dict) -> None:
        hex_code = job["hex"]
        for take_id in self._catalog.take_ids_for_hex(hex_code):
            self._catalog.refresh_derived(take_id, self._type_table)
        self._catalog.delete_adsbdb_job(hex_code)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="adsbdb-enricher",
            daemon=True,
        )
        self._thread.start()

    def stop(self, join_timeout: float = 0.25) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=join_timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.run_once()
            except Exception:
                LOGGER.exception("adsbdb enrichment worker failed")
                delay = _IDLE_DELAY_SECONDS
            else:
                delay = (
                    _ACTIVE_DELAY_SECONDS
                    if processed
                    else _IDLE_DELAY_SECONDS
                )
            self._stop.wait(delay)
