"""Resolve benchmark paths to NVMe drives and read their Composite temperature.

``resolve_bench_drives(paths)`` takes any list of mounted paths. For each it
runs ``stat()``, splits ``st_dev`` into major:minor, opens
``/sys/dev/block/MAJ:MIN`` and, for a partition, finds the parent disk under
``/sys/block``. The disk's ``device`` entry is either the NVMe controller or,
with native NVMe multipath, the NVMe subsystem whose ``nvmeN`` entries are its
controllers. The controller's ``hwmonN`` child holds ``temp1_input``, the
required Composite temperature. No drive count or ``nvme0``/``nvme1`` naming
is assumed, and no mount table or ``findmnt`` is used.

btrfs reports an anonymous ``st_dev`` (major 0) for every subvolume. For
those paths the ``BTRFS_IOC_FS_INFO`` ioctl gives the filesystem UUID, and
``/sys/fs/btrfs/<UUID>/devices/`` lists its member block devices. A
single-device btrfs then resolves from that member like any other partition.

Multi-device btrfs, device-mapper (dm, LVM, LUKS), md RAID, loop devices,
non-NVMe disks and other anonymous device IDs (overlayfs, tmpfs, network
filesystems, or a path not mounted into the container) are reported as
unresolved with a reason naming what was found.

Every lookup is relative to ``root`` (``/`` in the container), and ``stat``
and the btrfs query can be replaced, so fixture trees can supply controlled
device IDs.
"""

from __future__ import annotations

import errno
import os
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .host import NOT_PRESENT, Sample, _natural, _read_int, _read_text, _Unavailable

DRIVES_SOURCE = "drives"
COMPOSITE = "composite_temperature_c"

SYS_DEV_BLOCK = "sys/dev/block"
SYS_BLOCK = "sys/block"
# Entry name under /sys/dev/block. Fixture tests on Windows, which forbids
# ':' in file names, may replace it.
DEV_BLOCK_NAME = "{major}:{minor}"
SYS_FS_BTRFS = "sys/fs/btrfs"

# _IOR(0x94, 31, struct btrfs_ioctl_fs_info_args); the struct is 1024 bytes
# with the 16-byte fsid after two u64 fields.
BTRFS_IOC_FS_INFO = 0x8400941F
_BTRFS_FS_INFO_SIZE = 1024
_BTRFS_FSID_OFFSET = 16
# Errors meaning "this filesystem does not implement the btrfs ioctl".
_NOT_BTRFS_ERRNOS = {errno.ENOTTY, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS}

NO_HWMON = "no hwmon under NVMe controller"

_NVME_DISK = re.compile(r"nvme\d+n\d+")
_NVME_CONTROLLER = re.compile(r"nvme\d+")
_HWMON = re.compile(r"hwmon\d+")


class UnresolvedDrive(Exception):
    """A bench path could not be mapped to an NVMe drive; the message says why."""


@dataclass(frozen=True)
class BenchDrive:
    """One bench path resolved to its physical NVMe drive.

    ``device`` is the whole disk (``/dev/nvme0n1``) and ``partition`` the
    partition holding the path, or ``None`` when the filesystem is on the
    whole disk. ``hwmon`` is the controller's hwmon directory, or ``None``
    when the kernel exposes none. ``btrfs_fsid`` is the btrfs filesystem
    UUID when the path was resolved through btrfs, otherwise ``None``.
    """

    bench_path: str
    device: str
    partition: str | None
    controller: str
    model: str | None
    serial: str
    hwmon: Path | None
    btrfs_fsid: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Plain values for the ``ready`` line."""
        return {
            "bench_path": self.bench_path,
            "device": self.device,
            "partition": self.partition,
            "controller": self.controller,
            "model": self.model,
            "serial": self.serial,
            "btrfs_fsid": self.btrfs_fsid,
        }


def split_dev(st_dev: int) -> tuple[int, int]:
    """Split a Linux ``dev_t`` into (major, minor), as glibc does.

    Works on any platform, so fixture tests can run where ``os.major`` is
    unavailable.
    """
    # glibc's masks are 32-bit; Python's ~ would keep higher bits.
    major = ((st_dev >> 8) & 0xFFF) | ((st_dev >> 32) & 0xFFFFF000)
    minor = (st_dev & 0xFF) | ((st_dev >> 12) & 0xFFFFFF00)
    return major, minor


def make_dev(major: int, minor: int) -> int:
    """Inverse of ``split_dev``, as glibc's ``makedev``."""
    return (((major & 0xFFF) << 8) | ((major & 0xFFFFF000) << 32)
            | (minor & 0xFF) | ((minor & 0xFFFFFF00) << 12))


def _text(path: Path) -> str | None:
    try:
        return _read_text(path).strip() or None
    except _Unavailable:
        return None


