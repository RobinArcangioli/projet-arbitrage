"""Risk manager of the execution link (milestone 2.3, D39): pauses and kill switch.

* **Kill switch** (``stop``): no new position until the owner's ``/resume``. Triggered by
  the owner's ``/stop``, a balance gap, a leg left unresolved, ``max_events`` legs left
  alone within ``window_h``, a burst of API errors, or a ledger failure. It survives a
  restart (``exec_events``).
* **Pause**: no new position until a time. A leg left alone (completed or undone) pauses
  for ``leg_alone_kill_switch.pause_min``; the daily loss limit pauses until the next UTC
  day.

Times are UTC nanoseconds. Pure: the execution engine persists and announces the changes.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from arbitrage.config import ExecutionSection

NS_PER_MIN = 60 * 10**9
NS_PER_H = 60 * NS_PER_MIN


def utc_day(at_ns: int) -> str:
    return datetime.fromtimestamp(at_ns / 1e9, tz=UTC).date().isoformat()


def next_utc_midnight_ns(at_ns: int) -> int:
    day = datetime.fromtimestamp(at_ns / 1e9, tz=UTC).date()
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
    return int(midnight.timestamp()) * 10**9


class Risk:
    def __init__(self, execution: ExecutionSection) -> None:
        leg_alone = execution.leg_alone_kill_switch
        api = execution.api_errors_kill_switch
        self._leg_alone_max = leg_alone.max_events
        self._leg_alone_window_ns = int(leg_alone.window_h * NS_PER_H)
        self._leg_alone_pause_ns = int(leg_alone.pause_min * NS_PER_MIN)
        self._api_max = api.max_errors
        self._api_window_ns = int(api.window_min * NS_PER_MIN)
        self._daily_limit = execution.daily_loss_limit_usdc
        self._leg_alone: deque[int] = deque()
        self._api_errors: deque[int] = deque()
        self._pnl_day: str | None = None
        self._pnl = Decimal(0)
        self.stop_reason: str | None = None
        self.paused_until_ns: int | None = None
        self.pause_reason: str | None = None

    # -- state ---------------------------------------------------------------------------

    def blocking_reason(self, now_ns: int) -> str | None:
        """Why no position may be opened now (None: trading allowed)."""
        if self.stop_reason is not None:
            return f"stopped: {self.stop_reason}"
        if self.paused_until_ns is not None:
            if now_ns < self.paused_until_ns:
                return f"paused: {self.pause_reason}"
            self.paused_until_ns = self.pause_reason = None
        return None

    def stop(self, reason: str) -> bool:
        """Engage the kill switch; False if it already was."""
        if self.stop_reason is not None:
            return False
        self.stop_reason = reason
        return True

    def resume(self) -> None:
        """The owner's ``/resume``: release the kill switch and any pause."""
        self.stop_reason = None
        self.paused_until_ns = self.pause_reason = None
        self._leg_alone.clear()
        self._api_errors.clear()

    def pause(self, until_ns: int, reason: str) -> None:
        if self.paused_until_ns is None or until_ns > self.paused_until_ns:
            self.paused_until_ns, self.pause_reason = until_ns, reason

    # -- events --------------------------------------------------------------------------

    def leg_alone(self, at_ns: int) -> bool:
        """A leg was left alone (then completed or undone): pause; True when this reaches
        the kill switch."""
        self._leg_alone.append(at_ns)
        _trim(self._leg_alone, at_ns - self._leg_alone_window_ns)
        if self._leg_alone_pause_ns:
            self.pause(at_ns + self._leg_alone_pause_ns, "leg left alone")
        return len(self._leg_alone) >= self._leg_alone_max

    def api_errors(self, count: int, at_ns: int) -> bool:
        """Orders rejected or unanswered; True when the burst reaches the kill switch."""
        self._api_errors.extend([at_ns] * count)
        _trim(self._api_errors, at_ns - self._api_window_ns)
        return len(self._api_errors) >= self._api_max

    def realised(self, pnl_usdc: Decimal, at_ns: int) -> bool:
        """Realised result of a position; True when the day's loss reaches the limit (the
        link then pauses until the next UTC day)."""
        day = utc_day(at_ns)
        if day != self._pnl_day:
            self._pnl_day, self._pnl = day, Decimal(0)
        self._pnl += pnl_usdc
        if -self._pnl >= self._daily_limit:
            self.pause(next_utc_midnight_ns(at_ns), "daily loss limit reached")
            return True
        return False

    def day_pnl(self, at_ns: int) -> Decimal:
        return self._pnl if self._pnl_day == utc_day(at_ns) else Decimal(0)


def _trim(times: deque[int], oldest_ns: int) -> None:
    while times and times[0] < oldest_ns:
        times.popleft()
