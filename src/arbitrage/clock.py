"""Time sources.

All components read time through a ``Clock`` so that tests and the replay tool can drive
time deterministically. Two time bases are kept side by side:

* ``monotonic_ns`` — for ages and durations (never jumps backwards);
* ``time_ns`` — UTC wall-clock time since the Unix epoch, for timestamps that are stored
  or compared with exchange timestamps.
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def monotonic_ns(self) -> int:
        """Monotonic time in nanoseconds (arbitrary origin)."""
        ...

    def time_ns(self) -> int:
        """UTC wall-clock time in nanoseconds since the Unix epoch."""
        ...


class SystemClock:
    """Clock backed by the operating system."""

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()

    def time_ns(self) -> int:
        return time.time_ns()


class ManualClock:
    """Clock advanced explicitly; used by tests and by the replay tool."""

    def __init__(self, *, start_monotonic_ns: int = 0, start_time_ns: int = 0) -> None:
        self._mono = start_monotonic_ns
        self._wall = start_time_ns

    def monotonic_ns(self) -> int:
        return self._mono

    def time_ns(self) -> int:
        return self._wall

    def advance_ms(self, ms: float) -> None:
        delta = int(ms * 1_000_000)
        if delta < 0:
            raise ValueError("a clock cannot go backwards")
        self._mono += delta
        self._wall += delta


NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000