def _uevent(entry: Path) -> dict[str, str]:
    values = {}
    for line in (_text(entry / "uevent") or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


def _children(path: Path, pattern: re.Pattern[str]) -> list[Path]:
    try:
        found = [child for child in path.iterdir()
                 if pattern.fullmatch(child.name) and child.is_dir()]
    except OSError:
        return []
    return sorted(found, key=lambda child: _natural(child.name))


def _slaves(disk_dir: Path) -> str:
    try:
        names = sorted((p.name for p in (disk_dir / "slaves").iterdir()), key=_natural)
    except OSError:
        names = []
    return f" on {', '.join(names)}" if names else ""


def _check_stacked(name: str, disk_dir: Path) -> None:
    """Raise for device kinds that have no single NVMe controller."""
    if name.startswith("dm-"):
        mapped = _text(disk_dir / "dm" / "name")
        label = f" ({mapped})" if mapped else ""
        raise UnresolvedDrive(
            f"device-mapper device {name}{label}{_slaves(disk_dir)}; "
            "dm, LVM and LUKS are not supported")
    if name.startswith("md"):
        raise UnresolvedDrive(
            f"md RAID device {name}{_slaves(disk_dir)}; md is not supported")
    if name.startswith("loop"):
        backing = _text(disk_dir / "loop" / "backing_file")
        label = f" backed by {backing}" if backing else ""
        raise UnresolvedDrive(f"loop device {name}{label}; not supported")
    if not _NVME_DISK.fullmatch(name):
        model = _text(disk_dir / "device" / "model")
        label = f" ({model})" if model else ""
        raise UnresolvedDrive(f"/dev/{name}{label} is not an NVMe drive")


def _controller(disk_dir: Path, name: str) -> Path:
    """Find the controller behind an NVMe disk, directly or via its subsystem."""
    device = disk_dir / "device"
    if not device.is_dir():
        raise UnresolvedDrive(f"/dev/{name} has no device entry in sysfs")
    # With native multipath, device is nvme-subsysN, which lists its
    # controllers as nvmeN entries. A controller itself has none (its
    # namespaces are nvmeNnM or nvmeNcCnM). Dual-port drives list several
    # controllers; they report the same drive, so the first is used.
    controllers = _children(device, _NVME_CONTROLLER)
    if controllers and not _children(device, _HWMON):
        return controllers[0]
    return device


def _controller_name(controller: Path) -> str:
    name = _uevent(controller).get("DEVNAME")
    if name and _NVME_CONTROLLER.fullmatch(name):
        return name
    return Path(os.path.realpath(controller)).name


def btrfs_fsid(path: str) -> str | None:
    """Return the btrfs filesystem UUID holding ``path``, or None if not btrfs.

    Uses the ``BTRFS_IOC_FS_INFO`` ioctl, which needs no privileges. Raises
    ``UnresolvedDrive`` when the path cannot be opened or the query fails for
    another reason.
    """
    try:
        import fcntl
    except ImportError:  # not Linux
        return None
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        raise UnresolvedDrive(f"cannot open path: {exc.strerror or type(exc).__name__}") from None
    try:
        args = bytearray(_BTRFS_FS_INFO_SIZE)
        fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, args, True)
    except OSError as exc:
        if exc.errno in _NOT_BTRFS_ERRNOS:
            return None
        raise UnresolvedDrive(
            f"btrfs filesystem info query failed: {exc.strerror or type(exc).__name__}") from None
    finally:
        os.close(fd)
    return str(uuid.UUID(bytes=bytes(args[_BTRFS_FSID_OFFSET:_BTRFS_FSID_OFFSET + 16])))


def _btrfs_member(root: Path, fsid: str) -> Path:
    """Return the sysfs entry of the single block device holding btrfs ``fsid``."""
    devices = root / SYS_FS_BTRFS / fsid / "devices"
    try:
        members = sorted(devices.iterdir(), key=lambda p: _natural(p.name))
    except OSError:
        raise UnresolvedDrive(f"btrfs filesystem {fsid} has no devices list in /sys/fs/btrfs") from None
    if not members:
        raise UnresolvedDrive(f"btrfs filesystem {fsid} lists no devices")
    if len(members) > 1:
        names = ", ".join(member.name for member in members)
        raise UnresolvedDrive(
            f"btrfs filesystem {fsid} spans {names}; multi-device btrfs is not supported")
    return members[0]


