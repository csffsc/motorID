"""FlyCatcher tuner selection. No USB, no rtl_eeprom, no readsb."""

import os
import tempfile
import unittest
from io import StringIO

import flycatcher


LISTING = """\
Found 3 device(s):
  0:  Nooelec, FlyCatcher_ADS_B, SN: fly1090
  1:  Nooelec, FlyCatcher_UAT, SN: 00000001
  2:  RTLSDRBlog, Blog V4, SN: 00000001
Using device 0: Generic RTL2832U OEM
usb_claim_interface error -6
Failed to open rtlsdr device #0.
"""

TWO = """\
Found 2 device(s):
  0:  Nooelec, FlyCatcher_ADS_B, SN: fly1090
  1:  Nooelec, FlyCatcher_UAT, SN: 00000001
Using device 0: Generic RTL2832U OEM
usb_claim_interface error -6
Failed to open rtlsdr device #0.
"""

SWAPPED = """\
Found 3 device(s):
  0:  RTLSDRBlog, Blog V4, SN: 00000001
  1:  Nooelec, FlyCatcher_ADS_B, SN: fly1090
  2:  Nooelec, FlyCatcher_UAT, SN: 00000001
"""

READSB_BEFORE = """\
RECEIVER_OPTIONS="--device 0 --device-type rtlsdr --gain 49.6"
NET_OPTIONS="--net --net-sbs-port 30003 --net-beast-port 30005"
"""


def _main(argv, **kwargs):
    kwargs.setdefault("stdout", StringIO())
    return flycatcher.main(argv, **kwargs)


class Completed:
    def __init__(self, code, out, err):
        self.returncode = code
        self.stdout = out
        self.stderr = err


def _write_sysfs(root, name, manufacturer, product, serial):
    path = os.path.join(root, name)
    os.makedirs(path)
    for key, value in (
        ("manufacturer", manufacturer),
        ("product", product),
        ("serial", serial),
    ):
        with open(os.path.join(path, key), "w", encoding="utf-8") as handle:
            handle.write(value + "\n")


class ParseTests(unittest.TestCase):
    def test_rtl_test_list_keeps_product_and_serial(self):
        devices = flycatcher.parse_rtl_test(LISTING)
        self.assertEqual(
            [(d.index, d.product, d.serial) for d in devices],
            [
                (0, "FlyCatcher_ADS_B", "fly1090"),
                (1, "FlyCatcher_UAT", "00000001"),
                (2, "Blog V4", "00000001"),
            ],
        )

    def test_eeprom_index_is_the_uat_product_not_the_shared_serial(self):
        self.assertEqual(flycatcher.uat_eeprom_index(flycatcher.parse_rtl_test(LISTING)), 1)
        self.assertEqual(flycatcher.uat_eeprom_index(flycatcher.parse_rtl_test(SWAPPED)), 2)
        self.assertEqual(flycatcher.uat_eeprom_index(flycatcher.parse_rtl_test(TWO)), 1)

    def test_eeprom_index_refuses_the_other_products(self):
        blog = flycatcher.parse_rtl_test(
            "  0:  RTLSDRBlog, Blog V4, SN: 00000001\n"
            "  1:  Nooelec, FlyCatcher_ADS_B, SN: fly1090\n"
        )
        with self.assertRaises(flycatcher.TunerError):
            flycatcher.uat_eeprom_index(blog)
        already = flycatcher.parse_rtl_test(
            "  1:  Nooelec, FlyCatcher_UAT, SN: fly978\n"
        )
        with self.assertRaises(flycatcher.TunerError):
            flycatcher.uat_eeprom_index(already)


