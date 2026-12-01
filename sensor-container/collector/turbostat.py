"""Collect turbostat summary rows.

Runs::

    turbostat --quiet --Summary --interval <n> --show Busy%,Bzy_MHz,PkgTmp,PkgWatt

and parses its tab-separated output: a header line naming the columns, then
one summary row per interval. turbostat may print the header again; a line
with no numeric field that names a known column replaces the column map.

Each row becomes a ``turbostat`` record for device ``CPU_DEVICE``, stamped
with its arrival time. Its values are averages over the interval ending at
that time. A column turbostat did not print, or a value that is not a finite
number, goes in ``missing`` with a reason, so absent readings stay visible.

``TurbostatProcess`` reads stdout on its own thread and hands each row to
``on_row`` as it arrives, independent of the sample loop. It keeps the latest
row with its monotonic arrival time, so the loop can judge staleness without
the wall clock, and reports a start failure or exit through ``failure``
instead of raising.
"""

from __future__ import annotations

import collections
import math
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import IO, Any, NamedTuple

from .host import Sample
from .record import CPU_DEVICE, REQUIRED

TURBOSTAT_SOURCE = "turbostat"

# turbostat column -> reading name.
COLUMNS = {
    "Busy%": "busy_percent",
    "Bzy_MHz": "busy_mhz",
    "PkgTmp": "package_temperature_c",
    "PkgWatt": "package_power_w",
}
assert tuple(COLUMNS.values()) == REQUIRED[TURBOSTAT_SOURCE]

# Missing reasons.
COLUMN_ABSENT = "column absent"
NO_HEADER = "row before header"
SHORT_ROW = "field absent"

STDERR_LINES = 20

_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_INTEGER = re.compile(r"[+-]?\d+")


def turbostat_command(interval_seconds: float, *, line_buffered: bool = False) -> list[str]:
    """The turbostat command line. ``line_buffered`` prefixes ``stdbuf -oL``."""
    if not (isinstance(interval_seconds, (int, float)) and not isinstance(interval_seconds, bool)
            and math.isfinite(interval_seconds) and interval_seconds > 0):
        raise ValueError(f"interval_seconds must be a positive number: {interval_seconds!r}")
    command = ["turbostat", "--quiet", "--Summary", "--interval", f"{interval_seconds:g}",
               "--show", ",".join(COLUMNS)]
    return ["stdbuf", "-oL", *command] if line_buffered else command


def _number(token: str) -> int | float | None:
    if _INTEGER.fullmatch(token):
        return int(token)
    if _NUMBER.fullmatch(token):
        value = float(token)
        return value if math.isfinite(value) else None
    return None


class SummaryParser:
    """Turn turbostat summary output, line by line, into readings."""

    def __init__(self) -> None:
        self.columns: list[str] | None = None

    def feed(self, line: str) -> tuple[dict[str, int | float], dict[str, str]] | None:
        """Parse one line. Returns ``(readings, missing)`` for a row, or None
        for a header or blank line."""
        tokens = line.strip("\r\n").split("\t")
        tokens = [token.strip() for token in tokens]
        if not any(tokens):
            return None
        if (all(_number(token) is None for token in tokens)
                and any(token in COLUMNS for token in tokens)):
            self.columns = tokens
            return None
        readings: dict[str, int | float] = {}
        missing: dict[str, str] = {}
        if self.columns is None:
            for name in COLUMNS.values():
                missing[name] = NO_HEADER
            return readings, missing
        positions = {column: i for i, column in enumerate(self.columns)}
        for column, name in COLUMNS.items():
            index = positions.get(column)
            if index is None:
                missing[name] = COLUMN_ABSENT
            elif index >= len(tokens):
                missing[name] = SHORT_ROW
            else:
                value = _number(tokens[index])
                if value is None:
                    missing[name] = f"malformed value: {tokens[index][:40]!r}"
                else:
                    readings[name] = value
        return readings, missing


class TurbostatRow(NamedTuple):
    """A parsed row, its ``Sample`` stamped at arrival, and the arrival
    ``time.monotonic()`` used to judge staleness."""

    sample: Sample
    monotonic: float


