import os
import tempfile
import unittest

import record_paths


class ChooseRecordDirTest(unittest.TestCase):
    def test_mnt_b_mount_is_the_ssd_record_dir(self) -> None:
        mounts = [("/dev/sda1", "/mnt/b", "ext4"), ("/dev/mmcblk0p2", "/", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable={"/mnt/b", "/"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/mnt/b/motorid/recordings")
        self.assertEqual(source, "mntb")

    def test_mntb_mountpoint_is_the_ssd_record_dir(self) -> None:
        mounts = [("/dev/sda1", "/mntb", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable={"/mntb"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/mntb/motorid/recordings")
        self.assertEqual(source, "mntb")

    def test_basename_mntb_counts_when_the_path_is_longer(self) -> None:
        mounts = [("/dev/sda1", "/media/pi/mntb", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable={"/media/pi/mntb"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/media/pi/mntb/motorid/recordings")
        self.assertEqual(source, "mntb")

    def test_label_mntb_selects_that_mount(self) -> None:
        mounts = [("/dev/sda1", "/media/ssd", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device="/dev/sda1",
            writable={"/media/ssd"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/media/ssd/motorid/recordings")
        self.assertEqual(source, "mntb")

    def test_root_labeled_mntb_is_not_used(self) -> None:
        mounts = [("/dev/mmcblk0p2", "/", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device="/dev/mmcblk0p2",
            writable={"/"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/home/pi/motorid/recordings")
        self.assertEqual(source, "script directory")

    def test_unwritable_ssd_falls_back_to_the_script_directory(self) -> None:
        mounts = [("/dev/sda1", "/mnt/b", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable=set(),
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/home/pi/motorid/recordings")
        self.assertEqual(source, "script directory")

    def test_missing_mntb_falls_back_to_the_script_directory(self) -> None:
        mounts = [("/dev/mmcblk0p2", "/", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable={"/"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/home/pi/motorid/recordings")
        self.assertEqual(source, "script directory")

    def test_env_dir_wins_over_the_ssd(self) -> None:
        mounts = [("/dev/sda1", "/mnt/b", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir="/var/tmp/takes",
            mounts=mounts,
            label_device=None,
            writable={"/mnt/b"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/var/tmp/takes")
        self.assertEqual(source, "MOTORID_RECORD_DIR")

    def test_tmpfs_named_mntb_is_skipped(self) -> None:
        mounts = [("tmpfs", "/mnt/b", "tmpfs"), ("/dev/mmcblk0p2", "/", "ext4")]
        path, source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable={"/mnt/b", "/"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/home/pi/motorid/recordings")
        self.assertEqual(source, "script directory")

    def test_prefers_mnt_b_over_another_mntb_mount(self) -> None:
        mounts = [
            ("/dev/sdb1", "/media/mntb", "ext4"),
            ("/dev/sda1", "/mnt/b", "ext4"),
        ]
        path, _source = record_paths.choose_record_dir(
            env_dir=None,
            mounts=mounts,
            label_device=None,
            writable={"/media/mntb", "/mnt/b"},
            script_dir="/home/pi/motorid",
        )
        self.assertEqual(path, "/mnt/b/motorid/recordings")


class MountTextTest(unittest.TestCase):
    def test_parses_proc_mounts_and_unescapes_spaces(self) -> None:
        text = "/dev/sda1 /mnt/my\\040ssd ext4 rw,relatime 0 0\n"
        mounts = record_paths.parse_mounts(text)
        self.assertEqual(mounts, [("/dev/sda1", "/mnt/my ssd", "ext4")])


class PlaceWavTest(unittest.TestCase):
    def test_basename_lands_in_the_record_dir(self) -> None:
        self.assertEqual(
            record_paths.place_wav("recording.wav", "/mnt/b/motorid/recordings"),
            "/mnt/b/motorid/recordings/recording.wav",
        )

    def test_explicit_path_stays_put(self) -> None:
        self.assertEqual(
            record_paths.place_wav("/tmp/one.wav", "/mnt/b/motorid/recordings"),
            "/tmp/one.wav",
        )


class ResolveRecordDirTest(unittest.TestCase):
    def test_creates_the_ssd_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mount = os.path.join(tmp, "mntb")
            os.mkdir(mount)
            mounts_text = f"/dev/sda1 {mount} ext4 rw 0 0\n"
            path, source = record_paths.resolve_record_dir(
                environ={},
                mounts_text=mounts_text,
                label_device=None,
                script_dir=os.path.join(tmp, "repo"),
                use_host_label=False,
            )
            self.assertEqual(path, os.path.join(mount, "motorid", "recordings"))
            self.assertEqual(source, "mntb")
            self.assertTrue(os.path.isdir(path))