class CommandTests(unittest.TestCase):
    def test_default_prints_steps_and_runs_nothing(self):
        calls = []
        out = StringIO()
        code = _main([], run=lambda argv, input=None: calls.append(argv), stdout=out)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        text = out.getvalue()
        self.assertIn("rtl_adsb -d fly1090", text)
        self.assertIn("FlyCatcher_UAT", text)
        self.assertIn("rtl_eeprom -d", text)
        self.assertIn("serial=fly978", text)
        self.assertIn("00000001", text)
        self.assertNotIn("raw_in", text)

    def test_capture_1090_uses_the_fly1090_serial(self):
        seen = []

        def run(argv, input=None):
            seen.append((argv, input))
            return Completed(124, "*8d4840d6202cc371c32ce0576098;\n", "")

        out = StringIO()
        self.assertEqual(_main(["capture-1090"], run=run, stdout=out), 0)
        self.assertIn("4840d6", out.getvalue())
        self.assertEqual(seen, [(["timeout", "15", "rtl_adsb", "-d", "fly1090"], None)])

    def test_capture_1090_rejects_a_checksum_failure(self):
        def run(argv, input=None):
            return Completed(124, "*8da4631099112233;\n", "")

        self.assertEqual(_main(["capture-1090"], run=run), 3)

    def test_capture_1090_accepts_a_valid_all_call(self):
        def run(argv, input=None):
            return Completed(124, "*5da1b2c306b148;\n", "")

        out = StringIO()
        self.assertEqual(_main(["capture-1090"], run=run, stdout=out), 0)
        self.assertIn("a1b2c3", out.getvalue())

    def test_capture_1090_stays_failed_when_the_tuner_is_busy(self):
        def run(argv, input=None):
            return Completed(1, "", "usb_claim_interface error -6\n")

        self.assertEqual(_main(["capture-1090"], run=run), 1)

    def test_capture_1090_fails_when_no_frame_is_printed(self):
        def run(argv, input=None):
            return Completed(0, "Found 1 device(s):\n", "")

        self.assertEqual(_main(["capture-1090"], run=run), 3)

    def test_write_uat_serial_targets_only_the_uat_index(self):
        seen = []
        lists = [LISTING, LISTING.replace("FlyCatcher_UAT, SN: 00000001", "FlyCatcher_UAT, SN: fly978")]

        def run(argv, input=None):
            seen.append((argv, input))
            return Completed(0, "", "")

        code = _main(
            ["write-uat-serial"],
            run=run,
            list_rtl=lambda: lists.pop(0),
        )
        self.assertEqual(code, 0)
        self.assertEqual(seen[0][0], ["rtl_eeprom", "-d", "1", "-s", "fly978"])
        self.assertEqual(seen[0][1], b"y\n")
        self.assertNotIn("00000001", seen[0][0])

    def test_write_succeeds_when_the_hat_must_be_replugged(self):
        def run(argv, input=None):
            return Completed(
                0,
                "Configuration successfully written.\n"
                "Please replug the device for changes to take effect.\n",
                "",
            )

        out = StringIO()
        code = _main(
            ["write-uat-serial"],
            run=run,
            list_rtl=lambda: TWO,
            stdout=out,
        )
        self.assertEqual(code, 0)
        self.assertIn("Reboot", out.getvalue())

    def test_write_refuses_when_the_uat_line_is_missing(self):
        calls = []

        def run(argv, input=None):
            calls.append(argv)
            return Completed(0, "", "")

        code = _main(
            ["write-uat-serial"],
            run=run,
            list_rtl=lambda: "  0:  RTLSDRBlog, Blog V4, SN: 00000001\n",
        )
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])

    def test_capture_978_requires_fly978_and_does_not_call_rtl_adsb(self):
        seen = []

        def run(argv, input=None):
            seen.append(argv)
            return Completed(0, "+0123456789abcdef;\n", "")

        with tempfile.TemporaryDirectory() as root:
            _write_sysfs(root, "1-1.2", "Nooelec", "FlyCatcher_UAT", "fly978")
            code = _main(["capture-978"], run=run, sysfs_root=root)
        self.assertEqual(code, 0)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("rtl_adsb", seen[0])
        self.assertIn("driver=rtlsdr,serial=fly978", seen[0])
        self.assertNotIn("00000001", seen[0])

    def test_capture_978_does_not_open_the_factory_serial(self):
        calls = []

        def run(argv, input=None):
            calls.append(argv)
            return Completed(0, "", "")

        with tempfile.TemporaryDirectory() as root:
            _write_sysfs(root, "1-1.2", "Nooelec", "FlyCatcher_UAT", "00000001")
            _write_sysfs(root, "1-1.3", "RTLSDRBlog", "Blog V4", "00000001")
            code = _main(["capture-978"], run=run, sysfs_root=root)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])

    def test_require_fly978_fails_closed_without_that_serial(self):
        with tempfile.TemporaryDirectory() as root:
            _write_sysfs(root, "1-1.2", "Nooelec", "FlyCatcher_UAT", "00000001")
            code = _main(["require-fly978"], sysfs_root=root)
        self.assertEqual(code, 1)

    def test_require_fly978_accepts_the_renamed_uat_tuner(self):
        with tempfile.TemporaryDirectory() as root:
            _write_sysfs(root, "1-1.2", "Nooelec", "FlyCatcher_UAT", "fly978")
            _write_sysfs(root, "1-1.4", "RTLSDRBlog", "Blog V4", "00000001")
            code = _main(["require-fly978"], sysfs_root=root)
        self.assertEqual(code, 0)


