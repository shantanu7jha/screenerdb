"""Progress display: in-place bar on a terminal, periodic log lines otherwise.

The total is not fixed here -- the queue grows as company pages spawn follow-up
requests -- so `total` is writable and the bar re-scales as work is discovered.
"""
from __future__ import annotations

import logging
import shutil
import sys
import time
from datetime import timedelta

_active: "Progress | None" = None
FULL, EMPTY = "█", "░"


def hms(seconds: float) -> str:
    if seconds < 0 or seconds != seconds or seconds in (float("inf"),):
        return "--:--:--"
    return str(timedelta(seconds=int(seconds)))


class Progress:
    def __init__(self, label: str, total: int, *, mode: str = "auto",
                 stream=None, redraw: float = 0.2,
                 plain_step: float = 2.0, plain_min_gap: float = 30.0):
        self.label = label
        self.total = max(int(total), 0)
        self.stream = stream if stream is not None else sys.stdout
        self.done = 0
        self.extra: dict = {}
        self.started = time.monotonic()
        self._last_draw = 0.0
        self._next_pct = 0.0
        self._last_plain = 0.0
        self._redraw = redraw
        self._plain_step = plain_step
        self._plain_min_gap = plain_min_gap
        self._len = 0
        self._closed = False
        self._suffix_w = 0
        self._tty = self._is_tty()
        self.mode = ("bar" if self._tty else "plain") if mode == "auto" else mode
        self._unicode = self._tty and self._encodes(FULL)
        self._log = logging.getLogger("screenerdb.progress")

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "Progress":
        global _active
        if self.mode == "bar":
            _active = self
            self._draw(force=True)
        elif self.mode == "plain":
            self._log.info("%s: starting, %s queued", self.label, f"{self.total:,}")
        return self

    def set(self, done: int, **extra) -> None:
        self.done = done
        if extra:
            self.extra.update(extra)
        if self.mode == "bar":
            self._draw()
        elif self.mode == "plain":
            self._maybe_log()

    def advance(self, n: int = 1, **extra) -> None:
        self.set(self.done + n, **extra)

    def close(self) -> None:
        global _active
        if self._closed:
            return
        self._closed = True
        if self.mode == "bar":
            self._draw(force=True)
            self.stream.write("\n")
            self.stream.flush()
            if _active is self:
                _active = None
        elif self.mode == "plain":
            self._log.info("%s: %s/%s in %s%s", self.label, f"{self.done:,}",
                           f"{self.total:,}", hms(self._elapsed()), self._suffix())

    # -- internals ---------------------------------------------------------
    def _is_tty(self) -> bool:
        try:
            return bool(self.stream.isatty())
        except (AttributeError, ValueError):
            return False

    def _encodes(self, ch: str) -> bool:
        try:
            ch.encode(getattr(self.stream, "encoding", None) or "ascii")
            return True
        except (LookupError, UnicodeEncodeError):
            return False

    def _elapsed(self) -> float:
        return max(time.monotonic() - self.started, 1e-6)

    def _rate(self) -> float:
        return self.done / self._elapsed()

    def _pct(self) -> float:
        return (self.done / self.total * 100.0) if self.total else 0.0

    def _eta(self) -> float:
        r = self._rate()
        return (self.total - self.done) / r if r and self.done < self.total else 0.0

    def _suffix(self) -> str:
        if not self.extra:
            return ""
        s = "  " + "  ".join(f"{k} {v:,}" if isinstance(v, int) else f"{k} {v}"
                             for k, v in self.extra.items())
        self._suffix_w = max(self._suffix_w, len(s))
        return s.ljust(self._suffix_w)

    def _maybe_log(self) -> None:
        pct, now = self._pct(), time.monotonic()
        if (pct < self._next_pct and now - self._last_plain < self._plain_min_gap
                and self.done < self.total):
            return
        self._last_plain = now
        while self._next_pct <= pct:
            self._next_pct += self._plain_step
        self._log.info("%s: %5.1f%%  %s/%s  eta %s%s", self.label, pct,
                       f"{self.done:,}", f"{self.total:,}", hms(self._eta()),
                       self._suffix())

    def _draw(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_draw < self._redraw:
            return
        self._last_draw = now
        self._render(self._compose())

    def _compose(self) -> str:
        pct = self._pct()
        head = f"{self.label} "
        width = shutil.get_terminal_size((100, 24)).columns
        counts = f"{self.done:,}/{self.total:,}"
        tail = f" {pct:5.1f}%  {counts}  eta {hms(self._eta()):>8}{self._suffix()}"
        bar_w = max(0, min(width - len(head) - len(tail) - 3, 28))
        if bar_w < 4:
            return (head + tail).strip()[:width - 1]
        filled = int(round(bar_w * pct / 100.0))
        f, e = (FULL, EMPTY) if self._unicode else ("#", "-")
        return f"{head}[{f * filled}{e * (bar_w - filled)}]{tail}"[:width - 1]

    def _render(self, line: str) -> None:
        pad = " " * max(0, self._len - len(line))
        try:
            self.stream.write("\r" + line + pad + "\r" + line)
            self.stream.flush()
        except (ValueError, OSError):
            self.mode = "none"
            return
        self._len = len(line)

    def erase(self) -> None:
        if self.mode != "bar" or not self._len:
            return
        try:
            self.stream.write("\r" + " " * self._len + "\r")
            self.stream.flush()
        except (ValueError, OSError):
            pass

    def redraw(self) -> None:
        if self.mode == "bar" and not self._closed:
            self._len = 0
            self._render(self._compose())


class BarAwareHandler(logging.StreamHandler):
    """Keeps log records from being written into the middle of the bar."""

    def emit(self, record: logging.LogRecord) -> None:
        bar = _active
        if bar is not None:
            bar.erase()
        try:
            super().emit(record)
        finally:
            if bar is not None:
                bar.redraw()
