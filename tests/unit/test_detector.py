"""Detection engine: pairs, events, book validity, failures, shutdown and metrics.

Books are one level of 1000 units at prices near 100, so the reference size (5000 USDT)
buys 50 units. With 0.1 % taker fees and 2 bps of rebalancing, buying at 100 on Binance
and selling at 101 on OKX nets ``50*101*0.999 - 5000*1.001*1.0002 = 38.949`` USDT, that is
77.82 bps of 5005 USDT. Thresholds: 10 bps and 5 USDT, persistence 300 ms, grace 200 ms.
"""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import Sequence
from decimal import Decimal

import pytest

from arbitrage.clock import ManualClock
from arbitrage.dispatcher import MarketDataDispatcher
from arbitrage.engine.detector import DetectionEngine
from arbitrage.engine.lifecycle import TrackerState
from arbitrage.engine.sink import FanOutSink, OpportunitySink
from arbitrage.engine.types import (
    CloseReason,
    OpportunityKey,
    PairEvaluation,
    Unavailable,
)
from arbitrage.fees import FeeProvider
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.models import InvalidationReason
from arbitrage.orderbook.store import BookStore
from tests.helpers import (
    TEST_FEES,
    TEST_FRESHNESS,
    OpportunityRecorder,
    make_book,
    make_config,
    market_spec,
    wait_until,
)

D = Decimal
MS = 1_000_000
T0_UTC_NS = 1_700_000_000_000 * MS
BTC = "BTC/USDT"
KEY = OpportunityKey(symbol=BTC, buy_exchange="binance", sell_exchange="okx")
REVERSE = OpportunityKey(symbol=BTC, buy_exchange="okx", sell_exchange="binance")
NET_BPS = D("38.949") / D("5005") * 10_000


class CountingFees:
    """Counts fee lookups (one per leg evaluated); raises for ``failing`` exchanges."""

    def __init__(self, inner: FeeProvider = TEST_FEES, failing: Sequence[str] = ()) -> None:
        self.inner = inner
        self.failing = set(failing)
        self.calls: Counter[tuple[str, str]] = Counter()

    def taker_fee(self, exchange: str, symbol: str) -> Decimal:
        self.calls[(exchange, symbol)] += 1
        if exchange in self.failing:
            raise RuntimeError("fee lookup failed")
        return self.inner.taker_fee(exchange, symbol)


class Env:
    def __init__(
        self,
        exchanges: Sequence[str] = ("binance", "okx"),
        symbols: Sequence[str] = (BTC,),
        fees: FeeProvider = TEST_FEES,
        markets_of: Sequence[str] | None = None,
        sinks: Sequence[OpportunitySink] = (),
    ) -> None:
        """``sinks`` receive the events too (after ``self.sink``, the recorder)."""
        self.clock = ManualClock(start_monotonic_ns=1_000 * MS, start_time_ns=T0_UTC_NS)
        self.t0_mono_ns = self.clock.monotonic_ns()
        self.store = BookStore(self.clock, TEST_FRESHNESS)
        self.markets = MarketRegistry()
        self.markets.update(
            market_spec(exchange, symbol)
            for exchange in (exchanges if markets_of is None else markets_of)
            for symbol in symbols
        )
        self.metrics = Metrics()
        self.sink = OpportunityRecorder()
        self.engine = DetectionEngine(
            store=self.store,
            markets=self.markets,
            fees=fees,
            settings=make_config().detection,
            exchanges=exchanges,
            symbols=symbols,
            clock=self.clock,
            sink=FanOutSink([self.sink, *sinks]) if sinks else self.sink,
            metrics=self.metrics,
        )

    def book(
        self, exchange: str, bid: str, ask: str, symbol: str = BTC, amount: str = "1000"
    ) -> None:
        self.store.apply(
            make_book(
                [(bid, amount)],
                [(ask, amount)],
                exchange=exchange,
                symbol=symbol,
                received_mono_ns=self.clock.monotonic_ns(),
                received_utc_ns=self.clock.time_ns(),
            )
        )
        self.engine.on_book_changed(exchange, symbol)

    def at(self, ms: int) -> None:
        """Move the clock to ``ms`` milliseconds after the start."""
        self.clock.advance_ms((self.t0_mono_ns + ms * MS - self.clock.monotonic_ns()) / MS)

    def tick_at(self, ms: int) -> None:
        self.at(ms)
        self.engine.tick()

    def open_opportunity(self) -> None:
        """Binance asks 100, OKX bids 101 at 0 ms; opened by the tick at 300 ms."""
        self.book("binance", "99.9", "100")
        self.book("okx", "101", "101.1")
        self.tick_at(300)

    def value(self, name: str, **labels: str) -> float | None:
        return self.metrics.registry.get_sample_value(name, labels)

    def spread(self, key: OpportunityKey) -> float | None:
        return self.value(
            "arb_net_spread_bps",
            symbol=key.symbol,
            buy_exchange=key.buy_exchange,
            sell_exchange=key.sell_exchange,
        )


