import io
import unittest
from contextlib import redirect_stdout

import geofence
from geofence import actions_for_message, apply_action, parse_sbs_line
from pass_tracker import (
    FENCE_CENTER_LAT,
    FENCE_CENTER_LON,
    ActionKind,
    PassTracker,
    TrackerAction,
)

KNOT_MPS = 0.514444
METERS_PER_DEG_LAT = 111_320.0


def north_of_mic(meters: float) -> tuple[float, float]:
    lat = FENCE_CENTER_LAT + meters / METERS_PER_DEG_LAT
    return lat, FENCE_CENTER_LON


def msg3(icao: str, alt: int, lat: float, lon: float, callsign: str = "N1") -> str:
    return (
        f"MSG,3,1,1,{icao},1,2026/09/23,00:00:00.000,2026/09/23,00:00:00.000,"
        f"{callsign},{alt},,,{lat:.6f},{lon:.6f},,,,"
    )


def msg4(icao: str, gs_kt: float, track_deg: float) -> str:
    return (
        f"MSG,4,1,1,{icao},1,2026/09/23,00:00:00.000,2026/09/23,00:00:00.000,"
        f",,{gs_kt},{track_deg},,,,"
    )


def starts(actions: list) -> list:
    return [action for action in actions if action.kind is ActionKind.START]


class StubRecorder:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.signals = 0
        self._busy = False

    def busy(self) -> bool:
        return self._busy

    def start(self, icao: str) -> bool:
        self.started.append(icao)
        self._busy = True
        return True

    def signal_stop(self) -> bool:
        self.signals += 1
        self._busy = False
        return True


class GeofenceMessageTests(unittest.TestCase):
    def test_parse_ignores_non_position_and_velocity_messages(self) -> None:
        self.assertIsNone(parse_sbs_line(""))
        self.assertIsNone(parse_sbs_line("not,a,message"))
        self.assertIsNone(
            parse_sbs_line(
                "MSG,1,1,1,ABCDEF,1,2026/09/23,00:00:00.000,2026/09/23,00:00:00.000,N1,,,,,,,,,,,"
            )
        )

    def test_overhead_position_starts_a_take(self) -> None:
        tracker = PassTracker()
        message = parse_sbs_line(msg3("ABCDEF", 1800, FENCE_CENTER_LAT, FENCE_CENTER_LON))
        assert message is not None
        self.assertEqual(message.kind, "position")
        self.assertEqual(message.callsign, "N1")
        actions = actions_for_message(tracker, message, now=0.0)
        self.assertEqual(len(starts(actions)), 1)
        self.assertEqual(starts(actions)[0].reason, "overhead")

    def test_high_altitude_overhead_does_not_start(self) -> None:
        tracker = PassTracker()
        message = parse_sbs_line(msg3("ABCDEF", 9000, FENCE_CENTER_LAT, FENCE_CENTER_LON))
        assert message is not None
        self.assertEqual(actions_for_message(tracker, message, now=0.0), [])

    def test_msg4_velocity_arms_a_stationary_track(self) -> None:
        tracker = PassTracker()
        lat, lon = north_of_mic(45 * 250 * KNOT_MPS)
        found = 0
        for i in range(5):
            velocity = parse_sbs_line(msg4("ABCDEF", 250, 180))
            assert velocity is not None
            self.assertEqual(velocity.kind, "velocity")
            actions_for_message(tracker, velocity, now=float(i))
            position = parse_sbs_line(msg3("ABCDEF", 4000, lat, lon))
            assert position is not None
            found += len(starts(actions_for_message(tracker, position, now=float(i))))
        self.assertEqual(found, 1)

    def test_second_aircraft_is_not_queued(self) -> None:
        tracker = PassTracker()
        first = parse_sbs_line(msg3("AAAAAA", 1000, FENCE_CENTER_LAT, FENCE_CENTER_LON))
        assert first is not None
        self.assertEqual(len(starts(actions_for_message(tracker, first, now=0.0))), 1)

        lat, lon = north_of_mic(5_700.0)
        second_starts = 0
        for i in range(5):
            velocity = parse_sbs_line(msg4("BBBBBB", 250, 180))
            assert velocity is not None
            actions_for_message(tracker, velocity, now=float(i))
            position = parse_sbs_line(msg3("BBBBBB", 3000, lat, lon))
            assert position is not None
            second_starts += len(starts(actions_for_message(tracker, position, now=float(i))))
        self.assertEqual(second_starts, 0)

    def test_climb_signals_the_recorder_and_the_cap_does_not(self) -> None:
        original = geofence.RECORD_AUDIO
        geofence.RECORD_AUDIO = True
        try:
            tracker = PassTracker()
            recorder = StubRecorder()
            with redirect_stdout(io.StringIO()):
                apply_action(TrackerAction(ActionKind.START, "ABCDEF", "overhead"), tracker, recorder)
                apply_action(TrackerAction(ActionKind.STOP, "ABCDEF", "cap"), tracker, recorder)
                self.assertEqual(recorder.signals, 0)
                apply_action(TrackerAction(ActionKind.STOP, "ABCDEF", "climb"), tracker, recorder)
            self.assertEqual(recorder.started, ["ABCDEF"])
            self.assertEqual(recorder.signals, 1)
        finally:
            geofence.RECORD_AUDIO = original

    def test_position_line_launches_a_take(self) -> None:
        original = geofence.RECORD_AUDIO
        geofence.RECORD_AUDIO = True
        try:
            tracker = PassTracker()
            recorder = StubRecorder()
            line = msg3("ABCDEF", 1800, FENCE_CENTER_LAT, FENCE_CENTER_LON, callsign="N2914A")
            with redirect_stdout(io.StringIO()):
                geofence._handle_line(tracker, recorder, line, now=0.0)
            self.assertEqual(recorder.started, ["ABCDEF"])
        finally:
            geofence.RECORD_AUDIO = original


if __name__ == "__main__":
    unittest.main()