def resolve_bench_drive(
    path: str,
    *,
    root: Path | str = "/",
    stat: Callable[[str], os.stat_result] = os.stat,
    btrfs: Callable[[str], str | None] = btrfs_fsid,
) -> BenchDrive:
    """Resolve one mounted path. Raises ``UnresolvedDrive`` with the reason.

    ``btrfs`` returns the btrfs filesystem UUID for a path, or None when the
    path is not on btrfs; fixture tests replace it along with ``stat``.
    """
    root = Path(root)
    try:
        st_dev = stat(path).st_dev
    except FileNotFoundError:
        raise UnresolvedDrive("path does not exist") from None
    except OSError as exc:
        raise UnresolvedDrive(f"cannot stat path: {exc.strerror or type(exc).__name__}") from None
    major, minor = split_dev(st_dev)
    fsid = None
    if major == 0:
        # btrfs gives every subvolume an anonymous device; map it through
        # the filesystem UUID to its member device instead.
        fsid = btrfs(path)
        if fsid is None:
            raise UnresolvedDrive(
                f"anonymous device {major}:{minor} (overlayfs, tmpfs or a network filesystem, "
                "or the path is not mounted into the container); not supported")
        entry = _btrfs_member(root, fsid)
    else:
        entry = root / SYS_DEV_BLOCK / DEV_BLOCK_NAME.format(major=major, minor=minor)
        if not entry.is_dir():
            raise UnresolvedDrive(f"no block device {major}:{minor} in /sys/dev/block")
    uevent = _uevent(entry)
    name = uevent.get("DEVNAME")
    if not name:
        raise UnresolvedDrive(f"block device {entry.name} has no DEVNAME in its uevent")

    partition = None
    disk = name
    if uevent.get("DEVTYPE") == "partition":
        partition = f"/dev/{name}"
        try:
            parents = [d.name for d in (root / SYS_BLOCK).iterdir() if (d / name).is_dir()]
        except OSError:
            parents = []
        if len(parents) != 1:
            raise UnresolvedDrive(f"cannot find the disk holding partition {name}")
        disk = parents[0]
    disk_dir = root / SYS_BLOCK / disk
    _check_stacked(disk, disk_dir)

    controller = _controller(disk_dir, disk)
    serial = _text(disk_dir / "device" / "serial") or _text(controller / "serial")
    if serial is None:
        raise UnresolvedDrive(f"/dev/{disk}: serial number unreadable")
    model = _text(disk_dir / "device" / "model") or _text(controller / "model")
    hwmons = _children(controller, _HWMON)
    return BenchDrive(
        bench_path=path,
        device=f"/dev/{disk}",
        partition=partition,
        controller=_controller_name(controller),
        model=model,
        serial=serial,
        hwmon=hwmons[0] if hwmons else None,
        btrfs_fsid=fsid,
    )


def resolve_bench_drives(
    paths: Iterable[str],
    *,
    root: Path | str = "/",
    stat: Callable[[str], os.stat_result] = os.stat,
    btrfs: Callable[[str], str | None] = btrfs_fsid,
) -> tuple[list[BenchDrive], dict[str, str]]:
    """Resolve every path. Returns ``(drives, unresolved)``.

    ``drives`` follows the order of ``paths``; ``unresolved`` maps each path
    that failed to its reason. Several paths may resolve to the same drive.
    """
    drives: list[BenchDrive] = []
    unresolved: dict[str, str] = {}
    for path in paths:
        try:
            drives.append(resolve_bench_drive(path, root=root, stat=stat, btrfs=btrfs))
        except UnresolvedDrive as exc:
            unresolved[path] = str(exc)
    return drives, unresolved


def _unique(drives: Iterable[BenchDrive]) -> dict[str, list[BenchDrive]]:
    by_serial: dict[str, list[BenchDrive]] = {}
    for drive in drives:
        by_serial.setdefault(drive.serial, []).append(drive)
    return by_serial


def drive_devices(drives: Iterable[BenchDrive]) -> dict[str, dict[str, Any]]:
    """The ``meta`` devices entries, one per physical drive, keyed by serial."""
    devices = {}
    for serial, group in _unique(drives).items():
        first = group[0]
        devices[serial] = {
            "kind": "nvme",
            "serial": serial,
            "model": first.model,
            "device": first.device,
            "controller": first.controller,
            "bench_paths": [drive.bench_path for drive in group],
        }
    return devices


def read_drive(drive: BenchDrive) -> Sample:
    """Read the Composite temperature (controller hwmon ``temp1``) in °C."""
    at = time.time()
    if drive.hwmon is None:
        return Sample({}, {COMPOSITE: NO_HWMON}, at)
    try:
        millidegrees = _read_int(drive.hwmon / "temp1_input")
    except _Unavailable as exc:
        return Sample({}, {COMPOSITE: str(exc)}, at)
    return Sample({COMPOSITE: millidegrees / 1000}, {}, at)


def read_drives(drives: Iterable[BenchDrive]) -> dict[str, Sample]:
    """Read each physical drive once, keyed by serial (the record ``device``)."""
    return {serial: read_drive(group[0]) for serial, group in _unique(drives).items()}


__all__ = [
    "BTRFS_IOC_FS_INFO", "BenchDrive", "COMPOSITE", "DRIVES_SOURCE", "NOT_PRESENT", "NO_HWMON", "UnresolvedDrive",
    "btrfs_fsid", "drive_devices", "make_dev", "read_drive", "read_drives", "resolve_bench_drive",
    "resolve_bench_drives", "split_dev",
]
