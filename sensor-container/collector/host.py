"""Best-effort host readings from procfs and sysfs.

Two sources come from here:

- ``host`` (device ``HOST_DEVICE``): ``package_throttle_count`` from
  ``cpu0/thermal_throttle``, RAM and swap from ``/proc/meminfo``, and PSI from
  ``/proc/pressure``.
- ``hwmon`` (one device per chip, keyed by its ``hwmonN`` directory): every
  ``temp*_input`` and ``fan*_input``, found generically. NVMe chips are
  included, so the drives source's required Composite temperature also
  appears here; that copy is intentional.

Every reader takes a ``root`` path (``/`` in the container) so it can run
against a fake tree. Readers return a ``Sample`` whose ``readings`` and
``missing`` go straight to ``SensorWriter.write``; a reading that cannot be
taken is put in ``missing`` with a reason, and never stops the others.
"""

from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from .record import HOST_DEVICE

HOST_SOURCE = "host"
HWMON_SOURCE = "hwmon"

THROTTLE_PATH = "sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count"
MEMINFO_PATH = "proc/meminfo"
PRESSURE_DIR = "proc/pressure"
HWMON_DIR = "sys/class/hwmon"

# Missing reasons.
NOT_PRESENT = "not present"
FIELD_ABSENT = "field absent"
LINE_ABSENT = "line absent"
CHIP_GONE = "chip not present"

# /proc/meminfo field -> reading name. Values are in kB, which is KiB.
MEMINFO_FIELDS = {
    "MemTotal": "mem_total_kib",
    "MemFree": "mem_free_kib",
    "MemAvailable": "mem_available_kib",
    "Buffers": "mem_buffers_kib",
    "Cached": "mem_cached_kib",
    "SwapTotal": "swap_total_kib",
    "SwapFree": "swap_free_kib",
    "SwapCached": "swap_cached_kib",
}

PSI_RESOURCES = ("cpu", "memory", "io")
PSI_KINDS = ("some", "full")
# PSI key -> reading suffix. avg* are percentages of wall time; total is
# cumulative stall time in microseconds.
PSI_FIELDS = {
    "avg10": "avg10_percent",
    "avg60": "avg60_percent",
    "avg300": "avg300_percent",
    "total": "total_us",
}

_HWMON_INPUT = re.compile(r"(temp|fan)(\d+)_input")
_HWMON_UNITS = {"temp": "c", "fan": "rpm"}
_HWMON_DIR_NUMBER = re.compile(r"hwmon(\d+)")


class Sample(NamedTuple):
    """One source/device read, in ``SensorWriter.write`` argument order.

    ``writer.write(source, device, *sample)`` writes it. ``at`` is the read
    time in epoch seconds.
    """

    readings: dict[str, int | float]
    missing: dict[str, str]
    at: float


class _Unavailable(Exception):
    """A value could not be read; the message is the missing reason."""


def _read_text(path: Path) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise _Unavailable(NOT_PRESENT) from None
    except OSError as exc:
        raise _Unavailable(f"unreadable: {exc.strerror or type(exc).__name__}") from None
    try:
        return data.decode("ascii")
    except UnicodeDecodeError:
        raise _Unavailable(f"malformed value: {data[:40]!r}") from None


def _malformed(text: str) -> _Unavailable:
    return _Unavailable(f"malformed value: {text.strip()[:40]!r}")


def _read_int(path: Path) -> int:
    text = _read_text(path)
    try:
        return int(text.strip())
    except ValueError:
        raise _malformed(text) from None


def _read_into(readings: dict, missing: dict, names, fn) -> None:
    """Fill ``names`` from ``fn() -> {name: value}``, or mark all missing."""
    try:
        values = fn()
    except _Unavailable as exc:
        for name in names:
            missing[name] = str(exc)
        return
    for name in names:
        value = values.get(name)
        if isinstance(value, str):
            missing[name] = value
        elif value is None:
            missing[name] = FIELD_ABSENT
        else:
            readings[name] = value


# --- host source -------------------------------------------------------------


def read_throttle(root: Path | str = "/") -> tuple[dict, dict]:
    """Return ``(readings, missing)`` for ``package_throttle_count``."""
    readings: dict = {}
    missing: dict = {}
    try:
        readings["package_throttle_count"] = _read_int(Path(root) / THROTTLE_PATH)
    except _Unavailable as exc:
        missing["package_throttle_count"] = str(exc)
    return readings, missing


