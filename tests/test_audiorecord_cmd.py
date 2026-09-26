import os
import sys
import tempfile
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from audio_device import PREFERRED_SAMPLERATE, USB_FALLBACK_SAMPLERATE


class FakePortAudioError(Exception):
    pass


def _pi_field_devices():
    return [
        {
            "name": "bcm2835 Headphones: - (hw:0,0)",
            "max_input_channels": 0,
            "max_output_channels": 2,
            "default_samplerate": 44100.0,
        },
        {
            "name": "USB Audio Device: - (hw:1,0)",
            "max_input_channels": 1,
            "max_output_channels": 0,
            "default_samplerate": 48000.0,
        },
        {
            "name": "pulse",
            "max_input_channels": 32,
            "max_output_channels": 32,
            "default_samplerate": 44100.0,
        },
    ]


def _check_input_settings(**kwargs):
    rate = kwargs.get("samplerate")
    if rate == USB_FALLBACK_SAMPLERATE:
        return None
    raise ValueError("sample rate not supported")


def _install_fake_sounddevice():
    fake_sd = MagicMock()
    fake_sd.PortAudioError = FakePortAudioError
    fake_sd.query_devices.return_value = _pi_field_devices()
    fake_sd.default.device = [1, 0]
    fake_sd.check_input_settings.side_effect = _check_input_settings
    sys.modules["sounddevice"] = fake_sd
    return fake_sd


_FAKE_SD = _install_fake_sounddevice()

import audiorecord_cmd  # noqa: E402


class AudiorecordMainWiringTests(unittest.TestCase):
    def setUp(self):
        _FAKE_SD.query_devices.return_value = _pi_field_devices()
        _FAKE_SD.check_input_settings.side_effect = _check_input_settings
        _FAKE_SD.default.device = [1, 0]
        audiorecord_cmd.sd = _FAKE_SD

    def test_main_uses_usb_device_at_48k_when_32k_not_native(self):
        constructed = {}
        real_recorder = audiorecord_cmd.ContinuousRecorder

        class SpyRecorder(real_recorder):
            def __init__(self, *args, **kwargs):
                constructed.update(kwargs)
                super().__init__(*args, **kwargs)

            def start_recording(self):
                constructed["started"] = True

            def stop_recording(self):
                constructed["stopped"] = True

        argv = [
            "audiorecord_cmd.py",
            "--duration",
            "1",
            "--filename",
            "recording.wav",
        ]
        with patch.object(audiorecord_cmd, "ContinuousRecorder", SpyRecorder), patch.object(
            sys, "argv", argv
        ), patch.object(audiorecord_cmd.time, "sleep"), patch("sys.stdout", StringIO()):
            audiorecord_cmd.main()

        self.assertEqual(constructed.get("device"), 1)
        self.assertEqual(constructed.get("fs"), USB_FALLBACK_SAMPLERATE)
        self.assertNotEqual(constructed.get("fs"), PREFERRED_SAMPLERATE)

    def test_relative_filename_uses_writable_ssd_directory(self):
        constructed = {}

        class SpyRecorder(audiorecord_cmd.ContinuousRecorder):
            def __init__(self, *args, **kwargs):
                constructed["filename"] = kwargs.get("filename")
                super().__init__(*args, **kwargs)

            def start_recording(self):
                return None

            def stop_recording(self):
                return None

        argv = ["audiorecord_cmd.py", "--duration", "1", "--filename", "recording.wav"]
        with tempfile.TemporaryDirectory() as data, tempfile.TemporaryDirectory() as cwd:
            with patch("catalog.DATA_RECORDING_DIR", data), patch(
                "catalog.os.getcwd", return_value=cwd
            ), patch.object(
                audiorecord_cmd, "ContinuousRecorder", SpyRecorder
            ), patch.object(sys, "argv", argv), patch.object(
                audiorecord_cmd.time, "sleep"
            ), patch("sys.stdout", StringIO()):
                audiorecord_cmd.main()
            self.assertEqual(constructed["filename"], os.path.join(data, "recording.wav"))

            blocked = os.path.join(cwd, "blocked")
            os.mkdir(blocked)
            os.chmod(blocked, 0o555)
            try:
                with patch("catalog.DATA_RECORDING_DIR", blocked), patch(
                    "catalog.os.getcwd", return_value=cwd
                ), patch.object(
                    audiorecord_cmd, "ContinuousRecorder", SpyRecorder
                ), patch.object(sys, "argv", argv), patch.object(
                    audiorecord_cmd.time, "sleep"
                ), patch("sys.stdout", StringIO()):
                    audiorecord_cmd.main()
            finally:
                os.chmod(blocked, 0o755)
            self.assertEqual(constructed["filename"], os.path.join(cwd, "recording.wav"))

    def test_record_passes_device_and_rate_to_portaudio(self):
        rec_kwargs = {}

        def fake_rec(frames, **kwargs):
            rec_kwargs.update(kwargs)
            rec_kwargs["frames"] = frames
            return [[0.0]]

        recorder = audiorecord_cmd.ContinuousRecorder(
            duration=1, fs=USB_FALLBACK_SAMPLERATE, device=1
        )
        recorder.recording = True

        def stop_after_one(*args, **kwargs):
            recorder.recording = False
            return fake_rec(*args, **kwargs)

        with patch.object(audiorecord_cmd.sd, "rec", stop_after_one), patch.object(
            audiorecord_cmd.sd, "wait"
        ):
            recorder._record()

        self.assertEqual(rec_kwargs.get("device"), 1)
        self.assertEqual(rec_kwargs.get("samplerate"), USB_FALLBACK_SAMPLERATE)

    def test_unknown_device_exits_on_stderr(self):
        argv = ["audiorecord_cmd.py", "--device", "yeti"]
        stderr = StringIO()
        with patch.object(sys, "argv", argv), patch.object(
            sys, "stderr", stderr
        ), self.assertRaises(SystemExit) as ctx:
            audiorecord_cmd.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("yeti", stderr.getvalue())
        self.assertIn("USB Audio", stderr.getvalue())

    def test_default_input_index_reads_sounddevice_pair(self):
        class FakeInputOutputPair:
            def __getitem__(self, index):
                return (4, 0)[index]

        _FAKE_SD.default.device = FakeInputOutputPair()
        self.assertEqual(audiorecord_cmd._default_input_index(), 4)


if __name__ == "__main__":
    unittest.main()
