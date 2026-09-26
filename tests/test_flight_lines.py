import math
import unittest

from console_tracks import flight_line

LAT0 = 42.53
LON0 = -71.35
METERS_PER_DEG_LAT = 110540.0
METERS_PER_DEG_LON = 111320.0


def _point(east_m, north_m, **extra):
    cos_lat = math.cos(math.radians(LAT0))
    point = {
        "lat": LAT0 + north_m / METERS_PER_DEG_LAT,
        "lon": LON0 + east_m / (cos_lat * METERS_PER_DEG_LON),
    }
    point.update(extra)
    return point


def _meters(start, end):
    cos_lat = math.cos(math.radians(start["lat"]))
    east = (end["lon"] - start["lon"]) * cos_lat * METERS_PER_DEG_LON
    north = (end["lat"] - start["lat"]) * METERS_PER_DEG_LAT
    return math.hypot(east, north)


def _perp_m(point, start, end):
    cos_lat = math.cos(math.radians(start["lat"]))

    def xy(item):
        return (
            (item["lon"] - start["lon"]) * cos_lat * METERS_PER_DEG_LON,
            (item["lat"] - start["lat"]) * METERS_PER_DEG_LAT,
        )

    px, py = xy(point)
    bx, by = xy(end)
    length = math.hypot(bx, by)
    if length == 0:
        return math.hypot(px, py)
    return abs(bx * py - by * px) / length


class FlightLineTests(unittest.TestCase):
    def test_north_south_pair_keeps_order_and_endpoints(self):
        northbound = [_point(0, 0), _point(0, 1000)]
        fitted = flight_line(northbound)
        self.assertEqual(len(fitted["lines"]), 1)
        line = fitted["lines"][0]
        self.assertEqual(len(line), 2)
        self.assertLess(_meters(line[0], northbound[0]), 30)
        self.assertLess(_meters(line[1], northbound[1]), 30)
        self.assertEqual(fitted["heading_deg"], 0)

        southbound = [_point(0, 1000), _point(0, 0)]
        fitted = flight_line(southbound)
        self.assertEqual(fitted["heading_deg"], 180)
        line = fitted["lines"][0]
        self.assertLess(_meters(line[0], southbound[0]), 30)
        self.assertLess(_meters(line[1], southbound[1]), 30)

    def test_collinear_fixes_stay_one_straight_segment(self):
        points = [_point(index * 200, index * 120) for index in range(5)]
        fitted = flight_line(points)
        self.assertEqual(len(fitted["lines"]), 1)
        line = fitted["lines"][0]
        self.assertEqual(len(line), 2)
        worst = max(_perp_m(point, line[0], line[1]) for point in points)
        self.assertLess(worst, 1)

    def test_corner_run_joins_two_straights_with_a_fillet(self):
        points = [
            _point(0, 0),
            _point(700, 0),
            _point(1400, 0),
            _point(2000, 0),
            _point(2000, 1000),
            _point(2000, 2000),
        ]
        corner = points[3]
        fitted = flight_line(points)
        self.assertEqual(len(fitted["lines"]), 1)
        line = fitted["lines"][0]
        self.assertEqual(len(line), 9)
        middle = line[4]
        corner_distance = _meters(middle, corner)
        self.assertGreater(corner_distance, 0)
        self.assertLess(corner_distance, _meters(line[0], corner))
        self.assertLess(corner_distance, _meters(line[-1], corner))

    def test_ninety_second_gap_returns_two_lines(self):
        points = [
            _point(0, 0, recv_at="2026-09-22T04:00:00+00:00"),
            _point(0, 1000, recv_at="2026-09-22T04:00:10+00:00"),
            _point(0, 1000, recv_at="2026-09-22T04:01:40+00:00"),
            _point(1000, 1000, recv_at="2026-09-22T04:01:50+00:00"),
        ]
        fitted = flight_line(points)
        self.assertEqual(len(fitted["lines"]), 2)
        self.assertEqual(len(fitted["lines"][0]), 2)
        self.assertEqual(len(fitted["lines"][1]), 2)

    def test_short_runs_draw_nothing_but_keep_summaries(self):
        one = [_point(0, 0, gs_kt=90, alt_ft="1200")]
        fitted = flight_line(one)
        self.assertEqual(fitted["lines"], [])
        self.assertEqual(fitted["ground_speed_kt"], 90)
        self.assertEqual(fitted["altitude_ft"], 1200)

        pair = [
            _point(0, 0, gs_kt=80, alt_ft=500),
            _point(10, 0, gs_kt=100, alt_ft=700),
        ]
        fitted = flight_line(pair)
        self.assertEqual(fitted["lines"], [])
        self.assertEqual(fitted["ground_speed_kt"], 90)
        self.assertEqual(fitted["altitude_ft"], 600)

    def test_medians_round_speed_and_parsed_altitude(self):
        points = [
            _point(0, 0, alt_ft="1200", gs_kt=90),
            _point(0, 400, alt_ft="1200", gs_kt=110),
            _point(0, 800, alt_ft="1200", gs_kt=100),
        ]
        fitted = flight_line(points)
        self.assertEqual(fitted["ground_speed_kt"], 100)
        self.assertEqual(fitted["altitude_ft"], 1200)

    def test_non_numeric_altitude_is_left_out_of_the_median(self):
        points = [
            _point(0, 0, alt_ft="1000", gs_kt=90),
            _point(0, 400, alt_ft="not-a-number", gs_kt=110),
            _point(0, 800, alt_ft="3000", gs_kt=100),
        ]
        fitted = flight_line(points)
        self.assertEqual(fitted["altitude_ft"], 2000)
        self.assertEqual(fitted["ground_speed_kt"], 100)


if __name__ == "__main__":
    unittest.main()
