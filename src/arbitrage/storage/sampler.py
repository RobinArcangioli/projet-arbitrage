"""Samples the net spread at the reference size of every pair, even below the threshold, at
``storage.spread_sample_hz`` (specification section 6.6), on whole multiples of the period
(UTC wall clock): every pair of one sample shares the same ``sampled_at``.

A pair that cannot be evaluated at that instant is recorded with a NULL ``net_bps``. A pair
with a market that one of its exchanges does not list is not recorded at all (D21). Each
instant is sampled once, even when the event loop wakes the sampler slightly early.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal

from arbitrage.clock import NS_PER_S, Clock
from arbitrage.engine.detector import DetectionEngine
from arbitrage.logs import get_logger
from arbitrage.storage.writer import StorageWriter

_log = get_logger(__name__)


class SpreadSampler:
    def __init__(
        self,
        engine: DetectionEngine,
        writer: StorageWriter,
        clock: Clock,
        hz: Decimal,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._engine = engine
        self._writer = writer
        self._clock = clock
        self._period_ns = int(Decimal(NS_PER_S) / hz)
        self._sleep = sleep

    def sample(self, at_utc_ns: int) -> int:
        spreads = self._engine.net_spreads()
        self._writer.add_spread_samples(at_utc_ns, spreads)
        return len(spreads)

    async def run(self) -> None:
        last_at: int | None = None
        while True:
            now = self._clock.time_ns()
            at = (now // self._period_ns + 1) * self._period_ns
            if last_at is not None and at <= last_at:
                # Woken up just before the instant it sampled (timers fire up to the event
                # loop's clock resolution early): move on to the next instant.
                at = last_at + self._period_ns
            await self._sleep((at - now) / NS_PER_S)
            last_at = at
            try:
                self.sample(at)
            except Exception:
                _log.exception("spread_sampling_failed")
