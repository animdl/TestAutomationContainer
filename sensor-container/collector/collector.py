"""The ``collect-sensors`` command: sampling loop, readiness and miss limit.

Startup resolves every ``--bench`` path to its NVMe drive, initializes NVML
and enumerates GPUs, and discovers hwmon chips. A bench path that does not
resolve, or NVML without a GPU, can never become ready, so the collector
exits ``EXIT_STARTUP`` with the reason on stderr before creating
``sensors.jsonl``. Otherwise it writes the ``meta`` header and starts
turbostat, whose rows are written as ``turbostat`` records the moment they
arrive, independent of the loop.

The loop ticks once per interval on the monotonic clock. Each tick reads
the polled sources (``host``, ``hwmon``, ``drives``, ``gpu``) and writes one
record per device, each stamped by its own reader. It then judges turbostat:
its readings count as missing when the latest row is older than
``STALE_AFTER_INTERVALS`` intervals (by monotonic time), or when that row
lacked the field. A stale tick also writes a ``turbostat`` record stamped at
the tick, with empty ``readings`` and every required field missing with
reason ``STALE``. Jittered arrival (no row in one tick, two in the next) is
not stale.

The first tick with every required reading, a fresh complete turbostat row,
at least one GPU and a drive for every bench path prints one flushed ``ready``
JSON line on stdout (``ready_payload``). If no tick qualifies within the
startup timeout, the collector exits ``EXIT_STARTUP``.

After ``ready``, each required reading of each device has a consecutive-miss
count, reset when the reading returns. When one reaches the miss limit the
collector exits ``EXIT_MISS_LIMIT`` with the reading and its last reason on
stderr. Misses before ``ready`` don't count. Isolated misses and best-effort
gaps stay in the file as ``missing`` entries. A dead turbostat is not special-
cased: its readings go stale every tick and the miss limit stops the run.

SIGTERM and SIGINT only set a flag, so a record being written is finished.
The loop then stops, turbostat is terminated and waited for, the writer is
flushed and closed, and the collector exits 0 with ``stopped by signal`` on
stderr. The handlers are installed explicitly because the collector is PID 1
in its container, where the kernel ignores signals that have no handler.
"""

from __future__ import annotations

import argparse
import json
import math
import signal
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from .drives import (DRIVES_SOURCE, BenchDrive, btrfs_fsid, drive_devices, read_drives,
                     resolve_bench_drives)
from .gpu import (GPU_SOURCE, NvmlUnavailable, discover_gpus, gpu_devices, init_nvml,
                  read_gpus, shutdown_nvml)
from .host import (HOST_SOURCE, HWMON_SOURCE, Sample, _read_text, _Unavailable,
                   discover_hwmon, hwmon_devices, read_host, read_hwmon)
from .record import CPU_DEVICE, HOST_DEVICE, REQUIRED, SENSOR_FILE, SensorWriter, format_time
from .turbostat import TURBOSTAT_SOURCE, TurbostatProcess

DEFAULT_INTERVAL = 1.0
DEFAULT_MISS_LIMIT = 5
DEFAULT_STARTUP_TIMEOUT = 30.0

STALE_AFTER_INTERVALS = 1.5

# Missing reasons set by the loop.
STALE = "no row within 1.5 intervals"
NO_ROW_YET = "no row yet"
NOT_READ = "not read"

READY_EVENT = "ready"
STOPPED_BY_SIGNAL = "stopped by signal"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_STARTUP = 3
EXIT_MISS_LIMIT = 4

CPUINFO_PATH = "proc/cpuinfo"

# Longest sleep between checks of the stop flag.
_SLEEP_SLICE = 0.1
# Missing readings named in a startup-timeout diagnostic.
_DIAGNOSTIC_ITEMS = 8

MissKey = tuple[str, str, str]  # (source, device, reading)


class StopRequest:
    """A flag set by the signal handlers and polled by the loop.

    It takes no lock, so setting it from a handler cannot deadlock against
    the interrupted main thread.
    """

    def __init__(self) -> None:
        self.requested = False
        self.signal: int | None = None

    def set(self, signum: int | None = None) -> None:
        self.signal = signum
        self.requested = True


