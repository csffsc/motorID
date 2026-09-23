"""Pick a PortAudio capture device and a native sample rate.

Field boxes (Raspberry Pi OS + ETS MLI-1U) often expose bcm2835 as the
default card. That jack is output-only; capture is the class-compliant USB
interface. USB Audio Class devices also frequently omit 32 kHz, so we fall
back to 48 kHz (or the device default) instead of letting PortAudio fail or
resample badly.
"""

import os

PREFERRED_SAMPLERATE = 32000
USB_FALLBACK_SAMPLERATE = 48000


def coerce_default_input_index(default_device):
    """Input index from sounddevice.default.device.

    That value is often an `_InputOutputPair`, not a list, tuple, or int.
    """
    if default_device is None:
        return None
    if isinstance(default_device, bool):
        return None
    if isinstance(default_device, int):
        index = default_device
    else:
        try:
            index = default_device[0]
        except (TypeError, IndexError, KeyError):
            return None
    if isinstance(index, bool):
        return None
    if isinstance(index, int) and index >= 0:
        return index
    return None


def device_spec_from_cli_and_env(cli_device, environ=None):
    """CLI `--device` wins; else MOTORID_AUDIO_DEVICE; else None (auto)."""
    if environ is None:
        environ = os.environ
    if cli_device is not None and str(cli_device).strip():
        return str(cli_device).strip()
    raw = environ.get("MOTORID_AUDIO_DEVICE")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    return None


def _capture_channels(device):
    try:
        return int(device.get("max_input_channels") or 0)
    except (TypeError, ValueError):
        return 0


def _device_name(device):
    return str(device.get("name") or "")


def is_usb_capture_device(device):
    if _capture_channels(device) <= 0:
        return False
    name = _device_name(device).lower()
    if "bcm2835" in name:
        return False
    return "usb" in name


def _spec_as_index(spec):
    if isinstance(spec, bool) or spec is None:
        return None
    if isinstance(spec, int):
        return spec
    text = str(spec).strip()
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    return None


def resolve_input_device_index(spec, devices):
    """Return a capture-device index, or None to leave PortAudio's default.

    Unset spec: first USB capture device if one exists, otherwise None so
    `sd.rec(device=None)` keeps host default behavior.
    """
    devices = list(devices)
    if spec is None or (isinstance(spec, str) and not str(spec).strip()):
        for index, device in enumerate(devices):
            if is_usb_capture_device(device):
                return index
        return None

    index = _spec_as_index(spec)
    if index is not None:
        if index < 0 or index >= len(devices):
            raise ValueError(
                f"Audio device index {index} is out of range "
                f"(0..{max(len(devices) - 1, 0)})"
            )
        device = devices[index]
        if _capture_channels(device) <= 0:
            raise ValueError(
                f"Audio device {index} ({_device_name(device)!r}) has no "
                "capture channels; pick USB Audio, not bcm2835"
            )
        return index

    needle = str(spec).strip().lower()
    for index, device in enumerate(devices):
        if needle in _device_name(device).lower() and _capture_channels(device) > 0:
            return index
    raise ValueError(f"No capture device matching {spec!r}")


def resolve_samplerate(preferred, fallback, device_default, is_supported):
    """Prefer 32 kHz; if that is not native, 48 kHz; else the device default."""
    if is_supported(preferred):
        return int(preferred)
    if is_supported(fallback):
        return int(fallback)
    if device_default:
        return int(device_default)
    return int(fallback)
