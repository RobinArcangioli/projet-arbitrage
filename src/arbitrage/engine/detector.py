"""Event-driven detection engine (specification sections 5.3 and 6.4).

Every ordered pair of enabled exchanges is tracked for every symbol (buy on A, sell on B,
both directions). When a book changes, only the pairs that involve that book are
evaluated again. ``tick`` runs periodically to account for time: books that became stale
without any update, persistence reached, grace periods expired.

The engine runs inside the connectors' callbacks: it never raises. A failure is logged and
counted, and the pair is treated as not evaluable.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from arbitrage.clock import Clock
from arbitrage.config import DetectionSection
from arbitrage.engine.evaluate import PairEvaluator, SizeSettings, evaluate_pair
from arbitrage.engine.lifecycle import OpportunityTracker, TrackerState
from arbitrage.engine.sink import OpportunitySink
from arbitrage.engine.types import (
    OpportunityClosed,
    OpportunityDiscarded,
    OpportunityEvent,
    OpportunityKey,
    OpportunityOpened,
    PairEvaluation,
    Unavailable,
)
from arbitrage.fees import FeeProvider
from arbitrage.logs import get_logger
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.orderbook.store import BookStore

_log = get_logger(__name__)

# How often time-based transitions are checked. Recorded instants do not depend on it
# (see lifecycle.py); it only delays the open/close events by up to this much.
TICK_INTERVAL_S = 0.05


@dataclass(slots=True)
class _Pair:
    key: OpportunityKey
    tracker: OpportunityTracker
    last: PairEvaluation | None = None  # latest evaluation, None if not evaluable
    unavailable: Unavailable | None = field(default=Unavailable.BOOK_INVALID)


class DetectionEngine:
    def __init__(
        self,
        *,
        store: BookStore,
        markets: MarketRegistry,
        fees: FeeProvider,
        settings: DetectionSection,
        exchanges: Sequence[str],
        symbols: Sequence[str],
        clock: Clock,
        sink: OpportunitySink,
        metrics: Metrics | None = None,
        evaluate: PairEvaluator = evaluate_pair,
    ) -> None:
        self._store = store
        self._evaluate_pair = evaluate
        self._markets = markets
        self._fees = fees
        self._clock = clock
        self._sink = sink
        self._metrics = metrics
        self._sizes = SizeSettings(
            reference_trade_size_usdc=settings.reference_trade_size_usdc,
            max_trade_size_usdc=settings.max_trade_size_usdc,
            rebalancing_cost_bps=settings.rebalancing_cost_bps,
        )
        self._pairs: list[_Pair] = []
        self._by_book: dict[tuple[str, str], list[_Pair]] = {}
        for symbol in symbols:
            for buy in exchanges:
                for sell in exchanges:
                    if buy == sell:
                        continue
                    key = OpportunityKey(symbol=symbol, buy_exchange=buy, sell_exchange=sell)
                    pair = _Pair(
                        key=key,
                        tracker=OpportunityTracker(
                            key,
                            threshold_bps=settings.min_net_profit_bps,
                            min_net_profit_usdc=settings.min_net_profit_usdc,
                            reference_size_usdc=settings.reference_trade_size_usdc,
                            min_persistence_ms=settings.min_persistence_ms,
                            close_grace_ms=settings.close_grace_ms,
                        ),
                    )
                    self._pairs.append(pair)
                    self._by_book.setdefault((buy, symbol), []).append(pair)
                    self._by_book.setdefault((sell, symbol), []).append(pair)
        self._stopped = False

    @property
    def pairs(self) -> Sequence[OpportunityKey]:
        return [pair.key for pair in self._pairs]

    def evaluation(self, key: OpportunityKey) -> PairEvaluation | Unavailable | None:
        """Latest evaluation of ``key`` (``Unavailable`` reason when not evaluable)."""
        for pair in self._by_book.get((key.buy_exchange, key.symbol), ()):
            if pair.key == key:
                return pair.last if pair.last is not None else pair.unavailable
        return None

    def net_spreads(self) -> list[tuple[OpportunityKey, Decimal | None]]:
        """Current net spread at the reference size of every pair (None: not evaluable).

        Pairs with a market that one of their exchanges does not list are left out: they
        can never be evaluated (docs/DECISIONS.md D21).
        """
        not_listed = {(e.exchange, e.symbol) for e in self._store if e.not_listed}
        return [
            (pair.key, pair.last.net_bps if pair.last is not None else None)
            for pair in self._pairs
            if (pair.key.buy_exchange, pair.key.symbol) not in not_listed
            and (pair.key.sell_exchange, pair.key.symbol) not in not_listed
        ]

    def state(self, key: OpportunityKey) -> TrackerState | None:
        for pair in self._by_book.get((key.buy_exchange, key.symbol), ()):
            if pair.key == key:
                return pair.tracker.state
        return None

    # -- events --------------------------------------------------------------------------

    def on_book_changed(self, exchange: str, symbol: str) -> None:
        """A book was updated or invalidated: evaluate the pairs that involve it."""
        pairs = self._by_book.get((exchange, symbol))
        if self._stopped or not pairs:
            return
        started_ns = time.perf_counter_ns()
        now_mono_ns, now_utc_ns = self._clock.monotonic_ns(), self._clock.time_ns()
        for pair in pairs:
            self._update(pair, now_mono_ns, now_utc_ns)
        if self._metrics is not None:
            self._metrics.observe_engine_update((time.perf_counter_ns() - started_ns) / 1e9)

    def tick(self) -> None:
        """Time-based transitions; called every ``TICK_INTERVAL_S``."""
        if self._stopped:
            return
        now_mono_ns, now_utc_ns = self._clock.monotonic_ns(), self._clock.time_ns()
        for pair in self._pairs:
            try:
                if pair.last is not None and not self._books_valid(pair.key, now_mono_ns):
                    self._set(pair, None, Unavailable.BOOK_INVALID)
                    self._emit(pair.tracker.observe(None, now_mono_ns, now_utc_ns))
                self._emit(pair.tracker.tick(now_mono_ns, now_utc_ns))
            except Exception:
                self._failed(pair)
        if self._metrics is not None:
            self._metrics.set_open_opportunities(
                sum(1 for p in self._pairs if p.tracker.state is TrackerState.OPEN)
            )

    def shutdown(self) -> None:
        """Close the opportunities in progress (reason ``shutdown``); ignore later events."""
        if self._stopped:
            return
        now_mono_ns, now_utc_ns = self._clock.monotonic_ns(), self._clock.time_ns()
        for pair in self._pairs:
            try:
                self._emit(pair.tracker.shutdown(now_mono_ns, now_utc_ns))
            except Exception:
                self._failed(pair)
        self._stopped = True

    async def run(self, interval_s: float = TICK_INTERVAL_S) -> None:
        """Call ``tick`` every ``interval_s`` until cancelled."""
        while True:
            await asyncio.sleep(interval_s)
            self.tick()

    # -- internals -----------------------------------------------------------------------

    def _update(self, pair: _Pair, now_mono_ns: int, now_utc_ns: int) -> None:
        try:
            result = self._evaluate(pair.key, now_mono_ns, now_utc_ns)
            if isinstance(result, PairEvaluation):
                self._set(pair, result, None)
            else:
                self._set(pair, None, result)
            self._emit(pair.tracker.observe(pair.last, now_mono_ns, now_utc_ns))
        except Exception:
            self._failed(pair)

    def _evaluate(
        self, key: OpportunityKey, now_mono_ns: int, now_utc_ns: int
    ) -> PairEvaluation | Unavailable:
        store = self._store
        buy_entry = store.get(key.buy_exchange, key.symbol)
        sell_entry = store.get(key.sell_exchange, key.symbol)
        if (
            buy_entry is None
            or sell_entry is None
            or buy_entry.book is None
            or sell_entry.book is None
            or not store.is_valid(buy_entry, now_mono_ns)
            or not store.is_valid(sell_entry, now_mono_ns)
        ):
            return Unavailable.BOOK_INVALID
        buy_spec = self._markets.get(key.buy_exchange, key.symbol)
        sell_spec = self._markets.get(key.sell_exchange, key.symbol)
        if buy_spec is None or sell_spec is None:
            return Unavailable.NO_MARKET
        try:
            buy_fee = self._fees.taker_fee(key.buy_exchange, key.symbol)
            sell_fee = self._fees.taker_fee(key.sell_exchange, key.symbol)
        except KeyError:
            return Unavailable.NO_FEES
        return self._evaluate_pair(
            buy_book=buy_entry.book,
            sell_book=sell_entry.book,
            buy_spec=buy_spec,
            sell_spec=sell_spec,
            buy_fee_rate=buy_fee,
            sell_fee_rate=sell_fee,
            sizes=self._sizes,
            now_mono_ns=now_mono_ns,
            now_utc_ns=now_utc_ns,
        )

    def _books_valid(self, key: OpportunityKey, now_mono_ns: int) -> bool:
        store = self._store
        buy = store.get(key.buy_exchange, key.symbol)
        sell = store.get(key.sell_exchange, key.symbol)
        return (
            buy is not None
            and sell is not None
            and store.is_valid(buy, now_mono_ns)
            and store.is_valid(sell, now_mono_ns)
        )

    def _set(
        self, pair: _Pair, evaluation: PairEvaluation | None, unavailable: Unavailable | None
    ) -> None:
        pair.last, pair.unavailable = evaluation, unavailable
        if self._metrics is not None:
            self._metrics.set_net_spread(
                pair.key, evaluation.net_bps if evaluation is not None else None
            )

    def _emit(self, events: list[OpportunityEvent]) -> None:
        for event in events:
            if isinstance(event, OpportunityOpened):
                self._sink.on_opportunity_opened(event)
            elif isinstance(event, OpportunityClosed):
                self._sink.on_opportunity_closed(event)
            if self._metrics is not None:
                self._metrics.observe_opportunity(event)
            if isinstance(event, OpportunityDiscarded):
                _log.debug(
                    "opportunity_discarded",
                    symbol=event.key.symbol,
                    buy_exchange=event.key.buy_exchange,
                    sell_exchange=event.key.sell_exchange,
                    duration_ms=round(event.duration_ms, 1),
                )

    def _failed(self, pair: _Pair) -> None:
        pair.last, pair.unavailable = None, Unavailable.BOOK_INVALID
        if self._metrics is not None:
            self._metrics.engine_errors.inc()
        _log.exception(
            "engine_evaluation_failed",
            symbol=pair.key.symbol,
            buy_exchange=pair.key.buy_exchange,
            sell_exchange=pair.key.sell_exchange,
        )
