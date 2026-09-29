"""Redraw a short progress panel on a terminal."""

import shutil
import sys
import time
from typing import TextIO


class Progress:
    """Three-line status panel. Quiet when stderr is not a terminal."""

    def __init__(self, stream: TextIO | None = None, enabled: bool | None = None) -> None:
        self.stream = stream if stream is not None else sys.stderr
        if enabled is None:
            isatty = getattr(self.stream, "isatty", None)
            enabled = bool(isatty()) if callable(isatty) else False
        self.enabled = enabled
        self._drawn = 0
        self._started = time.monotonic()

    def update(self, title: str, done: int, total: int, detail: str = "") -> None:
        if not self.enabled:
            return
        width = self._width()
        bar_width = max(10, min(32, width - 24))
        if total <= 0:
            bar = "." * bar_width
            count = ""
        else:
            filled = min(bar_width, max(0, round(bar_width * done / total)))
            bar = "#" * filled + "." * (bar_width - filled)
            count = f" {done}/{total}"
        elapsed = _clock(time.monotonic() - self._started)
        lines = [
            _fit(f"motorID  {title}", width),
            _fit(f"[{bar}]{count}  {elapsed}", width),
            _fit(detail, width),
        ]
        if self._drawn:
            self.stream.write(f"\x1b[{self._drawn}A")
        for line in lines:
            self.stream.write("\x1b[2K" + line + "\n")
        self._drawn = len(lines)
        self.stream.flush()

    def close(self) -> None:
        if self.enabled and self._drawn:
            self.stream.write("\n")
            self.stream.flush()
            self._drawn = 0

    def _width(self) -> int:
        if self.stream in (sys.stderr, sys.stdout):
            return max(40, shutil.get_terminal_size(fallback=(80, 24)).columns)
        return 80


def _clock(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _fit(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "…"
