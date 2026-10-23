"""Select the FlyCatcher tuners by serial. Does not open a radio unless asked.

Default prints the Pi steps. capture-1090, write-uat-serial, and capture-978
are the only commands that run a radio tool. require-fly978 reads sysfs and
exits 1 when serial fly978 is not on the UAT product, so dump978 cannot fall
through to the Blog V4's serial 00000001.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Literal, Never, TextIO

ADS_B_SERIAL = "fly1090"
UAT_SERIAL = "fly978"
FACTORY_SERIAL = "00000001"
UAT_PRODUCT = "FlyCatcher_UAT"
ADS_B_PRODUCT = "FlyCatcher_ADS_B"

CAPTURE_1090 = ["timeout", "15", "rtl_adsb", "-d", ADS_B_SERIAL]
UAT_CONNECTOR = "127.0.0.1,30978,uat_in"
DUMP978_EXEC = [
    "dump978-fa",
    "--sdr",
    f"driver=rtlsdr,serial={UAT_SERIAL}",
    "--raw-port",
    "127.0.0.1:30978",
]
CAPTURE_978 = ["timeout", "20", *DUMP978_EXEC[:3], "--raw-stdout"]

SYSFS_DEVICES = "/sys/bus/usb/devices"
_RTL_LINE = re.compile(r"^\s*(\d+):\s+(.*?),\s+SN:\s+(\S+)\s*$")
_HEX = re.compile(r"[^0-9A-Fa-f]")

CommandName = Literal[
    "steps",
    "capture-1090",
    "write-uat-serial",
    "capture-978",
    "require-fly978",
    "show-readsb",
]
COMMANDS: tuple[CommandName, ...] = (
    "steps",
    "capture-1090",
    "write-uat-serial",
    "capture-978",
    "require-fly978",
    "show-readsb",
)

STEPS = f"""\
FlyCatcher probe. This command does not stop readsb and does not write an EEPROM.

rtl_test -t on the Pi, with the Blog V4 unplugged, listed:
  0  Nooelec, {ADS_B_PRODUCT}, SN: {ADS_B_SERIAL}
  1  Nooelec, {UAT_PRODUCT}, SN: {FACTORY_SERIAL}

usb_claim_interface error -6 means readsb already holds {ADS_B_SERIAL}.
That open is not a Mode S frame. If the Blog V4 is plugged in again it
also uses serial {FACTORY_SERIAL}, so the EEPROM write still requires
product {UAT_PRODUCT}.

1. systemctl --user stop motorid-geofence.service
   Stop readsb with the same systemctl form that already shows it active
   (systemctl status readsb, or systemctl --user status readsb).
2. python -m flycatcher capture-1090
   That runs: timeout 15 rtl_adsb -d {ADS_B_SERIAL}
   A line starting with * is a 1090ES frame.
3. python -m flycatcher write-uat-serial
   Runs rtl_eeprom -d <index> -s {UAT_SERIAL} only when that index's product
   is {UAT_PRODUCT} and its serial is still {FACTORY_SERIAL}.
   Serial {FACTORY_SERIAL} is also the Blog V4. The write refuses that product.
   Reboot the Pi after a successful write. The HAT keeps the old serial until then.
4. python -m flycatcher capture-978
   Runs dump978-fa --sdr driver=rtlsdr,serial={UAT_SERIAL} --raw-stdout
   rtl_adsb is not a 978 check. A missing {UAT_SERIAL} serial exits without
   opening {FACTORY_SERIAL}.

