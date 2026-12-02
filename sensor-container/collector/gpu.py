"""Per-GPU readings through NVML.

One ``gpu`` record per GPU per sample, keyed by the GPU UUID as in
results.json ``system.hardware``.

Required readings: ``temperature_c`` (GPU core), ``utilization_percent``,
``graphics_clock_mhz``, ``memory_clock_mhz``, ``power_w`` (board power),
``memory_used_bytes`` and ``memory_total_bytes`` (NVML v2 memory info, so
used matches nvidia-smi). Best-effort readings: ``memory_reserved_bytes``
(driver-reserved VRAM), ``power_limit_w`` (enforced limit) and
``clock_event_reasons_bitmask``, the raw
NVML clock-event (throttle) reasons kept as an unsigned integer; decoding it is
Phase 3.

Each NVML call is made separately, so one failing call leaves the other
readings usable. A failure is put in ``missing`` with the NVML error class
name (``NVMLError_NotSupported``) as the reason.

``nvidia-ml-py`` exists only in the sensor image. ``init_nvml`` imports
``pynvml`` itself, or takes a module, so this file imports without it and
fixture tests pass a fake module. Every other function takes the module
returned by ``init_nvml``.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .host import Sample

GPU_SOURCE = "gpu"

TEMPERATURE = "temperature_c"
UTILIZATION = "utilization_percent"
GRAPHICS_CLOCK = "graphics_clock_mhz"
MEMORY_CLOCK = "memory_clock_mhz"
POWER = "power_w"
MEMORY_USED = "memory_used_bytes"
MEMORY_TOTAL = "memory_total_bytes"
MEMORY_RESERVED = "memory_reserved_bytes"
POWER_LIMIT = "power_limit_w"
CLOCK_EVENT_REASONS = "clock_event_reasons_bitmask"

# Missing reasons that are not NVML errors.
NOT_IN_BINDINGS = "not in NVML bindings"

# Newer nvidia-ml-py names first; the "throttle" names are the deprecated
# spellings of the same NVML call.
_CLOCK_EVENT_FUNCTIONS = (
    "nvmlDeviceGetCurrentClocksEventReasons",
    "nvmlDeviceGetCurrentClocksThrottleReasons",
)


class NvmlUnavailable(Exception):
    """NVML could not be loaded, initialized or enumerated; the message says why."""


def nvml_error_name(exc: BaseException) -> str:
    """The NVML error class name, e.g. ``NVMLError_NotSupported``.

    pynvml raises a subclass per known return code. An unknown code raises
    the base ``NVMLError``, so its numeric value is added.
    """
    name = type(exc).__name__
    value = getattr(exc, "value", None)
    if name == "NVMLError" and value is not None:
        return f"{name}({value})"
    return name


def init_nvml(nvml: Any = None) -> Any:
    """Initialize NVML and return the module to pass to the other functions.

    Imports ``pynvml`` when ``nvml`` is None. Raises ``NvmlUnavailable`` if
    the bindings are absent or ``nvmlInit`` fails (no driver, no GPU access).
    """
    if nvml is None:
        try:
            import pynvml as nvml
        except ImportError as exc:
            raise NvmlUnavailable(f"nvidia-ml-py not installed: {exc}") from None
    try:
        nvml.nvmlInit()
    except nvml.NVMLError as exc:
        raise NvmlUnavailable(f"nvmlInit failed: {nvml_error_name(exc)}") from None
    return nvml


def shutdown_nvml(nvml: Any) -> None:
    """Release NVML. Errors are ignored, since this runs on exit."""
    try:
        nvml.nvmlShutdown()
    except nvml.NVMLError:
        pass


@dataclass(frozen=True)
class Gpu:
    """A GPU enumerated at startup. ``uuid`` is the record ``device``."""

    index: int
    uuid: str
    name: str | None
    handle: Any

    def identity(self) -> dict[str, Any]:
        """The ``meta`` devices entry for this GPU."""
        return {"kind": "gpu", "uuid": self.uuid, "name": self.name, "index": self.index}


def _text(value: Any) -> str:
    # Older nvidia-ml-py returned bytes for strings.
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value).strip()


def discover_gpus(nvml: Any) -> tuple[list[Gpu], dict[int, str]]:
    """Enumerate GPUs. Returns ``(gpus, unavailable)``.

    ``gpus`` is in NVML index order. ``unavailable`` maps the index of each
    GPU whose handle or UUID could not be read to the NVML error name; such a
    GPU has no record key and is left out. A GPU whose name cannot be read
    keeps ``name`` None. Raises ``NvmlUnavailable`` if the count fails.
    """
    try:
        count = nvml.nvmlDeviceGetCount()
    except nvml.NVMLError as exc:
        raise NvmlUnavailable(f"nvmlDeviceGetCount failed: {nvml_error_name(exc)}") from None
    gpus: list[Gpu] = []
    unavailable: dict[int, str] = {}
    for index in range(count):
        try:
            handle = nvml.nvmlDeviceGetHandleByIndex(index)
            uuid = _text(nvml.nvmlDeviceGetUUID(handle))
        except nvml.NVMLError as exc:
            unavailable[index] = nvml_error_name(exc)
            continue
        if not uuid:
            unavailable[index] = "empty UUID"
            continue
        try:
            name = _text(nvml.nvmlDeviceGetName(handle)) or None
        except nvml.NVMLError:
            name = None
        gpus.append(Gpu(index=index, uuid=uuid, name=name, handle=handle))
    return gpus, unavailable


def gpu_devices(gpus: Iterable[Gpu]) -> dict[str, dict[str, Any]]:
    """The ``meta`` devices entries, keyed by GPU UUID."""
    return {gpu.uuid: gpu.identity() for gpu in gpus}


def _is_number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _is_bitmask(value: Any) -> bool:
    # An unsigned 64-bit integer, kept exactly; a float would lose bits.
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**64


def _read_into(readings: dict, missing: dict, nvml: Any, names: tuple[str, ...],
               fn: Callable[[], tuple], valid: Callable[[Any], bool] = _is_number) -> None:
    """Fill ``names`` from one NVML call, or mark them all missing."""
    try:
        values = fn()
    except nvml.NVMLError as exc:
        reason = nvml_error_name(exc)
        for name in names:
            missing[name] = reason
        return
    for name, value in zip(names, values):
        if valid(value):
            readings[name] = value
        else:
            missing[name] = f"malformed value: {str(value)[:40]!r}"


def _clock_event_function(nvml: Any) -> Callable[[Any], int] | None:
    for function in _CLOCK_EVENT_FUNCTIONS:
        call = getattr(nvml, function, None)
        if call is not None:
            return call
    return None


def read_gpu(nvml: Any, gpu: Gpu) -> Sample:
    """Read one GPU.

    Units: °C, percent, MHz, watts (NVML reports milliwatts) and bytes.
    ``utilization_percent`` is NVML's GPU utilization over its driver
    sample window. ``power_w`` is ``nvmlDeviceGetPowerUsage``.
    """
    at = time.time()
    h = gpu.handle
    readings: dict = {}
    missing: dict = {}
    _read_into(readings, missing, nvml, (TEMPERATURE,),
               lambda: (nvml.nvmlDeviceGetTemperature(h, nvml.NVML_TEMPERATURE_GPU),))
    _read_into(readings, missing, nvml, (UTILIZATION,),
               lambda: (nvml.nvmlDeviceGetUtilizationRates(h).gpu,))
    _read_into(readings, missing, nvml, (GRAPHICS_CLOCK,),
               lambda: (nvml.nvmlDeviceGetClockInfo(h, nvml.NVML_CLOCK_GRAPHICS),))
    _read_into(readings, missing, nvml, (MEMORY_CLOCK,),
               lambda: (nvml.nvmlDeviceGetClockInfo(h, nvml.NVML_CLOCK_MEM),))
    _read_into(readings, missing, nvml, (POWER,),
               lambda: (_milliwatts(nvml.nvmlDeviceGetPowerUsage(h)),))

    _read_memory(nvml, h, readings, missing)

    # Best-effort.
    _read_into(readings, missing, nvml, (POWER_LIMIT,),
               lambda: (_milliwatts(nvml.nvmlDeviceGetEnforcedPowerLimit(h)),))
    reasons = _clock_event_function(nvml)
    if reasons is None:
        missing[CLOCK_EVENT_REASONS] = NOT_IN_BINDINGS
    else:
        _read_into(readings, missing, nvml, (CLOCK_EVENT_REASONS,),
                   lambda: (reasons(h),), valid=_is_bitmask)
    return Sample(readings, missing, at)


def _read_memory(nvml: Any, h: Any, readings: dict, missing: dict) -> None:
    """Fill used, total and reserved VRAM in bytes.

    NVML's v1 memory info counts driver-reserved memory as used, so its
    ``used`` exceeds nvidia-smi's by the reservation (about 430 MiB on an
    RTX 4080). The v2 struct reports ``reserved`` separately and ``used``
    as nvidia-smi does. If the bindings or the driver lack v2, v1 values are
    recorded and ``memory_reserved_bytes`` is missing with the reason, so a
    v1 ``used`` is recognisable in the file.
    """
    version = getattr(nvml, "nvmlMemory_v2", None)
    if version is None:
        fallback = f"{NOT_IN_BINDINGS} (v2 memory info); used includes reserved"
    else:
        try:
            info = nvml.nvmlDeviceGetMemoryInfo(h, version=version)
        except nvml.NVMLError as exc:
            fallback = f"v2 memory info failed: {nvml_error_name(exc)}; used includes reserved"
        else:
            _read_into(readings, missing, nvml, (MEMORY_USED, MEMORY_TOTAL, MEMORY_RESERVED),
                       lambda: (info.used, info.total, info.reserved))
            return

    def v1() -> tuple:
        info = nvml.nvmlDeviceGetMemoryInfo(h)
        return info.used, info.total
    _read_into(readings, missing, nvml, (MEMORY_USED, MEMORY_TOTAL), v1)
    missing[MEMORY_RESERVED] = fallback


def _milliwatts(value: Any) -> Any:
    return value / 1000 if _is_number(value) else value


def read_gpus(nvml: Any, gpus: Iterable[Gpu]) -> dict[str, Sample]:
    """Read each GPU, keyed by its UUID (the record ``device``)."""
    return {gpu.uuid: read_gpu(nvml, gpu) for gpu in gpus}


__all__ = [
    "CLOCK_EVENT_REASONS", "GPU_SOURCE", "Gpu", "MEMORY_CLOCK", "MEMORY_RESERVED", "MEMORY_TOTAL",
    "MEMORY_USED",
    "NOT_IN_BINDINGS", "NvmlUnavailable", "POWER", "POWER_LIMIT", "TEMPERATURE", "UTILIZATION",
    "GRAPHICS_CLOCK", "discover_gpus", "gpu_devices", "init_nvml", "nvml_error_name", "read_gpu",
    "read_gpus", "shutdown_nvml",
]
