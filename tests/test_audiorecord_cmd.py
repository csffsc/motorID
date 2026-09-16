from __future__ import annotations

import unittest

import numpy as np

from audiorecord_cmd import has_input_device, pcm_int32, ContinuousRecorder


class HasInputDeviceTests(unittest.TestCase):
    def test_true_when_a_device_has_input_channels(self) -> None:
        self.assertTrue(has_input_device([{"max_input_channels": 2}]))

    def test_false_when_no_input_channels(self) -> None:
        self.assertFalse(has_input_device([{"max_input_channels": 0}]))
        self.assertFalse(has_input_device([]))


class PcmInt32Tests(unittest.TestCase):
    def test_peak_positive_does_not_overflow_int32(self) -> None:
        samples = np.array([[1.0], [-1.0]], dtype=np.float32)
        out = pcm_int32(samples)
        self.assertEqual(out.dtype, np.int32)
        self.assertEqual(int(out[0, 0]), 2147483647)
        self.assertEqual(int(out[1, 0]), -2147483647)

    def test_empty_stop_does_not_save(self) -> None:
        rec = ContinuousRecorder(
            filename="unused.wav", duration=1, require_input=False
        )
        saved = rec.stop_recording()
        self.assertFalse(saved)


if __name__ == "__main__":
    unittest.main()