Start readsb again, then systemctl --user start motorid-geofence.service.
"""


class TunerError(Exception):
    """The tuner list is not safe to program or open."""


@dataclass(frozen=True)
class Tuner:
    index: int | None
    manufacturer: str
    product: str
    serial: str


class Completed:
    def __init__(self, returncode: int, stdout: str, stderr: str):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


Runner = Callable[..., Completed]


def parse_rtl_test(text: str) -> list[Tuner]:
    """Devices from `rtl_test -t`, including a run that then fails to claim."""
    devices = []
    for line in text.splitlines():
        match = _RTL_LINE.match(line)
        if match is None:
            continue
        left = match.group(2)
        if ", " not in left:
            continue
        manufacturer, product = left.split(", ", 1)
        devices.append(Tuner(int(match.group(1)), manufacturer, product, match.group(3)))
    return devices


def parse_sysfs(root: str) -> list[Tuner]:
    """USB product and serial files. Reading them does not claim the interface."""
    if not os.path.isdir(root):
        return []
    devices = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        product_path = os.path.join(path, "product")
        serial_path = os.path.join(path, "serial")
        if not os.path.isfile(product_path) or not os.path.isfile(serial_path):
            continue
        product = _read_text(product_path)
        serial = _read_text(serial_path)
        if not product or not serial:
            continue
        manufacturer = _read_text(os.path.join(path, "manufacturer"))
        devices.append(Tuner(None, manufacturer, product, serial))
    return devices


def uat_eeprom_index(devices: list[Tuner]) -> int:
    """Index for `rtl_eeprom -d`. Refuses every product except FlyCatcher_UAT."""
    matches = [
        device
        for device in devices
        if device.product == UAT_PRODUCT
        and device.serial == FACTORY_SERIAL
        and device.index is not None
    ]
    if len(matches) != 1:
        raise TunerError(
            "refusing EEPROM write: need exactly one "
            f"{UAT_PRODUCT} with serial {FACTORY_SERIAL}"
        )
    index = matches[0].index
    if index is None:
        raise TunerError("refusing EEPROM write without an rtl_test index")
    return index


def fly978_present(devices: list[Tuner]) -> bool:
    return any(
        device.product == UAT_PRODUCT and device.serial == UAT_SERIAL for device in devices
    )


def merge_readsb_defaults(text: str, with_uat: bool = False) -> str:
    """Pin readsb to serial fly1090 and loopback SBS. 978 stays off unless asked."""
    receiver = _assignment_tokens(text, "RECEIVER_OPTIONS")
    net = _assignment_tokens(text, "NET_OPTIONS")
    text = _replace_assignment(text, "RECEIVER_OPTIONS", " ".join(_receiver_tokens(receiver)))
    text = _replace_assignment(text, "NET_OPTIONS", " ".join(_net_tokens(net, with_uat)))
    return text


def main(
    argv: list[str] | None = None,
    run: Runner | None = None,
    list_rtl: Callable[[], str] | None = None,
    sysfs_root: str | None = None,
    stdout: TextIO | None = None,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    output = sys.stdout if stdout is None else stdout
    runner = _subprocess_run if run is None else run
    lister = _list_rtl if list_rtl is None else list_rtl
    root = SYSFS_DEVICES if sysfs_root is None else sysfs_root
    command = args[0] if args else "steps"
    if command not in COMMANDS:
        output.write(f"unknown command: {command}\n")
        return 2
    return _run_command(command, args[1:], runner, lister, root, output)


def _run_command(
    command: CommandName,
    rest: list[str],
    run: Runner,
    list_rtl: Callable[[], str],
    sysfs_root: str,
    stdout: TextIO,
) -> int:
    if command == "steps":
        stdout.write(STEPS)
        return 0
    if command == "capture-1090":
        return _capture_1090(run, stdout)
    if command == "write-uat-serial":
        return _write_uat_serial(run, list_rtl, stdout)
    if command == "capture-978":
        return _capture_978(run, sysfs_root, stdout)
    if command == "require-fly978":
        return _require_fly978(sysfs_root, stdout)
    if command == "show-readsb":
        return _show_readsb(rest, stdout)
    return _never(command)


def _capture_1090(run: Runner, stdout: TextIO) -> int:
    proc = run(CAPTURE_1090, input=None)
    blob = f"{proc.stdout}\n{proc.stderr}"
    if "usb_claim_interface error -6" in blob:
        stdout.write(f"{ADS_B_SERIAL} is busy. Stop readsb, then run capture-1090 again.\n")
        return 1
    addresses = _valid_addresses(proc.stdout) + _valid_addresses(proc.stderr)
    seen: list[str] = []
    for address in addresses:
        if address not in seen:
            seen.append(address)
    if seen:
        for address in seen:
            stdout.write(address + "\n")
        return 0
    stdout.write(blob)
    stdout.write("rtl_adsb printed no checksum-valid DF11 or DF17 address.\n")
    return 3


def _write_uat_serial(run: Runner, list_rtl: Callable[[], str], stdout: TextIO) -> int:
    try:
        index = uat_eeprom_index(parse_rtl_test(list_rtl()))
    except TunerError as exc:
        stdout.write(f"{exc}\n")
        return 1
    argv = ["rtl_eeprom", "-d", str(index), "-s", UAT_SERIAL]
    if FACTORY_SERIAL in argv:
        stdout.write("refusing an EEPROM command that names the shared serial\n")
        return 1
    proc = run(argv, input=b"y\n")
    stdout.write(proc.stdout)
    stdout.write(proc.stderr)
    if proc.returncode != 0:
        return proc.returncode or 1
    blob = f"{proc.stdout}\n{proc.stderr}"
    if fly978_present(parse_rtl_test(list_rtl())):
        stdout.write(f"{UAT_PRODUCT} serial is {UAT_SERIAL}.\n")
        return 0
    if "Configuration successfully written" in blob and "replug" in blob.lower():
        stdout.write(
            f"{UAT_PRODUCT} serial {UAT_SERIAL} is stored. "
            "Reboot the Pi so the HAT enumerates it, then run capture-978. "
            "Do not write the EEPROM again.\n"
        )
        return 0
    stdout.write(
        f"rtl_eeprom returned 0 but {UAT_PRODUCT} does not show serial {UAT_SERIAL} yet.\n"
    )
    return 1


def _capture_978(run: Runner, sysfs_root: str, stdout: TextIO) -> int:
    if not fly978_present(parse_sysfs(sysfs_root)):
        stdout.write(
            f"{UAT_SERIAL} is not on {UAT_PRODUCT}. Refusing to open serial {FACTORY_SERIAL}.\n"
        )
        return 1
    proc = run(CAPTURE_978, input=None)
    if _saw_uat(proc.stdout) or _saw_uat(proc.stderr):
        stdout.write(proc.stdout)
        return 0
    stdout.write(f"{proc.stdout}\n{proc.stderr}")
    stdout.write("dump978-fa printed no UAT frame.\n")
    return 3


def _require_fly978(sysfs_root: str, stdout: TextIO) -> int:
    if fly978_present(parse_sysfs(sysfs_root)):
        stdout.write(f"{UAT_SERIAL} present on {UAT_PRODUCT}\n")
        return 0
    stdout.write(
        f"{UAT_SERIAL} is not on {UAT_PRODUCT}; refusing to open serial {FACTORY_SERIAL}\n"
    )
    return 1


def _show_readsb(rest: list[str], stdout: TextIO) -> int:
    write = False
    with_uat = False
    path = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--write":
            write = True
        elif token == "--with-uat":
            with_uat = True
        elif token == "--file" and index + 1 < len(rest):
            path = rest[index + 1]
            index += 1
        else:
            stdout.write("usage: flycatcher show-readsb --file PATH [--write] [--with-uat]\n")
            return 2
        index += 1
    if path is None:
        text = ""
    else:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    merged = merge_readsb_defaults(text, with_uat=with_uat)
    if not merged.endswith("\n"):
        merged += "\n"
    if write:
        if path is None:
            stdout.write("show-readsb --write needs --file\n")
            return 2
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(merged)
        except PermissionError:
            stdout.write(
                f"cannot write {path}: Permission denied. The file was not changed.\n"
                "Rerun with the same privileges that restart readsb:\n"
                f"sudo .venv/bin/python -m flycatcher show-readsb --file {path} --write\n"
            )
            stdout.write(merged)
            return 1
    stdout.write(merged)
    return 0


def _receiver_tokens(tokens: list[str]) -> list[str]:
    rewritten = []
    saw_device = False
    saw_type = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--device" and index + 1 < len(tokens):
            value = tokens[index + 1]
            if value in ("0", FACTORY_SERIAL):
                value = ADS_B_SERIAL
            rewritten.extend(["--device", value])
            saw_device = True
            index += 2
            continue
        if token.startswith("--device="):
            value = token.split("=", 1)[1]
            if value in ("0", FACTORY_SERIAL):
                value = ADS_B_SERIAL
            rewritten.append(f"--device={value}")
            saw_device = True
            index += 1
            continue
        if token == "--device-type" or token.startswith("--device-type="):
            saw_type = True
        rewritten.append(token)
        index += 1
    if not saw_device:
        rewritten.extend(["--device", ADS_B_SERIAL])
    if not saw_type:
        rewritten.extend(["--device-type", "rtlsdr"])
    return rewritten


def _net_tokens(tokens: list[str], with_uat: bool = False) -> list[str]:
    rewritten = []
    saw_net = False
    saw_bind = False
    saw_sbs = False
    saw_uat = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--net":
            saw_net = True
            rewritten.append(token)
            index += 1
            continue
        if token == "--net-bind-address" and index + 1 < len(tokens):
            rewritten.extend(["--net-bind-address", "127.0.0.1"])
            saw_bind = True
            index += 2
            continue
        if token.startswith("--net-bind-address="):
            rewritten.append("--net-bind-address=127.0.0.1")
            saw_bind = True
            index += 1
            continue
        if token == "--net-sbs-port" and index + 1 < len(tokens):
            port = tokens[index + 1]
            if port == "0":
                port = "30003"
            rewritten.extend(["--net-sbs-port", port])
            saw_sbs = True
            index += 2
            continue
        if token == "--net-connector" and index + 1 < len(tokens):
            value = tokens[index + 1]
            if _is_uat_port(value):
                if with_uat:
                    rewritten.extend(["--net-connector", UAT_CONNECTOR])
                    saw_uat = True
            else:
                rewritten.extend(["--net-connector", value])
            index += 2
            continue
        rewritten.append(token)
        index += 1
    if not saw_net:
        rewritten.insert(0, "--net")
    if not saw_bind:
        rewritten.extend(["--net-bind-address", "127.0.0.1"])
    if not saw_sbs:
        rewritten.extend(["--net-sbs-port", "30003"])
    if with_uat and not saw_uat:
        rewritten.extend(["--net-connector", UAT_CONNECTOR])
    return rewritten


def _is_uat_port(value: str) -> bool:
    parts = value.split(",")
    return len(parts) >= 2 and parts[1] == "30978"


def _assignment_tokens(text: str, name: str) -> list[str]:
    for line in text.splitlines():
        tokens = _line_tokens(line, name)
        if tokens is not None:
            return tokens
    return []


def _line_tokens(line: str, name: str) -> list[str] | None:
    stripped = line.strip()
    if stripped.startswith("export "):
        stripped = stripped[len("export ") :]
    prefix = f"{name}="
    if not stripped.startswith(prefix):
        return None
    raw = stripped[len(prefix) :]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    return raw.split()


def _replace_assignment(text: str, name: str, value: str) -> str:
    lines = text.splitlines(keepends=True)
    found = False
    rewritten = []
    for line in lines:
        if _line_tokens(line, name) is None:
            rewritten.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())]
        export = "export " if line.strip().startswith("export ") else ""
        rewritten.append(f'{indent}{export}{name}="{value}"\n')
        found = True
    if found:
        return "".join(rewritten)
    suffix = "" if text.endswith("\n") or text == "" else "\n"
    return f'{text}{suffix}{name}="{value}"\n'


_FRAME = re.compile(r"\*([0-9A-Fa-f]+);")


def _crc24(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1FFF409
            crc &= 0xFFFFFF
    return crc


def icao_from_mode_s(hex_text: str) -> str | None:
    """ICAO address for a checksum-valid DF11 or DF17 frame, else None."""
    try:
        msg = bytes.fromhex(hex_text)
    except ValueError:
        return None
    df = msg[0] >> 3
    if df == 11 and len(msg) != 7:
        return None
    if df == 17 and len(msg) != 14:
        return None
    if df not in (11, 17):
        return None
    if _crc24(msg) != 0 or len(msg) < 4:
        return None
    return msg[1:4].hex()


def _valid_addresses(text: str) -> list[str]:
    found = []
    for match in _FRAME.finditer(text):
        address = icao_from_mode_s(match.group(1))
        if address is not None:
            found.append(address)
    return found


def _saw_uat(text: str) -> bool:
    for line in text.splitlines():
        body = line.strip()
        if not body or body[0] not in "+-":
            continue
        if len(_HEX.sub("", body[1:])) >= 8:
            return True
    return False


def _read_text(path: str) -> str:
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read().strip()


def _subprocess_run(argv: list[str], input: bytes | None = None) -> Completed:
    try:
        proc = subprocess.run(argv, input=input, capture_output=True, check=False)
    except OSError as exc:
        return Completed(127, "", str(exc))
    return Completed(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _list_rtl() -> str:
    proc = _subprocess_run(["rtl_test", "-t"])
    return f"{proc.stdout}\n{proc.stderr}"


def _never(value: Never) -> int:
    raise RuntimeError(f"unhandled command: {value!r}")


if __name__ == "__main__":
    sys.exit(main())
