import os
import subprocess
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

import geofence


class ImmediateThread:
    def __init__(self, target=None, **kwargs):
        self._target = target
        self.daemon = False

    def start(self):
        if self._target:
            self._target()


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


class TriggerActionDeviceWiringTests(unittest.TestCase):
    def setUp(self):
        geofence.audio_in_progress = False

    def test_trigger_action_passes_env_device_to_recorder(self):
        run = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))
        with patch.object(geofence, "RECORD_AUDIO", True), patch.object(
            geofence.subprocess, "run", run
        ), patch.object(geofence.threading, "Thread", ImmediateThread), patch.dict(
            os.environ, {"MOTORID_AUDIO_DEVICE": "USB"}
        ), patch("sys.stdout", StringIO()):
            geofence.trigger_action("ABC123", "N1", 42.53, -71.35, 1000)
        cmd = run.call_args[0][0]
        self.assertIn("--device", cmd)
        self.assertEqual(cmd[cmd.index("--device") + 1], "USB")
        self.assertIn("ABC123", cmd)

    def test_trigger_action_prints_child_stdout_on_failure(self):
        def boom(*args, **kwargs):
            raise subprocess.CalledProcessError(
                2,
                args[0],
                output="No capture device matching 'yeti'\n",
                stderr="",
            )

        stdout = StringIO()
        with patch.object(geofence, "RECORD_AUDIO", True), patch.object(
            geofence.subprocess, "run", boom
        ), patch.object(geofence.threading, "Thread", ImmediateThread), patch(
            "sys.stdout", stdout
        ):
            geofence.trigger_action("ABC123", "N1", 42.53, -71.35, 1000)
        logged = stdout.getvalue()
        self.assertIn("yeti", logged)
        self.assertIn("failed", logged.lower())


if __name__ == "__main__":
    unittest.main()