def utc(ms: int) -> int:
    return T0_UTC_NS + ms * MS


def test_every_ordered_pair_is_tracked() -> None:
    env = Env(exchanges=("binance", "okx", "bybit"), symbols=(BTC, "ETH/USDT"))
    assert len(env.engine.pairs) == 2 * 3 * 2  # symbols x ordered pairs of exchanges
    assert KEY in env.engine.pairs
    assert REVERSE in env.engine.pairs
    assert env.engine.evaluation(KEY) is Unavailable.BOOK_INVALID
    assert env.engine.evaluation(OpportunityKey(BTC, "binance", "kraken")) is None
    assert env.engine.state(OpportunityKey(BTC, "binance", "kraken")) is None


def test_only_the_pairs_of_the_changed_book_are_evaluated() -> None:
    fees = CountingFees()
    env = Env(exchanges=("binance", "okx", "bybit"), symbols=(BTC, "ETH/USDT"), fees=fees)
    for symbol in (BTC, "ETH/USDT"):
        for exchange in ("binance", "okx", "bybit"):
            env.book(exchange, "99.9", "100", symbol=symbol)
    fees.calls.clear()
    env.book("binance", "99.8", "100", symbol=BTC)
    # binance->okx, binance->bybit, okx->binance, bybit->binance: two legs each.
    assert sum(fees.calls.values()) == 8
    assert {symbol for _, symbol in fees.calls} == {BTC}


def test_opportunity_opens_after_persistence_and_closes_with_range_and_duration() -> None:
    env = Env()
    env.book("binance", "99.9", "100")
    assert env.engine.evaluation(KEY) is Unavailable.BOOK_INVALID  # no OKX book yet
    env.book("okx", "101", "101.1")
    evaluation = env.engine.evaluation(KEY)
    assert isinstance(evaluation, PairEvaluation)
    assert evaluation.net_bps == NET_BPS
    assert evaluation.net_profit_usdt == D("38.949")
    assert evaluation.reference.amount == D(50)
    assert env.engine.state(KEY) is TrackerState.PENDING
    reverse = env.engine.evaluation(REVERSE)  # buy at 101.1, sell at 99.9: a loss
    assert isinstance(reverse, PairEvaluation)
    assert reverse.net_bps < 0
    assert env.engine.state(REVERSE) is TrackerState.IDLE

    env.tick_at(299)
    assert env.sink.opened == []
    env.tick_at(300)
    [opened] = env.sink.opened
    assert opened.key == KEY
    assert (opened.started_utc_ns, opened.opened_utc_ns) == (utc(0), utc(300))
    assert opened.evaluation.net_bps == NET_BPS

    env.at(400)
    env.book("okx", "101.5", "101.6")  # a higher peak
    env.at(500)
    env.book("okx", "100.2", "100.3")  # below the threshold
    env.tick_at(699)
    assert env.sink.closed == []
    env.tick_at(700)
    [closed] = env.sink.closed
    assert closed.key == KEY
    assert closed.reason is CloseReason.BELOW_THRESHOLD
    assert (closed.started_utc_ns, closed.ended_utc_ns) == (utc(0), utc(500))
    assert closed.duration_ms == 500.0
    assert closed.threshold_bps == D(10)
    assert closed.max_net_bps > NET_BPS
    assert closed.peak.at_utc_ns == utc(400)
    assert env.engine.state(KEY) is TrackerState.IDLE


def test_stale_book_ends_the_opportunity_without_any_update() -> None:
    env = Env()
    env.open_opportunity()
    env.tick_at(1499)  # books younger than max_book_age_ms: valid
    assert isinstance(env.engine.evaluation(KEY), PairEvaluation)
    env.tick_at(1500)  # silent, so stale (spec 3.4: age < max_book_age_ms): not evaluable
    assert env.engine.evaluation(KEY) is Unavailable.BOOK_INVALID
    assert math.isnan(env.spread(KEY) or 0.0)
    assert env.engine.state(KEY) is TrackerState.OPEN  # within the grace period
    env.tick_at(1700)
    [closed] = env.sink.closed
    assert closed.ended_utc_ns == utc(1500)


def test_quiet_books_stay_evaluable_while_the_connections_are_alive() -> None:
    env = Env()
    env.open_opportunity()
    env.at(5_000)
    for exchange in ("binance", "okx"):
        env.store.mark_alive(exchange, env.clock.monotonic_ns())
    env.engine.tick()
    assert isinstance(env.engine.evaluation(KEY), PairEvaluation)
    assert env.engine.state(KEY) is TrackerState.OPEN


def test_invalidated_book_ends_the_opportunity_through_the_dispatcher() -> None:
    env = Env()
    dispatcher = MarketDataDispatcher(env.store, env.metrics, env.markets, listener=env.engine)
    env.open_opportunity()
    env.at(800)
    dispatcher.on_book_invalidated("okx", BTC, InvalidationReason.SEQUENCE_GAP, None)
    assert env.engine.evaluation(KEY) is Unavailable.BOOK_INVALID
    env.tick_at(1000)
    [closed] = env.sink.closed
    assert closed.ended_utc_ns == utc(800)


