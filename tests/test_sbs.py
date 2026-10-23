import unittest

from sbs import SbsRing, line_record, parse_sbs

from tests.sbs_lines import msg1, msg3, msg4, msg_unknown


class ParseSbsTests(unittest.TestCase):
    def test_blank_altitude_is_not_zero(self):
        parsed = parse_sbs(msg3(alt=""))
        self.assertIsNone(parsed["altitude"])
        self.assertNotEqual(parsed["altitude"], 0)
        self.assertNotEqual(parsed["altitude"], "0")

    def test_unknown_msg_type_parses(self):
        parsed = parse_sbs(msg_unknown())
        self.assertEqual(parsed["msg_type"], "9")
        self.assertEqual(parsed["icao24"], "ac90a8")

    def test_short_line_does_not_parse(self):
        self.assertIsNone(parse_sbs("MSG,3,,,AC90A8"))

    def test_msg1_callsign_and_msg4_kinematics(self):
        ident = parse_sbs(msg1(callsign="UAL123  "))
        self.assertEqual(ident["callsign"], "UAL123")
        vel = parse_sbs(msg4())
        self.assertEqual(vel["ground_speed"], "250")
        self.assertEqual(vel["track"], "180")
        self.assertEqual(vel["vertical_rate"], "64")

    def test_tilde_sets_addr_non_icao(self):
        parsed = parse_sbs(msg1(icao="~AC90A8"))
        self.assertEqual(parsed["icao24"], "ac90a8")
        self.assertTrue(parsed["addr_non_icao"])

    def test_merged_position_parses_and_uat_text_does_not(self):
        parsed = parse_sbs(msg3())
        self.assertEqual(parsed["msg_type"], "3")
        self.assertEqual(parsed["icao24"], "ac90a8")
        self.assertEqual(parsed["lat"], "42.5014")
        self.assertEqual(parsed["lon"], "-71.3571")
        self.assertIsNone(parse_sbs("+8d4e2010aabbcc;"))
        self.assertIsNone(parse_sbs("-00a1b2c3d4e5;"))
        self.assertIsNone(parse_sbs('{"type":"FIS-B","product":"METAR"}'))


class SbsRingTests(unittest.TestCase):
    def test_dump_clears_and_keeps_order(self):
        ring = SbsRing(maxlen=8)
        ring.push("ac90a8", line_record(msg1(), "t1"))
        ring.push("ac90a8", line_record(msg4(), "t2"))
        dumped = ring.dump("ac90a8")
        self.assertEqual([row["raw"] for row in dumped], [msg1(), msg4()])
        self.assertEqual(ring.dump("ac90a8"), [])

    def test_maxlen_drops_oldest(self):
        ring = SbsRing(maxlen=2)
        ring.push("ac90a8", line_record("MSG,1,,,AC90A8,,,,,,,ONE", "t1"))
        ring.push("ac90a8", line_record("MSG,4,,,AC90A8,,,,,,,TWO", "t2"))
        ring.push("ac90a8", line_record("MSG,3,,,AC90A8,,,,,,,THREE", "t3"))
        dumped = ring.dump("ac90a8")
        self.assertEqual([row["recv_at"] for row in dumped], ["t2", "t3"])
        self.assertTrue(all("ONE" not in row["raw"] for row in dumped))

    def test_hexes_do_not_share_a_bucket(self):
        ring = SbsRing()
        ring.push("ac90a8", line_record(msg1(), "t"))
        ring.push("a12ae4", line_record(msg1(icao="A12AE4"), "t"))
        dumped = ring.dump("ac90a8")
        self.assertEqual(len(dumped), 1)
        self.assertIn("AC90A8", dumped[0]["raw"])
        self.assertNotIn("A12AE4", dumped[0]["raw"])


if __name__ == "__main__":
    unittest.main()
