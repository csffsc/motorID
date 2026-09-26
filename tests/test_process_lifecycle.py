"""Exit codes for systemd stop and SBS restart. No dump1090 and no mic."""

import os
import signal
import sqlite3
import tempfile
import unittest
from io import StringIO
from unittest.mock import patch

import geofence
import review_api
from tests.sbs_lines import msg3


class ScriptedSocket:
    def __init__(self, chunks, connect_error=None, recv_error=None):
        self._chunks = list(chunks)
        self._connect_error = connect_error
        self._recv_error = recv_error
        self.closed = False

    def connect(self, _address):
        if self._connect_error is not None:
            raise self._connect_error

    def settimeout(self, _timeout):
        return None

    def recv(self, _size):
        if self._recv_error is not None:
            raise self._recv_error
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self):
        self.closed = True


class GeofenceLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._dir.name, "motorid.sqlite")
        self.faa_path = os.path.join(self._dir.name, "faa_registry.sqlite")
        self._env = patch.dict(
            os.environ,
            {"MOTORID_DB": self.db_path, "MOTORID_FAA_DB": self.faa_path},
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._dir.cleanup()

    def _run(self, sock):
        closed = []
        original = geofence.Catalog.close

        def spy_close(catalog):
            closed.append(catalog.path)
            original(catalog)

        with patch.object(geofence.socket, "socket", return_value=sock), patch.object(
            geofence, "RECORD_AUDIO", False
        ), patch.object(geofence.Catalog, "close", spy_close), patch(
            "sys.stdout", StringIO()
        ):
            code = geofence.monitor_network()
        self.assertEqual(closed, [self.db_path])
        return code

    def _take_count(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM takes").fetchone()[0]
        finally:
            conn.close()

    def test_dropped_sbs_connection_exits_nonzero_after_catalog_close(self):
        sock = ScriptedSocket([f"{msg3()}\n".encode(), b""])
        code = self._run(sock)
        self.assertEqual(code, 1)
        self.assertTrue(sock.closed)
        self.assertEqual(self._take_count(), 1)

    def test_connect_error_exits_nonzero_after_catalog_close(self):
        sock = ScriptedSocket([], connect_error=ConnectionRefusedError("refused"))
        code = self._run(sock)
        self.assertEqual(code, 1)
        self.assertTrue(sock.closed)
        self.assertEqual(self._take_count(), 0)

    def test_keyboard_interrupt_exits_zero_after_catalog_close(self):
        sock = ScriptedSocket([], recv_error=KeyboardInterrupt())
        code = self._run(sock)
        self.assertEqual(code, 0)
        self.assertTrue(sock.closed)
        self.assertEqual(self._take_count(), 0)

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


class ReviewApiLifecycleTests(unittest.TestCase):
    def test_sigterm_is_a_clean_catalog_close(self):
        handlers = {}
        folder = tempfile.TemporaryDirectory()
        db_path = os.path.join(folder.name, "motorid.sqlite")

        def fake_signal(signum, handler):
            handlers[signum] = handler

        closed = []
        original = review_api.Catalog.close

        def spy_close(catalog):
            closed.append(catalog.path)
            original(catalog)

        def stopped(_self):
            raise KeyboardInterrupt

        try:
            with patch.dict(os.environ, {"MOTORID_DB": db_path}), patch.object(
                review_api.signal, "signal", fake_signal
            ), patch.object(
                review_api.ThreadingHTTPServer, "serve_forever", stopped
            ), patch.object(
                review_api.Catalog, "close", spy_close
            ), patch(
                "sys.stdout", StringIO()
            ):
                code = review_api.main(["--port", "0"])
        finally:
            folder.cleanup()

        self.assertEqual(closed, [db_path])

        self.assertEqual(code, 0)
        self.assertIs(handlers[signal.SIGTERM], review_api._sigterm_as_interrupt)
        with self.assertRaises(KeyboardInterrupt):
            review_api._sigterm_as_interrupt(signal.SIGTERM, None)
