import unittest

from take_metrics import ClosestMetrics, closest_metrics, point_metrics


CENTER_LAT = 42.52862
CENTER_LON = -71.34803


class PointMetricsTests(unittest.TestCase):
    def test_rejects_missing_malformed_and_non_finite_values(self):
        invalid = (
            {},
            {"lat": "", "lon": "-71", "altitude": "1000"},
            {"lat": "bad", "lon": "-71", "altitude": "1000"},
            {"lat": "nan", "lon": "-71", "altitude": "1000"},
            {"lat": "42", "lon": "inf", "altitude": "1000"},
            {"lat": "42", "lon": "-71", "altitude": ""},
            {"lat": "42", "lon": "-71", "altitude": "inf"},
        )
        for parsed in invalid:
            with self.subTest(parsed=parsed):
                self.assertIsNone(point_metrics(parsed, CENTER_LAT, CENTER_LON))

    def test_center_point_is_zero_km_and_keeps_altitude(self):
        metrics = point_metrics(
            {
                "lat": str(CENTER_LAT),
                "lon": str(CENTER_LON),
                "altitude": "1350",
            },
            CENTER_LAT,
            CENTER_LON,
        )
        self.assertAlmostEqual(metrics.distance_km, 0.0)
        self.assertEqual(metrics.altitude_ft, 1350.0)

    def test_rejects_finite_coordinates_outside_geographic_bounds(self):
        invalid = (
            {"lat": "-90.0001", "lon": "0", "altitude": "1000"},
            {"lat": "90.0001", "lon": "0", "altitude": "1000"},
            {"lat": "0", "lon": "-180.0001", "altitude": "1000"},
            {"lat": "0", "lon": "180.0001", "altitude": "1000"},
        )
        for parsed in invalid:
            with self.subTest(parsed=parsed):
                self.assertIsNone(point_metrics(parsed, CENTER_LAT, CENTER_LON))

    def test_accepts_coordinate_boundaries(self):
        for lat in (-90, 90):
            for lon in (-180, 180):
                with self.subTest(lat=lat, lon=lon):
                    self.assertIsNotNone(
                        point_metrics(
                            {"lat": lat, "lon": lon, "altitude": "1000"},
                            CENTER_LAT,
                            CENTER_LON,
                        )
                    )

    def test_longitude_wrap_uses_short_arc(self):
        metrics = point_metrics(
            {"lat": "0", "lon": "-179.9", "altitude": "1000"},
            0,
            179.9,
        )

        self.assertGreater(metrics.distance_km, 20)
        self.assertLess(metrics.distance_km, 25)


class ClosestMetricsTests(unittest.TestCase):
    def test_closest_point_keeps_its_own_altitude_and_ties_keep_first(self):
        lines = [
            {"parsed": {"lat": "42.54", "lon": "-71.35", "altitude": "900"}},
            {
                "parsed": {
                    "lat": str(CENTER_LAT),
                    "lon": str(CENTER_LON),
                    "altitude": "1400",
                }
            },
            {
                "parsed": {
                    "lat": str(CENTER_LAT),
                    "lon": str(CENTER_LON),
                    "altitude": "800",
                }
            },
        ]
        metrics = closest_metrics(lines, CENTER_LAT, CENTER_LON)
        self.assertEqual(metrics, ClosestMetrics(0.0, 1400.0))
