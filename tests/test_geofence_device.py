import unittest

import geofence


class GeofenceAudioDeviceWiringTests(unittest.TestCase):
    def test_passes_device_flag_when_set(self):
        cmd = geofence.build_audiorecord_cmd("ABC123", duration=90, device="USB")
        self.assertIn("--device", cmd)
        self.assertEqual(cmd[cmd.index("--device") + 1], "USB")
        self.assertIn("ABC123", cmd)
        self.assertIn("90", cmd)

    def test_omits_device_flag_when_unset(self):
        cmd = geofence.build_audiorecord_cmd("ABC123", duration=90, device=None)
        self.assertNotIn("--device", cmd)

    def test_reads_motorid_audio_device_env(self):
        self.assertEqual(
            geofence.audio_device_arg({"MOTORID_AUDIO_DEVICE": "1"}),
            "1",
        )
        self.assertIsNone(geofence.audio_device_arg({}))
        self.assertIsNone(geofence.audio_device_arg({"MOTORID_AUDIO_DEVICE": "  "}))


if __name__ == "__main__":
    unittest.main()