def _parse_meminfo(text: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        name = MEMINFO_FIELDS.get(key.strip())
        if not sep or name is None:
            continue
        parts = rest.split()
        if len(parts) == 2 and parts[1] == "kB" and parts[0].isdigit():
            values[name] = int(parts[0])
        else:
            values[name] = str(_malformed(rest))
    return values


def read_meminfo(root: Path | str = "/") -> tuple[dict, dict]:
    """Return ``(readings, missing)`` for the RAM and swap fields in KiB."""
    readings: dict = {}
    missing: dict = {}
    path = Path(root) / MEMINFO_PATH
    _read_into(readings, missing, MEMINFO_FIELDS.values(),
               lambda: _parse_meminfo(_read_text(path)))
    return readings, missing


def _psi_name(resource: str, kind: str, key: str) -> str:
    return f"psi_{resource}_{kind}_{PSI_FIELDS[key]}"


def _parse_pressure(resource: str, text: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for line in text.splitlines():
        kind, _, rest = line.strip().partition(" ")
        if kind not in PSI_KINDS:
            continue
        pairs = dict(item.partition("=")[::2] for item in rest.split())
        for key in PSI_FIELDS:
            name = _psi_name(resource, kind, key)
            raw = pairs.get(key)
            if raw is None:
                values[name] = FIELD_ABSENT
                continue
            try:
                value = int(raw) if key == "total" else float(raw)
            except ValueError:
                values[name] = str(_malformed(raw))
                continue
            values[name] = value if math.isfinite(value) else str(_malformed(raw))
    for kind in PSI_KINDS:
        for key in PSI_FIELDS:
            values.setdefault(_psi_name(resource, kind, key), LINE_ABSENT)
    return values


def read_pressure(root: Path | str = "/") -> tuple[dict, dict]:
    """Return ``(readings, missing)`` for cpu, memory and io PSI.

    Every resource, kind and field is listed, so an absent ``full`` line
    (older kernels report none for cpu) is explicit in ``missing``.
    """
    readings: dict = {}
    missing: dict = {}
    for resource in PSI_RESOURCES:
        path = Path(root) / PRESSURE_DIR / resource
        names = [_psi_name(resource, kind, key) for kind in PSI_KINDS for key in PSI_FIELDS]
        _read_into(readings, missing, names,
                   lambda path=path, resource=resource:
                   _parse_pressure(resource, _read_text(path)))
    return readings, missing


def read_host(root: Path | str = "/") -> Sample:
    """Read the whole ``host`` source for device ``HOST_DEVICE``."""
    at = time.time()
    readings: dict = {}
    missing: dict = {}
    for reader in (read_throttle, read_meminfo, read_pressure):
        part_readings, part_missing = reader(root)
        readings.update(part_readings)
        missing.update(part_missing)
    return Sample(readings, missing, at)


# --- hwmon source ------------------------------------------------------------


@dataclass(frozen=True)
class HwmonChip:
    """A hwmon chip found at startup.

    ``key`` is the ``hwmonN`` directory name and is the record ``device``.
    ``inputs`` maps reading names (``temp1_c``, ``fan2_rpm``) to input files.
    """

    key: str
    path: Path
    name: str | None
    device_path: str | None
    inputs: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str | None] = field(default_factory=dict)

    def identity(self) -> dict[str, Any]:
        """The ``meta`` devices entry for this chip."""
        identity: dict[str, Any] = {"kind": "hwmon", "name": self.name,
                                    "labels": dict(self.labels)}
        if self.device_path is not None:
            identity["device_path"] = self.device_path
        return identity


def _natural(name: str) -> tuple:
    return tuple(int(part) if part.isdigit() else part
                 for part in re.split(r"(\d+)", name))


def _optional_text(path: Path) -> str | None:
    try:
        return _read_text(path).strip() or None
    except _Unavailable:
        return None


def _device_path(root: Path, chip: Path) -> str | None:
    link = chip / "device"
    if not link.exists():
        return None
    target = Path(os.path.realpath(link))
    try:
        relative = target.relative_to(Path(os.path.realpath(root)))
    except ValueError:
        return target.as_posix()
    return "/" + relative.as_posix()


def discover_hwmon(root: Path | str = "/") -> list[HwmonChip]:
    """Find every chip under ``/sys/class/hwmon`` and its temp/fan inputs.

    A missing ``name`` or label is recorded as ``None``. Returns an empty
    list when the hwmon class is absent.
    """
    root = Path(root)
    base = root / HWMON_DIR
    try:
        entries = sorted(base.iterdir(), key=lambda p: _natural(p.name))
    except OSError:
        return []
    chips = []
    for chip in entries:
        if not _HWMON_DIR_NUMBER.fullmatch(chip.name) or not chip.is_dir():
            continue
        found = []
        try:
            for entry in chip.iterdir():
                match = _HWMON_INPUT.fullmatch(entry.name)
                if match:
                    found.append((match.group(1), int(match.group(2)), entry.name))
        except OSError:
            continue
        inputs: dict[str, str] = {}
        labels: dict[str, str | None] = {}
        for kind, number, filename in sorted(found):
            reading = f"{kind}{number}_{_HWMON_UNITS[kind]}"
            inputs[reading] = filename
            labels[reading] = _optional_text(chip / f"{kind}{number}_label")
        chips.append(HwmonChip(
            key=chip.name,
            path=chip,
            name=_optional_text(chip / "name"),
            device_path=_device_path(root, chip),
            inputs=inputs,
            labels=labels,
        ))
    return chips


def read_hwmon_chip(chip: HwmonChip) -> Sample:
    """Read every input found at discovery. Temperatures are in °C."""
    at = time.time()
    readings: dict = {}
    missing: dict = {}
    if not chip.path.is_dir():
        return Sample({}, {name: CHIP_GONE for name in chip.inputs}, at)
    for name, filename in chip.inputs.items():
        try:
            raw = _read_int(chip.path / filename)
        except _Unavailable as exc:
            missing[name] = str(exc)
            continue
        # temp*_input is millidegrees Celsius; fan*_input is RPM.
        readings[name] = raw / 1000 if name.startswith("temp") else raw
    return Sample(readings, missing, at)


def read_hwmon(chips: list[HwmonChip]) -> dict[str, Sample]:
    """Read each discovered chip, keyed by its record ``device``."""
    return {chip.key: read_hwmon_chip(chip) for chip in chips}


def hwmon_devices(chips: list[HwmonChip]) -> dict[str, dict[str, Any]]:
    """The ``meta`` devices entries for the discovered chips."""
    return {chip.key: chip.identity() for chip in chips}


__all__ = [
    "HOST_DEVICE", "HOST_SOURCE", "HWMON_SOURCE", "HwmonChip", "Sample",
    "discover_hwmon", "hwmon_devices", "read_host", "read_hwmon", "read_hwmon_chip",
    "read_meminfo", "read_pressure", "read_throttle",
]