class TurbostatProcess:
    """Run turbostat and deliver each summary row as it arrives.

    ``on_row(sample)`` runs on the reader thread. ``command``, ``popen``,
    ``clock`` and ``monotonic`` can be replaced in tests.
    """

    def __init__(
        self,
        interval_seconds: float,
        on_row: Callable[[Sample], Any] | None = None,
        *,
        line_buffered: bool = False,
        command: Sequence[str] | None = None,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.command = list(command) if command is not None else turbostat_command(
            interval_seconds, line_buffered=line_buffered)
        self._on_row = on_row
        self._popen = popen
        self._clock = clock
        self._monotonic = monotonic
        self._parser = SummaryParser()
        self._lock = threading.Lock()
        self._latest: TurbostatRow | None = None
        self._failure: str | None = None
        self._stderr: collections.deque[str] = collections.deque(maxlen=STDERR_LINES)
        self._process: subprocess.Popen | None = None
        self._threads: list[threading.Thread] = []
        self._stopping = False

    # --- state seen by the collector ------------------------------------------

    @property
    def latest(self) -> TurbostatRow | None:
        """The most recent row, or None before the first one."""
        with self._lock:
            return self._latest

    @property
    def failure(self) -> str | None:
        """None while turbostat runs; otherwise why it could not start or ended."""
        with self._lock:
            return self._failure

    @property
    def stderr_tail(self) -> list[str]:
        with self._lock:
            return list(self._stderr)

    # --- lifecycle ----------------------------------------------------------------

    def start(self) -> None:
        """Start turbostat. A start failure is reported through ``failure``."""
        if self._process is not None or self._failure is not None:
            raise RuntimeError("turbostat process already started")
        try:
            self._process = self._popen(
                self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                bufsize=1)
        except OSError as exc:
            self._set_failure(
                f"cannot start turbostat: {exc.strerror or type(exc).__name__}")
            return
        self._threads = [
            threading.Thread(target=self._read_stdout, args=(self._process.stdout,),
                             name="turbostat-stdout", daemon=True),
            threading.Thread(target=self._read_stderr, args=(self._process.stderr,),
                             name="turbostat-stderr", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Terminate turbostat, wait for it, and join the reader threads."""
        process = self._process
        self._stopping = True
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout)
        for thread in self._threads:
            thread.join(timeout)

    def __enter__(self) -> TurbostatProcess:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # --- reader threads -------------------------------------------------------

    def _set_failure(self, reason: str) -> None:
        with self._lock:
            if self._failure is None:
                self._failure = reason

    def handle_line(self, line: str) -> Sample | None:
        """Parse one stdout line and, for a row, stamp, store and deliver it."""
        parsed = self._parser.feed(line)
        if parsed is None:
            return None
        sample = Sample(parsed[0], parsed[1], self._clock())
        row = TurbostatRow(sample, self._monotonic())
        with self._lock:
            self._latest = row
        if self._on_row is not None:
            self._on_row(sample)
        return sample

    def _read_stdout(self, stream: IO[str]) -> None:
        try:
            for line in stream:
                self.handle_line(line)
        except Exception as exc:  # report, rather than lose, a reader crash
            self._set_failure(f"turbostat reader failed: {type(exc).__name__}: {exc}")
        finally:
            stream.close()
            code = self._process.wait() if self._process is not None else None
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(1.0)
            tail = "; ".join(self.stderr_tail[-3:])
            how = "stopped" if self._stopping else "exited"
            self._set_failure(f"turbostat {how} with code {code}" + (f": {tail}" if tail else ""))

    def _read_stderr(self, stream: IO[str]) -> None:
        try:
            for line in stream:
                line = line.strip()
                if line:
                    with self._lock:
                        self._stderr.append(line)
        finally:
            stream.close()


__all__ = [
    "CPU_DEVICE", "COLUMNS", "COLUMN_ABSENT", "NO_HEADER", "SHORT_ROW", "SummaryParser", "TURBOSTAT_SOURCE",
    "TurbostatProcess", "TurbostatRow", "turbostat_command",
]