def install_signal_handlers(stop: StopRequest) -> dict[int, Any]:
    """Make SIGTERM and SIGINT set ``stop``. Returns the previous handlers."""
    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, lambda number, frame: stop.set(number))
    return previous


def restore_signal_handlers(previous: Mapping[int, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


@dataclass(frozen=True)
class PolledSource:
    """A source read once per tick.

    ``read()`` returns ``{device: Sample}``. ``expected`` lists the devices
    whose ``REQUIRED`` readings count toward readiness and the miss limit;
    an expected device absent from ``read()`` is recorded with every
    required reading missing as ``NOT_READ``.
    """

    name: str
    read: Callable[[], Mapping[str, Sample]]
    expected: tuple[str, ...] = ()


def ready_payload(bench_drives: Iterable[BenchDrive], gpus: Iterable[Mapping[str, Any]],
                  at: str) -> dict[str, Any]:
    """The ``ready`` line: one entry per ``--bench`` path, in order, and the GPUs."""
    return {
        "event": READY_EVENT,
        "at": at,
        "bench_drives": [drive.as_dict() for drive in bench_drives],
        "gpus": [dict(identity) for identity in gpus],
    }


class Collector:
    """Run the sample loop until a signal, the startup timeout or the miss limit.

    ``turbostat`` needs ``start()``, ``stop()``, ``latest`` (a
    ``TurbostatRow`` or None) and ``failure``; its rows must already be
    wired to ``writer``. The collector owns both and stops turbostat, then
    closes the writer, on every exit. ``clock``, ``monotonic`` and ``sleep``
    can be replaced in tests.
    """

    def __init__(
        self,
        *,
        writer: SensorWriter,
        turbostat: Any,
        sources: Sequence[PolledSource],
        bench_paths: Sequence[str],
        bench_drives: Sequence[BenchDrive],
        gpus: Sequence[Mapping[str, Any]],
        interval: float = DEFAULT_INTERVAL,
        miss_limit: int = DEFAULT_MISS_LIMIT,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
        stop: StopRequest | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = time.sleep,
    ) -> None:
        self.writer = writer
        self.turbostat = turbostat
        self.sources = list(sources)
        self.bench_paths = list(bench_paths)
        self.bench_drives = list(bench_drives)
        self.gpus = [dict(identity) for identity in gpus]
        self.interval = interval
        self.miss_limit = miss_limit
        self.startup_timeout = startup_timeout
        self.stop = stop if stop is not None else StopRequest()
        self._stdout = stdout if stdout is not None else sys.stdout
        self._stderr = stderr if stderr is not None else sys.stderr
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._turbostat_started: float | None = None
        self.ready = False
        self.ticks = 0
        self.misses: dict[MissKey, int] = {}

    # --- readiness preconditions that no tick can fix -----------------------------

    def structural_problems(self) -> list[str]:
        """Why this collector can never become ready, if anything."""
        problems = []
        if not self.bench_paths:
            problems.append("no bench path given")
        resolved = {drive.bench_path for drive in self.bench_drives}
        for path in self.bench_paths:
            if path not in resolved:
                problems.append(f"bench path {path} has no resolved drive")
        if not self.gpus:
            problems.append("no GPU enumerated")
        return problems

    # --- one tick -------------------------------------------------------------------

    def _turbostat_missing(self) -> dict[str, str]:
        names = REQUIRED[TURBOSTAT_SOURCE]
        latest = self.turbostat.latest
        reference = latest.monotonic if latest is not None else self._turbostat_started
        if self._monotonic() - reference > STALE_AFTER_INTERVALS * self.interval:
            missing = {name: STALE for name in names}
            self.writer.write(TURBOSTAT_SOURCE, CPU_DEVICE, {}, missing, at=self._clock())
            return missing
        if latest is None:
            return {name: NO_ROW_YET for name in names}
        sample = latest.sample
        return {name: sample.missing.get(name, NOT_READ)
                for name in names if name not in sample.readings}

    def tick(self) -> dict[MissKey, str]:
        """Read and write every polled source, judge turbostat, and return
        the required readings missing at this tick with their reasons."""
        self.ticks += 1
        missing: dict[MissKey, str] = {}
        for source in self.sources:
            samples = dict(source.read())
            required = REQUIRED[source.name]
            for device in source.expected:
                if device not in samples:
                    samples[device] = Sample({}, {name: NOT_READ for name in required},
                                             self._clock())
            for device, sample in samples.items():
                self.writer.write(source.name, device, *sample)
            for device in source.expected:
                sample = samples[device]
                for name in required:
                    if name not in sample.readings:
                        missing[(source.name, device, name)] = sample.missing.get(name, NOT_READ)
        for name, reason in self._turbostat_missing().items():
            missing[(TURBOSTAT_SOURCE, CPU_DEVICE, name)] = reason
        return missing

    def count_misses(self, missing: Mapping[MissKey, str]) -> list[MissKey]:
        """Update the consecutive-miss counts; return the readings at the limit."""
        for key in [key for key in self.misses if key not in missing]:
            del self.misses[key]
        for key in missing:
            self.misses[key] = self.misses.get(key, 0) + 1
        return sorted(key for key, count in self.misses.items() if count >= self.miss_limit)

    # --- output -----------------------------------------------------------------

    def _announce_ready(self) -> None:
        payload = ready_payload(self.bench_drives, self.gpus, format_time(self._clock()))
        self._stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._stdout.flush()
        self.ready = True

    def _turbostat_note(self) -> str:
        failure = self.turbostat.failure
        if failure is None:
            return ""
        return f"; turbostat: {failure}"

    def _timeout_message(self, missing: Mapping[MissKey, str]) -> str:
        parts = list(self.structural_problems())
        items = [f"{source}/{device}/{name} ({reason})"
                 for (source, device, name), reason in sorted(missing.items())]
        if len(items) > _DIAGNOSTIC_ITEMS:
            items = items[:_DIAGNOSTIC_ITEMS] + [f"and {len(items) - _DIAGNOSTIC_ITEMS} more"]
        if items:
            parts.append("last tick missing " + ", ".join(items))
        return (f"startup failed: not ready within {self.startup_timeout:g} s: "
                + "; ".join(parts or ["the first complete tick came after the deadline"]) + self._turbostat_note())

    def _limit_message(self, breaches: Sequence[MissKey], missing: Mapping[MissKey, str]) -> str:
        items = [f"{source}/{device}/{name} missing for {self.misses[(source, device, name)]} "
                 f"consecutive samples (last: {missing[(source, device, name)]})"
                 for source, device, name in breaches]
        return "miss limit reached: " + "; ".join(items) + self._turbostat_note()

    # --- loop -------------------------------------------------------------------

    def _wait_until(self, deadline: float) -> None:
        while not self.stop.requested:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return
            self._sleep(min(remaining, _SLEEP_SLICE))

    def _next_tick(self, previous: float) -> float:
        following = previous + self.interval
        behind = self._monotonic() - following
        if behind > 0:
            # A slow tick skips the ticks it overran instead of bursting.
            following += math.ceil(behind / self.interval) * self.interval
        return following

    def run(self) -> int:
        """Collect until stopped. Returns the process exit code."""
        message: str | None = None
        code = EXIT_FAILED
        try:
            if self.stop.requested:
                code, message = EXIT_OK, STOPPED_BY_SIGNAL
                return code
            deadline = self._monotonic() + self.startup_timeout
            self.turbostat.start()
            self._turbostat_started = self._monotonic()
            next_tick = self._turbostat_started
            while True:
                if self.stop.requested:
                    code, message = EXIT_OK, STOPPED_BY_SIGNAL
                    break
                tick_started = self._monotonic()
                missing = self.tick()
                # A signal that arrived while reading wins over this tick's verdict.
                if self.stop.requested:
                    code, message = EXIT_OK, STOPPED_BY_SIGNAL
                    break
                if not self.ready:
                    # Only a tick that started by the deadline can announce ready.
                    if (tick_started <= deadline and not missing
                            and not self.structural_problems()):
                        self._announce_ready()
                    elif self._monotonic() >= deadline:
                        code, message = EXIT_STARTUP, self._timeout_message(missing)
                        break
                else:
                    breaches = self.count_misses(missing)
                    if breaches:
                        code, message = EXIT_MISS_LIMIT, self._limit_message(breaches, missing)
                        break
                next_tick = self._next_tick(next_tick)
                self._wait_until(next_tick)
        finally:
            try:
                self.turbostat.stop()
            finally:
                self.writer.close()
                if message is not None:
                    print(message, file=self._stderr, flush=True)
        return code


# --- command line -------------------------------------------------------------------


def cpu_model(root: Path | str = "/") -> str | None:
    """``model name`` from ``/proc/cpuinfo``, as results.json ``system.hardware``."""
    try:
        text = _read_text(Path(root) / CPUINFO_PATH)
    except _Unavailable:
        return None
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == "model name":
            return value.strip() or None
    return None


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number: {text!r}")
    return value


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1: {text!r}")
    return value


def _finite_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be finite: {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="collect-sensors",
        description="Write 1 Hz whole-system sensor readings to sensors.jsonl and print "
                    "one 'ready' JSON line on stdout once every required reading works.")
    parser.add_argument("--output-dir", required=True, type=Path,
                        help=f"existing run directory; {SENSOR_FILE} is created in it and "
                             "must not exist yet")
    parser.add_argument("--bench", action="append", required=True, metavar="PATH",
                        help="benchmark host path, mounted at the same path in the container "
                             "(repeat for each path)")
    parser.add_argument("--ambient-c", type=_finite_float, default=None,
                        help="ambient temperature in degrees Celsius (default: not provided)")
    parser.add_argument("--interval", type=_positive_float, default=DEFAULT_INTERVAL,
                        help=f"seconds between samples (default {DEFAULT_INTERVAL:g})")
    parser.add_argument("--miss-limit", type=_positive_int, default=DEFAULT_MISS_LIMIT,
                        help="consecutive samples a required reading may be missing after "
                             f"ready before the collector stops (default {DEFAULT_MISS_LIMIT})")
    parser.add_argument("--startup-timeout", type=_positive_float,
                        default=DEFAULT_STARTUP_TIMEOUT,
                        help="seconds to wait for every required reading before failing "
                             f"(default {DEFAULT_STARTUP_TIMEOUT:g})")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    duplicates = sorted({path for path in args.bench if args.bench.count(path) > 1})
    if duplicates:
        parser.error(f"--bench given more than once for {', '.join(duplicates)}")
    return args


def _merge_devices(*parts: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    devices: dict[str, dict[str, Any]] = {}
    for part in parts:
        overlap = devices.keys() & part.keys()
        if overlap:
            raise ValueError(f"device keys collide: {sorted(overlap)}")
        devices.update({key: dict(value) for key, value in part.items()})
    return devices


def main(
    argv: Sequence[str] | None = None,
    *,
    root: Path | str = "/",
    nvml: Any = None,
    turbostat_factory: Callable[..., Any] = TurbostatProcess,
    stat: Callable[[str], Any] | None = None,
    btrfs: Callable[[str], str | None] = btrfs_fsid,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stop: StopRequest | None = None,
    install_signals: bool = True,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Any] = time.sleep,
) -> int:
    """Run ``collect-sensors``. The keyword arguments replace the real system in tests."""
    args = parse_args(argv)
    stderr = stderr if stderr is not None else sys.stderr
    stop = stop if stop is not None else StopRequest()
    # Handlers go in first, so a signal during setup is not lost.
    previous = install_signal_handlers(stop) if install_signals else {}
    nvml_module = None
    try:
        resolve_kwargs: dict[str, Any] = {"root": root, "btrfs": btrfs}
        if stat is not None:
            resolve_kwargs["stat"] = stat
        bench_drives, unresolved = resolve_bench_drives(args.bench, **resolve_kwargs)
        problems = [f"bench path {path} unresolved: {reason}" for path, reason in unresolved.items()]
        gpus = []
        try:
            nvml_module = init_nvml(nvml)
            gpus, unavailable = discover_gpus(nvml_module)
        except NvmlUnavailable as exc:
            problems.append(f"no GPU: {exc}")
        else:
            if not gpus:
                detail = ", ".join(f"index {index}: {reason}"
                                   for index, reason in sorted(unavailable.items()))
                problems.append("no GPU enumerated" + (f" ({detail})" if detail else ""))
        if problems:
            print("startup failed: " + "; ".join(problems), file=stderr, flush=True)
            return EXIT_STARTUP
        if stop.requested:
            print(STOPPED_BY_SIGNAL, file=stderr, flush=True)
            return EXIT_OK

        chips = discover_hwmon(root)
        cpu = {CPU_DEVICE: {"kind": "cpu", "cpu_model": cpu_model(root)}}
        try:
            devices = _merge_devices(cpu, gpu_devices(gpus), drive_devices(bench_drives),
                                     hwmon_devices(chips))
            path = args.output_dir / SENSOR_FILE
            writer = SensorWriter(path, interval_seconds=args.interval, devices=devices,
                                  ambient_c=args.ambient_c, bench_paths=args.bench, at=clock())
        except FileExistsError:
            print(f"startup failed: {path} already exists", file=stderr, flush=True)
            return EXIT_STARTUP
        except (OSError, ValueError) as exc:
            reason = getattr(exc, "strerror", None) or str(exc)
            print(f"startup failed: cannot create {SENSOR_FILE} in {args.output_dir}: {reason}",
                  file=stderr, flush=True)
            return EXIT_STARTUP

        try:
            turbostat = turbostat_factory(
                args.interval,
                lambda sample: writer.write(TURBOSTAT_SOURCE, CPU_DEVICE, *sample))
        except BaseException:
            writer.close()
            raise
        sources = [
            PolledSource(HOST_SOURCE, lambda: {HOST_DEVICE: read_host(root)}),
            PolledSource(HWMON_SOURCE, lambda: read_hwmon(chips)),
            PolledSource(DRIVES_SOURCE, lambda: read_drives(bench_drives),
                         tuple(drive_devices(bench_drives))),
            PolledSource(GPU_SOURCE, lambda: read_gpus(nvml_module, gpus),
                         tuple(gpu.uuid for gpu in gpus)),
        ]
        collector = Collector(
            writer=writer, turbostat=turbostat, sources=sources, bench_paths=args.bench,
            bench_drives=bench_drives, gpus=[gpu.identity() for gpu in gpus],
            interval=args.interval, miss_limit=args.miss_limit,
            startup_timeout=args.startup_timeout, stop=stop, stdout=stdout, stderr=stderr,
            clock=clock, monotonic=monotonic, sleep=sleep)
        try:
            return collector.run()
        except Exception as exc:
            print(f"collector failed: {type(exc).__name__}: {exc}", file=stderr, flush=True)
            return EXIT_FAILED
    finally:
        if nvml_module is not None:
            shutdown_nvml(nvml_module)
        restore_signal_handlers(previous)


__all__ = [
    "Collector", "DEFAULT_INTERVAL", "DEFAULT_MISS_LIMIT", "DEFAULT_STARTUP_TIMEOUT",
    "EXIT_FAILED", "EXIT_MISS_LIMIT", "EXIT_OK", "EXIT_STARTUP", "NOT_READ", "NO_ROW_YET",
    "PolledSource", "READY_EVENT", "STALE", "STALE_AFTER_INTERVALS", "STOPPED_BY_SIGNAL",
    "StopRequest", "build_parser", "cpu_model", "install_signal_handlers", "main", "parse_args",
    "ready_payload", "restore_signal_handlers",
]
