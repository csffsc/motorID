"""WAV directory selection.

The field Pi boots from an SD card. A 90 second 32 kHz 32-bit WAV is about
11 MB, and those writes belong on the 256 GB SATA SSD (mntb) instead.
"""

import os

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

_PSEUDO_FSTYPES = frozenset(
    {
        "autofs",
        "bpf",
        "cgroup",
        "cgroup2",
        "configfs",
        "debugfs",
        "devpts",
        "devtmpfs",
        "fusectl",
        "hugetlbfs",
        "mqueue",
        "nsfs",
        "overlay",
        "proc",
        "pstore",
        "ramfs",
        "securityfs",
        "squashfs",
        "sysfs",
        "tmpfs",
        "tracefs",
    }
)


def _unescape_mount(value: str) -> str:
    out = bytearray()
    index = 0
    while index < len(value):
        piece = value[index : index + 4]
        if len(piece) == 4 and piece[0] == "\\" and piece[1:].isdigit():
            out.append(int(piece[1:], 8))
            index += 4
            continue
        out.extend(value[index].encode("utf-8"))
        index += 1
    return out.decode("utf-8")


def parse_mounts(text: str) -> list[tuple[str, str, str]]:
    mounts: list[tuple[str, str, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        source, target, fstype = parts[0], parts[1], parts[2]
        mounts.append((_unescape_mount(source), _unescape_mount(target), fstype))
    return mounts


def _normalize_mount(path: str) -> str:
    if path != "/":
        return path.rstrip("/")
    return path


def _named_mntb(mountpoint: str) -> bool:
    folded = mountpoint.casefold()
    if folded in ("/mnt/b", "/mntb"):
        return True
    return os.path.basename(mountpoint).casefold() == "mntb"


def _ssd_rank(mountpoint: str) -> int:
    folded = mountpoint.casefold()
    if folded == "/mnt/b":
        return 0
    if folded == "/mntb":
        return 1
    return 2


def _same_device(mount_source: str, label_device: str) -> bool:
    if mount_source == label_device:
        return True
    if os.path.exists(mount_source) and os.path.exists(label_device):
        return os.path.realpath(mount_source) == os.path.realpath(label_device)
    return False


def choose_record_dir(
    *,
    env_dir: str | None,
    mounts: list[tuple[str, str, str]],
    label_device: str | None,
    writable: set[str],
    script_dir: str,
) -> tuple[str, str]:
    if env_dir is not None and env_dir.strip() != "":
        return os.path.abspath(env_dir), "MOTORID_RECORD_DIR"

    named: list[str] = []
    for _source, target, fstype in mounts:
        if fstype in _PSEUDO_FSTYPES:
            continue
        mountpoint = _normalize_mount(target)
        if mountpoint == "/" or mountpoint not in writable:
            continue
        if _named_mntb(mountpoint):
            named.append(mountpoint)
    if named:
        best = min(named, key=_ssd_rank)
        return os.path.join(best, "motorid", "recordings"), "mntb"

    if label_device:
        for source, target, fstype in mounts:
            if fstype in _PSEUDO_FSTYPES:
                continue
            mountpoint = _normalize_mount(target)
            if mountpoint == "/" or mountpoint not in writable:
                continue
            if _same_device(source, label_device):
                return os.path.join(mountpoint, "motorid", "recordings"), "mntb"

    return os.path.join(script_dir, "recordings"), "script directory"


def place_wav(filename: str, record_dir: str) -> str:
    if os.path.isabs(filename) or os.path.dirname(filename):
        return filename
    return os.path.join(record_dir, filename)


def format_record_dir(path: str, source: str) -> str:
    if source == "mntb":
        return f"Recordings: {path} (mntb SATA SSD)"
    if source == "MOTORID_RECORD_DIR":
        return f"Recordings: {path} (MOTORID_RECORD_DIR)"
    if source == "script directory":
        return f"Recordings: {path} (script directory; mntb unavailable)"
    raise ValueError(f"unknown recording directory source: {source}")


def _default_label_device() -> str | None:
    label = "/dev/disk/by-label/mntb"
    if os.path.exists(label):
        return os.path.realpath(label)
    return None


def _read_mounts_text() -> str:
    with open("/proc/mounts", encoding="utf-8") as handle:
        return handle.read()


def resolve_record_dir(
    *,
    environ: dict[str, str] | None = None,
    mounts_text: str | None = None,
    label_device: str | None = None,
    script_dir: str | None = None,
    use_host_label: bool = True,
) -> tuple[str, str]:
    if environ is None:
        environ = dict(os.environ)
    if script_dir is None:
        script_dir = SCRIPT_DIR
    if mounts_text is None:
        mounts_text = _read_mounts_text()
    resolved_label = label_device
    if resolved_label is None and use_host_label:
        resolved_label = _default_label_device()

    mounts = parse_mounts(mounts_text)
    writable = {
        _normalize_mount(target)
        for _source, target, fstype in mounts
        if fstype not in _PSEUDO_FSTYPES and os.access(_normalize_mount(target), os.W_OK)
    }
    path, source = choose_record_dir(
        env_dir=environ.get("MOTORID_RECORD_DIR"),
        mounts=mounts,
        label_device=resolved_label,
        writable=writable,
        script_dir=script_dir,
    )
    os.makedirs(path, exist_ok=True)
    return path, source
