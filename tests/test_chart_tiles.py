"""Offline chart tile math and the FAA prefetch. No live tile servers."""

import os
import tempfile
import unittest
import urllib.error

import chart_tiles
from chart_tiles import (
    DEFAULT_RADIUS_KM,
    box_around,
    chart_tile_root,
    download_faa,
    faa_url,
    fetch_enabled,
    iter_tiles,
    main,
    open_tile,
    osm_url,
    reset_upstream,
    tile_counts,
    tile_is_empty,
)

_JPEG = b"\xff\xd8\xff\xd9"
_PNG = b"\x89PNG\r\n\x1a\nplaceholder"


class _Response:
    def __init__(self, body, status=200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class ChartTileTests(unittest.TestCase):
    def tearDown(self):
        reset_upstream()

    def test_center_tile_is_inside_the_download_box(self):
        lat, lon = 42.52862, -71.34803
        min_lat, max_lat, min_lon, max_lon = box_around(lat, lon, DEFAULT_RADIUS_KM)
        tiles = set(iter_tiles(min_lat, max_lat, min_lon, max_lon, 12))
        x = int(chart_tiles.lon_tile(lon, 12))
        y = int(chart_tiles.lat_tile(lat, 12))
        self.assertIn((x, y), tiles)
        self.assertEqual(tile_counts(lat, lon, DEFAULT_RADIUS_KM, "VFR_Sectional"), 120)
        self.assertEqual(tile_counts(lat, lon, DEFAULT_RADIUS_KM, "IFR_AreaLow"), 121)

    def test_root_prefers_env_then_a_mounted_ssd(self):
        with tempfile.TemporaryDirectory() as folder:
            custom = os.path.join(folder, "custom")
            self.assertEqual(
                chart_tile_root(environ={"MOTORID_CHART_TILES": custom}, cwd=folder),
                custom,
            )
            absent = os.path.join(folder, "missing", "chart_tiles")
            self.assertEqual(
                chart_tile_root(environ={}, cwd=folder, ssd_dir=absent),
                os.path.join(folder, "chart_tiles"),
            )
            parent = os.path.join(folder, "ssd")
            os.makedirs(parent)
            ssd = os.path.join(parent, "chart_tiles")
            self.assertEqual(
                chart_tile_root(environ={}, cwd=folder, ssd_dir=ssd),
                ssd,
            )

    def test_fetch_flag(self):
        self.assertTrue(fetch_enabled({}))
        self.assertTrue(fetch_enabled({"MOTORID_CHART_FETCH": "  "}))
        self.assertFalse(fetch_enabled({"MOTORID_CHART_FETCH": "0"}))

    def test_download_saves_jpeg_and_marks_an_empty_level(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if len(calls) == 1:
                return _Response(_PNG)
            return _Response(_JPEG)

        with tempfile.TemporaryDirectory() as folder:
            summary = download_faa(folder, 0, 0, 1, opener=opener)
            self.assertGreater(summary["VFR_Sectional"]["saved"], 0)
            self.assertGreater(summary["VFR_Sectional"]["empty"], 0)
            again = download_faa(folder, 0, 0, 1, opener=opener)
            self.assertEqual(again["VFR_Sectional"]["saved"], 0)
            self.assertGreater(again["VFR_Sectional"]["skipped"], 0)

    def test_open_tile_serves_disk_and_caches_one_streets_tile(self):
        with tempfile.TemporaryDirectory() as folder:
            calls = []

            def opener(request, timeout):
                calls.append(request.full_url)
                return _Response(_PNG)

            opened = open_tile(
                "osm",
                "8",
                "1",
                "2",
                root=folder,
                opener=opener,
                environ={"MOTORID_CHART_FETCH": "1"},
            )
            self.assertEqual(opened[0], _PNG)
            self.assertEqual(opened[1], "image/png")
            self.assertEqual(calls, [osm_url(8, 1, 2)])
            calls.clear()
            again = open_tile(
                "osm",
                "8",
                "1",
                "2",
                root=folder,
                opener=opener,
                environ={"MOTORID_CHART_FETCH": "1"},
            )
            self.assertEqual(again[0], _PNG)
            self.assertEqual(calls, [])

    def test_placeholder_is_remembered_and_a_dead_network_is_not_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            calls = []

            def opener(request, timeout):
                calls.append(request.full_url)
                if "VFR_Sectional" in request.full_url:
                    return _Response(_PNG)
                raise urllib.error.URLError("down")

            self.assertIsNone(
                open_tile(
                    "VFR_Sectional",
                    "8",
                    "1",
                    "2",
                    root=folder,
                    opener=opener,
                    environ={"MOTORID_CHART_FETCH": "1"},
                )
            )
            self.assertTrue(tile_is_empty(folder, "VFR_Sectional", 8, 1, 2))
            self.assertIsNone(
                open_tile(
                    "VFR_Sectional",
                    "8",
                    "1",
                    "2",
                    root=folder,
                    opener=opener,
                    environ={"MOTORID_CHART_FETCH": "1"},
                )
            )
            self.assertEqual(len(calls), 1)
            self.assertIsNone(
                open_tile(
                    "osm",
                    "8",
                    "1",
                    "3",
                    root=folder,
                    opener=opener,
                    environ={"MOTORID_CHART_FETCH": "1"},
                )
            )
            before = len(calls)
            self.assertIsNone(
                open_tile(
                    "osm",
                    "8",
                    "1",
                    "4",
                    root=folder,
                    opener=opener,
                    environ={"MOTORID_CHART_FETCH": "1"},
                )
            )
            self.assertEqual(len(calls), before)

    def test_disk_only_mode_does_not_fetch(self):
        def opener(_request, _timeout):
            raise AssertionError("network")

        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(
                open_tile(
                    "VFR_Sectional",
                    "8",
                    "1",
                    "2",
                    root=folder,
                    opener=opener,
                    environ={"MOTORID_CHART_FETCH": "0"},
                )
            )
        self.assertIsNone(open_tile("nope", "1", "0", "0"))
        self.assertIn("/12/3/4", faa_url("VFR_Sectional", 12, 3, 4))

    def test_radius_limit(self):
        self.assertEqual(main(["--radius-km", "0"]), 1)
        self.assertEqual(main(["--radius-km", "81"]), 1)


if __name__ == "__main__":
    unittest.main()
