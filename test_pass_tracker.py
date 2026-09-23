import math
import unittest

from pass_tracker import (
    ARM_LEAD_S,
    FENCE_CENTER_LAT,
    FENCE_CENTER_LON,
    LOITER_RELEASE_KM,
    TAKE_SECONDS,
    TRACK_RADIUS_KM,
    ActionKind,
    Fix,
    PassTracker,
)

KNOT_MPS = 0.514444
METERS_PER_DEG_LAT = 111_320.0


def meters_to_latlon(east_m: float, north_m: float) -> tuple[float, float]:
    lat = FENCE_CENTER_LAT + north_m / METERS_PER_DEG_LAT
    lon = FENCE_CENTER_LON + east_m / (
        METERS_PER_DEG_LAT * math.cos(math.radians(FENCE_CENTER_LAT))
    )
    return lat, lon


def make_fix(
    icao: str,
    t: float,
    east_m: float,
    north_m: float,
    alt_ft: float = 2000,
) -> Fix:
    lat, lon = meters_to_latlon(east_m, north_m)
    return Fix(icao=icao, t=t, lat=lat, lon=lon, alt_ft=alt_ft)


def starts(actions: list) -> list:
    return [action for action in actions if action.kind is ActionKind.START]


def play(tracker: PassTracker, fix: Fix) -> list:
    actions = tracker.update(fix)
    for action in actions:
        if action.kind is ActionKind.STOP:
            tracker.note_recording_ended(action.icao)
    return actions


