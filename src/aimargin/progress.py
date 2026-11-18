"""Progress bars with ETA for every long-running step (no extra dependencies).

On a terminal the bar is redrawn in place on stderr, and log lines are printed above it (the
logging handler clears the bar, writes the record, then redraws). When stderr is not a terminal
(a log file, CI), a plain progress line is written every ``AIM_PROGRESS_EVERY`` seconds (default
30) and at the end, so long runs still show how far along they are. ``AIM_PROGRESS=0`` turns
progress output off.

ETA uses only the items that did real work: items marked ``instant`` (calls already collected,
for example) count toward the bar but not toward the rate.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from typing import Any, TextIO, TypeVar

T = TypeVar("T")

_LOCK = threading.RLock()
_ACTIVE: list[Progress] = []


def enabled() -> bool:
    return os.environ.get("AIM_PROGRESS", "1").strip().lower() not in ("0", "false", "no", "off")


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds != seconds or seconds == float("inf"):
        return "--:--"
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


class Progress:
    """A progress bar for ``total`` items. Use as a context manager, call ``advance``."""

    def __init__(self, total: int | None, label: str, unit: str = "", stream: TextIO | None = None,
                 interactive: bool | None = None, log_every_s: float | None = None) -> None:
        self.total = total
        self.label = label
        self.unit = unit
        self.stream = stream if stream is not None else sys.stderr
        is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.interactive = is_tty if interactive is None else interactive
        if log_every_s is None:
            log_every_s = float(os.environ.get("AIM_PROGRESS_EVERY", "30"))
        self.log_every_s = log_every_s
        self.on = enabled()
        self.done = 0
        self.timed = 0
        self.status: dict[str, Any] = {}
        self.started = time.monotonic()
        self.first_timed: float | None = None
        self.last_draw = 0.0
        self.last_log = self.started
        self.closed = False
        self.drawn = False
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None

    # ------------------------------------------------------------------ API
    def __enter__(self) -> Progress:
        if self.on:
            with _LOCK:
                _ACTIVE.append(self)
            self._draw(force=True)
            # Redraw every second even when nothing finishes (slow hosts, retries), so the
            # elapsed time keeps moving and a waiting run does not look frozen.
            self._ticker = threading.Thread(target=self._tick, name=f"progress:{self.label}", daemon=True)
            self._ticker.start()
        return self

    def _tick(self) -> None:
        while not self._stop.wait(1.0):
            with _LOCK:
                if self.closed:
                    return
                if self.interactive:
                    # With nested bars only the innermost (last opened) one owns the line.
                    if _ACTIVE and _ACTIVE[-1] is self:
                        self._draw(force=True)
                else:
                    self._draw()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def advance(self, n: int = 1, instant: bool = False, **status: Any) -> None:
        with _LOCK:
            now = time.monotonic()
            if not instant:
                if self.first_timed is None:
                    # The rate is measured from the start, minus time spent on instant items (~0).
                    self.first_timed = self.started
                self.timed += n
            self.done += n
            self.status.update(status)
            self._draw(now=now)

    def update(self, **status: Any) -> None:
        with _LOCK:
            self.status.update(status)
            self._draw()

    def set_label(self, label: str) -> None:
        with _LOCK:
            self.label = label
            self._draw(force=True)

    def close(self) -> None:
        if self.closed:
            return
        self._stop.set()
        with _LOCK:
            self.closed = True
            if not self.on:
                return
            if self.interactive:
                self._write("\r\033[2K" + self.render() + "\n")
            else:
                self._write(self.render() + "\n")
            if self in _ACTIVE:
                _ACTIVE.remove(self)

    # ------------------------------------------------------------- rendering
    def eta_s(self) -> float | None:
        if self.total is None or self.timed == 0 or self.first_timed is None:
            return None
        remaining = self.total - self.done
        if remaining <= 0:
            return 0.0
        rate = self.timed / max(time.monotonic() - self.first_timed, 1e-9)
        return remaining / rate if rate > 0 else None

    def render(self, width: int | None = None) -> str:
        elapsed = time.monotonic() - self.started
        unit = f" {self.unit}" if self.unit else ""
        parts: list[str] = []
        keys = list(self.status)
        for i in range(len(keys)):
            value = self.status[keys[i]]
            if value not in (None, 0, ""):
                parts.append(f"{keys[i]}={_fmt(value)}")
        status = "  ".join(parts)
        if self.total:
            frac = min(1.0, self.done / self.total)
            eta = "done" if self.done >= self.total else f"ETA {format_duration(self.eta_s())}"
            counts = f"{self.done}/{self.total}{unit} {frac * 100:3.0f}%"
            tail = f" {counts}  {format_duration(elapsed)} elapsed  {eta}" + (f"  {status}" if status else "")
            cols = width or shutil.get_terminal_size((100, 20)).columns
            bar_w = max(10, min(40, cols - len(self.label) - len(tail) - 4))
            filled = int(round(frac * bar_w))
            return f"{self.label} [{'#' * filled}{'.' * (bar_w - filled)}]{tail}"[: max(cols - 1, 40)]
        tail = f" {self.done}{unit}  {format_duration(elapsed)} elapsed" + (f"  {status}" if status else "")
        return f"{self.label}{tail}"

    def _draw(self, force: bool = False, now: float | None = None) -> None:
        if not self.on or self.closed:
            return
        now = time.monotonic() if now is None else now
        if self.interactive:
            if force or now - self.last_draw >= 0.1:
                self.last_draw = now
                self._write("\r\033[2K" + self.render())
                self.drawn = True
        elif force and self.done == 0:
            self._write(self.render() + "\n")
            self.last_log = now
        elif now - self.last_log >= self.log_every_s:
            self.last_log = now
            self._write(self.render() + "\n")

    def _clear(self) -> None:
        if self.on and self.interactive and not self.closed:
            self._write("\r\033[2K")

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (ValueError, OSError):  # stream closed at interpreter exit
            pass


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4f}" if abs(value) < 1 else f"{value:.2f}"
    return str(value)


def track(items: Iterable[T], label: str, total: int | None = None, unit: str = "") -> Iterator[T]:
    """Iterate with a progress bar: ``for x in track(rows, "parse"): ...``."""
    if total is None:
        try:
            total = len(items)  # type: ignore[arg-type]
        except TypeError:
            total = None
    with Progress(total, label, unit) as bar:
        for item in items:
            yield item
            bar.advance()


class Steps:
    """An outer bar over named pipeline steps: ``with Steps(["parse", ...], "refresh") as s: s.start("parse")``."""

    def __init__(self, names: list[str], label: str) -> None:
        self.names = names
        self.bar = Progress(len(names), label, "steps")
        self.current: str | None = None

    def __enter__(self) -> Steps:
        self.bar.__enter__()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.current is not None and exc[0] is None:
            self.bar.advance(step=f"{self.current} done")
        self.bar.close()

    def start(self, name: str) -> None:
        if self.current is not None:
            self.bar.advance(step=f"{self.current} done")
        self.current = name
        self.bar.update(step=name)


class ProgressAwareHandler(logging.Handler):
    """Wraps a stream handler so log records print above any live progress bar."""

    def __init__(self, inner: logging.Handler) -> None:
        super().__init__(inner.level)
        self.inner = inner

    def setFormatter(self, fmt: logging.Formatter | None) -> None:  # noqa: N802 (logging API)
        self.inner.setFormatter(fmt)

    def emit(self, record: logging.LogRecord) -> None:
        with _LOCK:
            live: list[Progress] = []
            for i in range(len(_ACTIVE)):
                if _ACTIVE[i].interactive:
                    live.append(_ACTIVE[i])
            for bar in live:
                bar._clear()
            self.inner.emit(record)
            for bar in live:
                bar._draw(force=True)


def install_logging_hook(root: logging.Logger | None = None) -> None:
    """Route the root logger's stream handlers through ``ProgressAwareHandler`` (idempotent)."""
    root = root or logging.getLogger()
    handlers = list(root.handlers)
    for i in range(len(handlers)):
        handler = handlers[i]
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, ProgressAwareHandler):
            root.handlers[i] = ProgressAwareHandler(handler)
