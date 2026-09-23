import unittest

from audio_device import (
    PREFERRED_SAMPLERATE,
    USB_FALLBACK_SAMPLERATE,
    coerce_default_input_index,
    device_spec_from_cli_and_env,
    resolve_input_device_index,
    resolve_samplerate,
)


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


class DeviceSpecFromCliAndEnvTests(unittest.TestCase):
    def test_cli_wins_over_env(self):
        spec = device_spec_from_cli_and_env("USB Audio", {"MOTORID_AUDIO_DEVICE": "0"})
        self.assertEqual(spec, "USB Audio")

    def test_env_used_when_cli_unset(self):
        spec = device_spec_from_cli_and_env(None, {"MOTORID_AUDIO_DEVICE": "USB"})
        self.assertEqual(spec, "USB")

    def test_unset_cli_and_env_means_auto(self):
        spec = device_spec_from_cli_and_env(None, {})
        self.assertIsNone(spec)

    def test_blank_cli_and_env_mean_auto(self):
        spec = device_spec_from_cli_and_env("  ", {"MOTORID_AUDIO_DEVICE": "   "})
        self.assertIsNone(spec)

    def test_strips_whitespace(self):
        spec = device_spec_from_cli_and_env(None, {"MOTORID_AUDIO_DEVICE": "  1  "})
        self.assertEqual(spec, "1")


class ResolveInputDeviceTests(unittest.TestCase):
    def test_unset_prefers_usb_capture_not_bcm2835(self):
        index = resolve_input_device_index(None, _pi_field_devices())
        self.assertEqual(index, 1)

    def test_unset_without_usb_uses_portaudio_default(self):
        devices = [
            {
                "name": "bcm2835 Headphones: - (hw:0,0)",
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 44100.0,
            },
            {
                "name": "pulse",
                "max_input_channels": 32,
                "max_output_channels": 32,
                "default_samplerate": 44100.0,
            },
        ]
        index = resolve_input_device_index(None, devices)
        self.assertIsNone(index)

    def test_name_substring_picks_usb_audio(self):
        index = resolve_input_device_index("USB Audio", _pi_field_devices())
        self.assertEqual(index, 1)

    def test_numeric_index_string(self):
        index = resolve_input_device_index("1", _pi_field_devices())
        self.assertEqual(index, 1)

    def test_integer_index(self):
        index = resolve_input_device_index(1, _pi_field_devices())
        self.assertEqual(index, 1)

    def test_rejects_output_only_index(self):
        with self.assertRaises(ValueError):
            resolve_input_device_index("0", _pi_field_devices())

    def test_rejects_unknown_name(self):
        with self.assertRaises(ValueError):
            resolve_input_device_index("yeti", _pi_field_devices())

    def test_rejects_out_of_range_index(self):
        with self.assertRaises(ValueError):
            resolve_input_device_index("9", _pi_field_devices())


class CoerceDefaultInputIndexTests(unittest.TestCase):
    def test_none(self) -> None:
        self.assertIsNone(coerce_default_input_index(None))

    def test_int(self) -> None:
        self.assertEqual(coerce_default_input_index(3), 3)

    def test_negative_int_is_unset(self) -> None:
        self.assertIsNone(coerce_default_input_index(-1))

    def test_list_pair(self) -> None:
        self.assertEqual(coerce_default_input_index([1, 0]), 1)

    def test_tuple_pair(self) -> None:
        self.assertEqual(coerce_default_input_index((2, 0)), 2)

    def test_sounddevice_input_output_pair(self) -> None:
        """sounddevice.default.device is _InputOutputPair, not list/tuple/int."""

        class FakeInputOutputPair:
            def __init__(self, inp: int, out: int) -> None:
                self._pair = (inp, out)

            def __getitem__(self, index: int) -> int:
                return self._pair[index]

        pair = FakeInputOutputPair(2, 0)
        self.assertNotIsInstance(pair, (list, tuple, int))
        self.assertEqual(coerce_default_input_index(pair), 2)


class ResolveSamplerateTests(unittest.TestCase):
    def test_keeps_32k_when_native(self):
        supported = {PREFERRED_SAMPLERATE, USB_FALLBACK_SAMPLERATE}
        rate = resolve_samplerate(
            preferred=PREFERRED_SAMPLERATE,
            fallback=USB_FALLBACK_SAMPLERATE,
            device_default=44100,
            is_supported=supported.__contains__,
        )
        self.assertEqual(rate, PREFERRED_SAMPLERATE)

    def test_uses_48k_when_32k_not_native(self):
        supported = {USB_FALLBACK_SAMPLERATE}
        rate = resolve_samplerate(
            preferred=PREFERRED_SAMPLERATE,
            fallback=USB_FALLBACK_SAMPLERATE,
            device_default=44100,
            is_supported=supported.__contains__,
        )
        self.assertEqual(rate, USB_FALLBACK_SAMPLERATE)

    def test_uses_device_default_when_neither_32k_nor_48k(self):
        rate = resolve_samplerate(
            preferred=PREFERRED_SAMPLERATE,
            fallback=USB_FALLBACK_SAMPLERATE,
            device_default=44100,
            is_supported=lambda _rate: False,
        )
        self.assertEqual(rate, 44100)

    def test_uses_48k_when_device_default_unknown(self):
        rate = resolve_samplerate(
            preferred=PREFERRED_SAMPLERATE,
            fallback=USB_FALLBACK_SAMPLERATE,
            device_default=None,
            is_supported=lambda _rate: False,
        )
        self.assertEqual(rate, USB_FALLBACK_SAMPLERATE)


if __name__ == "__main__":
    unittest.main()