class PassTrackerTests(unittest.TestCase):
    def test_fast_overhead_arms_about_45s_out_not_at_the_fence(self) -> None:
        tracker = PassTracker()
        speed = 250 * KNOT_MPS
        north = 12_000.0
        t = 0.0
        armed: list[float] = []
        while t < 220:
            actions = play(tracker, make_fix("FAST01", t, 0.0, north, alt_ft=3000))
            for action in starts(actions):
                armed.append(abs(north) / 1000.0)
                self.assertEqual(action.reason, "cpa")
            if armed and t > 160:
                break
            north -= speed
            t += 1.0

        self.assertEqual(len(armed), 1)
        range_km = armed[0]
        self.assertGreater(range_km, 5.0)
        self.assertLess(range_km, 6.5)
        self.assertLess(range_km, TRACK_RADIUS_KM)
        expected = speed * ARM_LEAD_S / 1000.0
        self.assertAlmostEqual(range_km, expected, delta=0.4)

    def test_slow_overhead_does_not_arm_at_entry(self) -> None:
        tracker = PassTracker()
        speed = 90 * KNOT_MPS
        north = 9_000.0
        t = 0.0
        armed_range: list[float] = []
        while north > -1_000 and t < 400:
            actions = tracker.update(make_fix("SLOW01", t, 0.0, north, alt_ft=1500))
            for action in starts(actions):
                armed_range.append(north / 1000.0)
                self.assertEqual(action.reason, "cpa")
            if armed_range:
                break
            north -= speed
            t += 1.0

        self.assertEqual(len(armed_range), 1)
        self.assertGreater(armed_range[0], 1.6)
        self.assertLess(armed_range[0], 2.6)

    def test_cpa_waits_for_three_fixes_spanning_two_seconds(self) -> None:
        tracker = PassTracker()
        speed = 250 * KNOT_MPS
        north0 = 45 * speed
        early: list = []
        for i in range(2):
            early.extend(
                tracker.update(
                    make_fix("WAIT01", float(i), 0.0, north0 - speed * i, alt_ft=3000)
                )
            )
        self.assertEqual(starts(early), [])
        armed = tracker.update(
            make_fix("WAIT01", 2.0, 0.0, north0 - speed * 2, alt_ft=3000)
        )
        self.assertEqual(len(starts(armed)), 1)
        self.assertEqual(starts(armed)[0].reason, "cpa")

    def test_pattern_arms_once_per_leg_and_ignores_jitter(self) -> None:
        tracker = PassTracker()
        speed = 90 * KNOT_MPS
        east = 8_000.0
        north = 1_500.0
        t = 0.0
        start_count = 0
        armed_t: float | None = None
        while t < 400:
            actions = play(tracker, make_fix("PAT01", t, east, north, alt_ft=1200))
            if starts(actions):
                start_count += 1
                armed_t = t
                break
            east -= speed
            t += 1.0
        self.assertEqual(start_count, 1)
        assert armed_t is not None

        stopped = False
        jitter = (-200.0, 200.0, -100.0, 100.0, 0.0)
        step = 0
        while t < armed_t + TAKE_SECONDS + 15:
            t += 1.0
            step += 1
            actions = play(
                tracker, make_fix("PAT01", t, jitter[step % len(jitter)], 1_500.0, alt_ft=1200)
            )
            start_count += len(starts(actions))
            if any(action.kind is ActionKind.STOP for action in actions):
                stopped = True
        self.assertTrue(stopped)
        self.assertEqual(start_count, 1)

        for _ in range(10):
            t += 1.0
            actions = play(tracker, make_fix("PAT01", t, 200.0, 1_500.0, alt_ft=1200))
            self.assertEqual(starts(actions), [])

        while north < 5_000:
            t += 1.0
            north += speed
            actions = play(tracker, make_fix("PAT01", t, 0.0, north, alt_ft=1200))
            self.assertEqual(starts(actions), [])

        while north > 0:
            t += 1.0
            north -= speed
            actions = play(tracker, make_fix("PAT01", t, 0.0, north, alt_ft=1200))
            if starts(actions):
                start_count += 1
                break
        self.assertEqual(start_count, 2)

    def test_hover_records_once_until_it_leaves_past_4_6km(self) -> None:
        tracker = PassTracker()
        start_times: list[float] = []
        stop_reasons: list[str] = []
        for i in range(130):
            actions = play(tracker, make_fix("HVR01", float(i), 0.0, 2_000.0, alt_ft=500))
            for action in actions:
                if action.kind is ActionKind.START:
                    start_times.append(float(i))
                    self.assertEqual(action.reason, "loiter")
                if action.kind is ActionKind.STOP:
                    stop_reasons.append(action.reason)

        self.assertEqual(len(start_times), 1)
        self.assertGreaterEqual(start_times[0], 2.0)
        self.assertEqual(stop_reasons, ["cap"])

        for i in range(130, 150):
            actions = play(tracker, make_fix("HVR01", float(i), 0.0, 2_000.0, alt_ft=500))
            self.assertEqual(starts(actions), [])

        still_inside = play(
            tracker,
            make_fix("HVR01", 151, 0.0, (LOITER_RELEASE_KM - 0.1) * 1000, alt_ft=500),
        )
        self.assertEqual(starts(still_inside), [])
        released = play(
            tracker,
            make_fix("HVR01", 152, 0.0, (LOITER_RELEASE_KM + 0.1) * 1000, alt_ft=500),
        )
        self.assertEqual(starts(released), [])

        second = 0
        for i in range(153, 180):
            actions = play(tracker, make_fix("HVR01", float(i), 0.0, 2_000.0, alt_ft=500))
            second += len(starts(actions))
        self.assertEqual(second, 1)

    def test_wide_miss_never_arms(self) -> None:
        tracker = PassTracker()
        speed = 250 * KNOT_MPS
        east = 10_000.0
        t = 0.0
        found = 0
        while east > -10_000:
            actions = tracker.update(make_fix("WIDE01", t, east, 6_000.0, alt_ft=4000))
            found += len(starts(actions))
            east -= speed
            t += 1.0
        self.assertEqual(found, 0)

    def test_climb_through_gate_stops_the_take(self) -> None:
        tracker = PassTracker()
        started = tracker.update(make_fix("CLB01", 0.0, 0.0, 500.0, alt_ft=2000))
        self.assertEqual(starts(started)[0].reason, "overhead")
        holding = tracker.update(make_fix("CLB01", 5.0, 0.0, 500.0, alt_ft=7500))
        self.assertEqual(holding, [])
        stopped = tracker.update(make_fix("CLB01", 6.0, 0.0, 500.0, alt_ft=7501))
        self.assertEqual(len(stopped), 1)
        self.assertIs(stopped[0].kind, ActionKind.STOP)
        self.assertEqual(stopped[0].reason, "climb")

    def test_leaving_track_fence_stops_the_take(self) -> None:
        tracker = PassTracker()
        tracker.update(make_fix("OUT01", 0.0, 0.0, 500.0))
        stopped = tracker.update(make_fix("OUT01", 5.0, 0.0, 9_000.0))
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0].reason, "left-fence")

    def test_second_aircraft_is_skipped_not_deferred(self) -> None:
        tracker = PassTracker()
        first = tracker.update(make_fix("AAA01", 0.0, 0.0, 500.0, alt_ft=1000))
        self.assertEqual(len(starts(first)), 1)

        speed = 250 * KNOT_MPS
        north0 = 5_700.0
        b_starts = 0
        for i in range(70):
            north = north0 - speed * i
            actions = tracker.update(make_fix("BBB01", float(i), 0.0, north, alt_ft=3000))
            b_starts += len(starts(actions))
        self.assertEqual(b_starts, 0)

        stopped = tracker.update(make_fix("AAA01", 10.0, 0.0, 500.0, alt_ft=9000))
        self.assertEqual(stopped[0].reason, "climb")
        tracker.note_recording_ended("AAA01")

        north_past = north0 - speed * 70
        later = tracker.update(make_fix("BBB01", 71.0, 0.0, north_past, alt_ft=3000))
        self.assertEqual(starts(later), [])

    def test_msg4_velocity_arms_when_positions_are_stationary(self) -> None:
        tracker = PassTracker()
        speed = 250 * KNOT_MPS
        north = 45 * speed
        found = 0
        for i in range(5):
            tracker.note_velocity("MSG401", float(i), gs_kt=250, track_deg=180)
            actions = tracker.update(make_fix("MSG401", float(i), 0.0, north, alt_ft=4000))
            found += len(starts(actions))
        self.assertEqual(found, 1)

    def test_poll_enforces_the_cap_once(self) -> None:
        tracker = PassTracker()
        tracker.update(make_fix("CAP01", 0.0, 0.0, 400.0))
        self.assertEqual(tracker.poll(TAKE_SECONDS - 1), [])
        capped = tracker.poll(TAKE_SECONDS)
        self.assertEqual(len(capped), 1)
        self.assertEqual(capped[0].reason, "cap")
        self.assertEqual(tracker.poll(TAKE_SECONDS + 5), [])


if __name__ == "__main__":
    unittest.main()
