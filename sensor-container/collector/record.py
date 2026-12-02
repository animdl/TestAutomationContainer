"""Write the uncompressed ``sensors.jsonl`` file.

Line 1 is the ``meta`` header. Each later line is one sample record for one
source and one device:

    {"seq": 1, "at": "2026-11-28T12:00:00.123456Z", "source": "gpu",
     "device": "GPU-…", "readings": {"temperature_c": 41, …},
     "missing": {"power_limit_w": "NVMLError_NotSupported"}}

Every line has ``seq``, ``at`` and ``source``; the header's source is ``meta``.
``seq`` counts lines from 0 (the header). ``at`` is ISO-8601 UTC with a ``Z``
suffix and microseconds, and is the time of the record's own source (turbostat
row arrival, or the read time of everything else). A reading's unit follows
from its name's suffix (``UNIT_SUFFIXES``). ``readings`` holds only finite
numbers, so a zero is a real zero; a reading that could not be taken goes in
``missing`` with a non-empty reason instead.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import SENSOR_COLLECTOR_VERSION

SENSOR_FILE = "sensors.jsonl"
META_SOURCE = "meta"

# Record ``device`` values for whole-system sources. GPU records use the GPU
# UUID and drive records the NVMe serial, as in results.json system.hardware.
CPU_DEVICE = "cpu"
HOST_DEVICE = "host"

AMBIENT_NOT_PROVIDED = "not provided"

UNIT_SUFFIXES = {
    "_c": "degrees Celsius",
    "_percent": "percent",
    "_mhz": "MHz",
    "_w": "watts",
    "_bytes": "bytes",
    "_kib": "KiB",
    "_rpm": "RPM",
    "_us": "microseconds",
    "_count": "count",
    "_bitmask": "raw integer bitmask",
}

INTERVAL_AVERAGE = "interval_average"
READ_TIME = "read_time"

# Required readings block readiness and count toward the miss limit.
REQUIRED = {
    "turbostat": ("busy_percent", "busy_mhz", "package_temperature_c", "package_power_w"),
    "gpu": (
        "temperature_c",
        "utilization_percent",
        "graphics_clock_mhz",
        "memory_clock_mhz",
        "power_w",
        "memory_used_bytes",
        "memory_total_bytes",
    ),
    "drives": ("composite_temperature_c",),
    "host": (),
    "hwmon": (),
}

SOURCES = {
    "turbostat": {
        "device": f"{CPU_DEVICE!r} (whole package summary row)",
        "timing": INTERVAL_AVERAGE,
        "timing_note": (
            "Values are averages over the interval ending at `at`, which is when the "
            "summary row arrived. The interval starts at the `at` of the previous "
            "turbostat record that has readings. A record with empty `readings` is a "
            "stale marker stamped at the collector tick and does not start an interval."
        ),
        "best_effort": [],
    },
    "gpu": {
        "device": "GPU UUID",
        "timing": READ_TIME,
        "timing_note": (
            "Values are read at `at`. utilization_percent is an NVML driver-window "
            "average (about 1/6 to 1 second, depending on the product) reported at "
            "poll time."
        ),
        "best_effort": ["memory_reserved_bytes", "power_limit_w", "clock_event_reasons_bitmask"],
    },
    "drives": {
        "device": "NVMe serial",
        "timing": READ_TIME,
        "timing_note": "Composite temperature (controller hwmon temp1) read at `at`.",
        "best_effort": [],
    },
    "host": {
        "device": f"{HOST_DEVICE!r}",
        "timing": READ_TIME,
        "timing_note": "Values are read at `at`.",
        "best_effort": ["package_throttle_count", "mem_*_kib", "swap_*_kib", "psi_*"],
    },
    "hwmon": {
        "device": "hwmon chip, described in meta devices",
        "timing": READ_TIME,
        "timing_note": "Values are read at `at`.",
        "best_effort": ["temp*_c", "fan*_rpm"],
    },
}

# Identity keys follow results.json system.hardware naming.
DEVICE_IDENTITY_KEYS = {
    "cpu": "cpu_model",
    "gpu": "uuid",
    "nvme": "serial",
    "hwmon": "name",
}


def format_time(value: float | datetime | None = None) -> str:
    """Format epoch seconds or an aware datetime as ISO-8601 UTC with Z and microseconds."""
    if value is None:
        value = time.time()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("timestamp datetime must be timezone-aware")
        moment = value.astimezone(timezone.utc)
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        moment = datetime.fromtimestamp(value, timezone.utc)
    else:
        raise ValueError(f"invalid timestamp: {value!r}")
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def reading_unit(name: str) -> str | None:
    for suffix in sorted(UNIT_SUFFIXES, key=len, reverse=True):
        if name.endswith(suffix) and len(name) > len(suffix):
            return UNIT_SUFFIXES[suffix]
    return None


def _is_number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _check_name(name: Any, where: str) -> None:
    if not isinstance(name, str) or reading_unit(name) is None:
        raise ValueError(f"{where}: reading name {name!r} has no known unit suffix")


def _check_readings(readings: Mapping[str, Any], missing: Mapping[str, Any], where: str) -> None:
    for name, value in readings.items():
        _check_name(name, where)
        if not _is_number(value):
            raise ValueError(f"{where}: reading {name!r} is not a finite number: {value!r}")
    for name, reason in missing.items():
        _check_name(name, where)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{where}: missing reading {name!r} needs a non-empty reason")
    both = readings.keys() & missing.keys()
    if both:
        raise ValueError(f"{where}: readings and missing both contain {sorted(both)}")


def _check_devices(devices: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    checked = {}
    for key, identity in devices.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"device key must be a non-empty string: {key!r}")
        kind = identity.get("kind")
        if kind not in DEVICE_IDENTITY_KEYS:
            raise ValueError(f"device {key!r} has unknown kind {kind!r}")
        if DEVICE_IDENTITY_KEYS[kind] not in identity:
            raise ValueError(f"{kind} device {key!r} lacks {DEVICE_IDENTITY_KEYS[kind]!r}")
        checked[key] = dict(identity)
    return checked


def _dumps(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def build_meta(
    *,
    interval_seconds: float,
    devices: Mapping[str, Mapping[str, Any]],
    ambient_c: float | None = None,
    bench_paths: Iterable[str] = (),
    at: float | datetime | None = None,
) -> dict[str, Any]:
    """Build the header line. Raises ValueError for invalid inputs."""
    if not _is_number(interval_seconds) or interval_seconds <= 0:
        raise ValueError(f"interval_seconds must be a positive number: {interval_seconds!r}")
    if ambient_c is None:
        ambient = {"readings": {}, "missing": {"temperature_c": AMBIENT_NOT_PROVIDED}}
    elif _is_number(ambient_c):
        ambient = {"readings": {"temperature_c": ambient_c}, "missing": {}}
    else:
        raise ValueError(f"ambient_c must be a finite number or None: {ambient_c!r}")
    paths = list(bench_paths)
    if not all(isinstance(path, str) and path for path in paths):
        raise ValueError(f"bench_paths must be non-empty strings: {paths!r}")
    return {
        "seq": 0,
        "at": format_time(at),
        "source": META_SOURCE,
        "sensor_collector_version": SENSOR_COLLECTOR_VERSION,
        "interval_seconds": interval_seconds,
        "time_format": "ISO-8601 UTC, Z suffix, microseconds; each record keeps its own source's time",
        "units": dict(UNIT_SUFFIXES),
        "required": {source: list(names) for source, names in REQUIRED.items()},
        "interval_average_sources": [
            name for name, source in SOURCES.items() if source["timing"] == INTERVAL_AVERAGE
        ],
        "sources": {name: dict(source) for name, source in SOURCES.items()},
        "ambient": ambient,
        "bench_paths": paths,
        "devices": _check_devices(devices),
    }


class SensorWriter:
    """Append flushed JSONL lines to a new sensors.jsonl.

    The file is opened in exclusive-create mode, so an existing file is never
    touched. ``write`` is thread-safe so turbostat rows can be written as they
    arrive, independent of the sample loop.
    """

    def __init__(
        self,
        path: Path | str,
        *,
        interval_seconds: float,
        devices: Mapping[str, Mapping[str, Any]],
        ambient_c: float | None = None,
        bench_paths: Iterable[str] = (),
        at: float | datetime | None = None,
    ) -> None:
        self.path = Path(path)
        # Validate before creating the file, so bad input leaves nothing behind.
        line = _dumps(build_meta(interval_seconds=interval_seconds, devices=devices,
                                 ambient_c=ambient_c, bench_paths=bench_paths, at=at))
        self._lock = threading.Lock()
        self._handle = self.path.open("x", encoding="utf-8", newline="\n")
        self._seq = 0
        try:
            self._emit(line)
        except BaseException:
            self._handle.close()
            raise

    def _emit(self, line: str) -> None:
        self._handle.write(line + "\n")
        self._handle.flush()

    @property
    def closed(self) -> bool:
        return self._handle.closed

    def write(
        self,
        source: str,
        device: str,
        readings: Mapping[str, Any],
        missing: Mapping[str, str] | None = None,
        at: float | datetime | None = None,
    ) -> int:
        """Write one record and return its seq.

        Every required reading of ``source`` must appear in ``readings`` or in
        ``missing``. ``at`` is the source's own time (epoch seconds or an aware
        datetime); it defaults to now.
        """
        missing = missing or {}
        where = f"{source} record for {device!r}"
        if source not in SOURCES:
            raise ValueError(f"unknown sensor source: {source!r}")
        if not isinstance(device, str) or not device:
            raise ValueError(f"{source} record needs a non-empty device string: {device!r}")
        _check_readings(readings, missing, where)
        unaccounted = [name for name in REQUIRED[source]
                       if name not in readings and name not in missing]
        if unaccounted:
            raise ValueError(f"{where}: required readings neither read nor missing: {unaccounted}")
        stamp = format_time(at)
        with self._lock:
            if self._handle.closed:
                raise ValueError(f"sensor writer is closed: {self.path}")
            seq = self._seq + 1
            self._emit(_dumps({
                "seq": seq,
                "at": stamp,
                "source": source,
                "device": device,
                "readings": dict(readings),
                "missing": dict(missing),
            }))
            self._seq = seq
        return seq

    def close(self) -> None:
        with self._lock:
            if not self._handle.closed:
                self._handle.flush()
                self._handle.close()

    def __enter__(self) -> SensorWriter:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