class ShippedFileTests(unittest.TestCase):
    def test_readsb_snippet_pins_fly1090_and_uat_in(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "deploy", "readsb", "flycatcher.conf")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn('--device fly1090', text)
        self.assertIn("--net-bind-address 127.0.0.1", text)
        self.assertIn("--net-sbs-port 30003", text)
        self.assertNotIn("uat_in", text)
        self.assertNotIn("30978", text)
        self.assertNotIn("00000001", text)
        self.assertNotIn("raw_in", text)

    def test_install_notes_name_the_probe_and_the_units(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "installation_instructions.md")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        for snippet in (
            "python -m flycatcher capture-1090",
            "python -m flycatcher write-uat-serial",
            "python -m flycatcher capture-978",
            "deploy/user/motorid-dump978.service",
            "deploy/readsb/flycatcher.conf",
            "driver=rtlsdr,serial=fly978",
            "DUMP1090_HOST=127.0.0.1",
            "DUMP1090_PORT=30003",
        ):
            self.assertIn(snippet, text)
        self.assertNotIn("serial=00000001", text)
        self.assertNotIn("raw_in", text)


class ReadsbMergeTests(unittest.TestCase):
    def test_merge_pins_fly1090_and_uat_in_without_dropping_beast(self):
        merged = flycatcher.merge_readsb_defaults(READSB_BEFORE)
        self.assertIn('--device fly1090', merged)
        self.assertNotIn("--device 0", merged)
        self.assertNotIn("00000001", merged)
        self.assertIn("--net-bind-address 127.0.0.1", merged)
        self.assertIn("--net-sbs-port 30003", merged)
        self.assertNotIn("uat_in", merged)
        self.assertNotIn("30978", merged)
        self.assertIn("--net-beast-port 30005", merged)
        self.assertIn("--gain 49.6", merged)
        self.assertNotIn("raw_in", merged)

    def test_merge_drops_a_978_connector_unless_asked(self):
        source = (
            'NET_OPTIONS="--net --net-bind-address 0.0.0.0 --net-sbs-port 30003 '
            '--net-connector 127.0.0.1,30978,raw_in"\n'
        )
        merged = flycatcher.merge_readsb_defaults(source)
        self.assertIn("--net-bind-address 127.0.0.1", merged)
        self.assertNotIn("0.0.0.0", merged)
        self.assertNotIn("30978", merged)
        self.assertNotIn("raw_in", merged)
        asked = flycatcher.merge_readsb_defaults(source, with_uat=True)
        self.assertIn("--net-connector 127.0.0.1,30978,uat_in", asked)
        self.assertNotIn("raw_in", asked)

    def test_show_readsb_does_not_write_unless_asked(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "readsb")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(READSB_BEFORE)
            with open(path, encoding="utf-8") as handle:
                before = handle.read()
            out = StringIO()
            code = flycatcher.main(["show-readsb", "--file", path], stdout=out)
            self.assertEqual(code, 0)
            self.assertIn("--device fly1090", out.getvalue())
            self.assertNotIn("uat_in", out.getvalue())
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), before)
            code = flycatcher.main(["show-readsb", "--file", path, "--write"], stdout=out)
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                written = handle.read()
            self.assertIn("--net-sbs-port 30003", written)
            self.assertNotIn("uat_in", written)
            self.assertNotEqual(written, before)

    def test_show_readsb_write_reports_a_root_owned_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "readsb")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(READSB_BEFORE)
            os.chmod(path, 0o444)
            out = StringIO()
            code = flycatcher.main(
                ["show-readsb", "--file", path, "--write"],
                stdout=out,
            )
            self.assertEqual(code, 1)
            text = out.getvalue()
            self.assertIn("Permission denied", text)
            self.assertIn("sudo", text)
            self.assertIn("--device fly1090", text)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), READSB_BEFORE)