def test_no_alert_when_a_book_turns_invalid_before_persistence() -> None:
    env = Env()
    env.book("binance", "99.9", "100")
    env.book("okx", "101", "101.1")
    env.at(100)
    env.store.invalidate("okx", BTC, InvalidationReason.DISCONNECTED)
    env.engine.on_book_changed("okx", BTC)
    for ms in range(150, 1000, 50):
        env.tick_at(ms)
    assert env.sink.opened == []
    assert env.sink.closed == []
    labels = {"symbol": BTC, "buy_exchange": "binance", "sell_exchange": "okx"}
    assert env.value("arb_opportunities_total", outcome="too_short", **labels) == 1
    assert env.value("arb_opportunities_total", outcome="recorded", **labels) is None


def test_crossed_book_is_not_evaluated() -> None:
    env = Env()
    env.book("binance", "99.9", "100")
    env.book("okx", "102", "101")  # bid above ask: a corrupt book
    assert env.engine.evaluation(KEY) is Unavailable.BOOK_INVALID
    assert env.engine.state(KEY) is TrackerState.IDLE


@pytest.mark.parametrize(
    ("markets_of", "okx_amount", "reason"),
    [
        (("binance",), "1000", Unavailable.NO_MARKET),  # OKX market not discovered
        (("binance", "okx"), "10", Unavailable.INSUFFICIENT_DEPTH),  # 10 bids < 50 to sell
    ],
)
def test_pairs_that_cannot_be_evaluated_say_why(
    markets_of: tuple[str, ...], okx_amount: str, reason: Unavailable
) -> None:
    env = Env(markets_of=markets_of)
    env.book("binance", "99.9", "100")
    env.book("okx", "101", "101.1", amount=okx_amount)
    assert env.engine.evaluation(KEY) is reason
    assert env.engine.state(KEY) is TrackerState.IDLE


def test_missing_fees_make_the_pair_unavailable() -> None:
    class NoOkxFees:
        def taker_fee(self, exchange: str, symbol: str) -> Decimal:
            if exchange == "okx":
                raise KeyError(exchange)
            return TEST_FEES.taker_fee(exchange, symbol)

    env = Env(fees=NoOkxFees())
    env.book("binance", "99.9", "100")
    env.book("okx", "101", "101.1")
    assert env.engine.evaluation(KEY) is Unavailable.NO_FEES


def test_a_failure_is_counted_and_does_not_stop_other_pairs() -> None:
    env = Env(exchanges=("binance", "okx", "bybit"), fees=CountingFees(failing=("bybit",)))
    env.book("binance", "99.9", "100")
    env.book("okx", "101", "101.1")
    env.book("bybit", "101", "101.1")  # its four pairs fail
    assert env.value("arb_engine_errors_total") == 4
    assert isinstance(env.engine.evaluation(KEY), PairEvaluation)
    bybit_key = OpportunityKey(symbol=BTC, buy_exchange="binance", sell_exchange="bybit")
    assert env.engine.evaluation(bybit_key) is Unavailable.BOOK_INVALID
    env.tick_at(300)
    assert [event.key for event in env.sink.opened] == [KEY]


def test_shutdown_closes_open_opportunities_then_ignores_events() -> None:
    env = Env()
    env.open_opportunity()
    env.at(1000)
    env.engine.shutdown()
    [closed] = env.sink.closed
    assert closed.reason is CloseReason.SHUTDOWN
    assert closed.ended_utc_ns == utc(1000)
    assert closed.duration_ms == 1000.0

    env.at(1100)
    env.book("okx", "102", "102.1")
    env.engine.tick()
    env.engine.shutdown()
    assert len(env.sink.opened) == 1
    assert len(env.sink.closed) == 1


def test_metrics_follow_the_engine() -> None:
    env = Env()
    env.book("binance", "99.9", "100")
    assert math.isnan(env.spread(KEY) or 0.0)
    env.book("okx", "101", "101.1")
    assert env.spread(KEY) == float(NET_BPS)
    assert (env.spread(REVERSE) or 0.0) < 0
    assert env.value("arb_engine_update_seconds_count") == 2
    env.tick_at(300)
    assert env.value("arb_opportunities_open") == 1
    env.at(500)
    env.book("okx", "100.2", "100.3")
    env.tick_at(700)
    assert env.value("arb_opportunities_open") == 0
    labels = {"symbol": BTC, "buy_exchange": "binance", "sell_exchange": "okx"}
    assert env.value("arb_opportunities_total", outcome="recorded", **labels) == 1
    assert env.value("arb_engine_update_seconds_count") == 3
    assert env.value("arb_engine_errors_total") == 0


async def test_run_ticks_until_cancelled() -> None:
    env = Env()
    env.book("binance", "99.9", "100")
    env.book("okx", "101", "101.1")
    task = asyncio.create_task(env.engine.run(interval_s=0.001))
    try:
        env.at(300)
        await wait_until(lambda: len(env.sink.opened) == 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
