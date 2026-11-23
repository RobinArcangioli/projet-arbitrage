"""Opportunity lifecycle (section 3.5): range ``[threshold : max]``, duration, grace period,
persistence. Settings: threshold 10 bps and 5 USDT, persistence 300 ms, grace 200 ms."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from arbitrage.engine.lifecycle import OpportunityTracker, TrackerState
from arbitrage.engine.types import (
    CloseReason,
    Fill,
    OpportunityClosed,
    OpportunityDiscarded,
    OpportunityEvent,
    OpportunityKey,
    OpportunityOpened,
    PairEvaluation,
    TradeEconomics,
)

D = Decimal
MS = 1_000_000
T0_UTC_NS = 1_700_000_000_000 * MS
KEY = OpportunityKey(symbol="BTC/USDT", buy_exchange="mexc", sell_exchange="bybit")


def evaluation(net_bps: str, at_ms: int, net_usdt: str = "10") -> PairEvaluation:
    fill = Fill(amount=D(1), notional_usdt=D(100), levels=1)
    reference = TradeEconomics(
        amount=D(1),
        buy=fill,
        sell=fill,
        buy_fee_rate=D(0),
        sell_fee_rate=D(0),
        buy_fee_usdt=D(0),
        sell_fee_usdt=D(0),
        buy_cost_usdt=D(100),
        sell_proceeds_usdt=D(100),
        rebalancing_usdt=D(0),
        net_profit_usdt=D(net_usdt),
        net_bps=D(net_bps),
        gross_bps=D(net_bps) + D(20),
        fees_bps=D(20),
        rebalancing_bps=D(0),
    )
    return PairEvaluation(
        symbol=KEY.symbol,
        buy_exchange=KEY.buy_exchange,
        sell_exchange=KEY.sell_exchange,
        reference=reference,
        max_size=None,
        buy_book_age_ms=0.0,
        sell_book_age_ms=0.0,
        at_mono_ns=at_ms * MS,
        at_utc_ns=T0_UTC_NS + at_ms * MS,
    )


@dataclass
class Script:
    """Drives a tracker on a timeline in milliseconds and collects its events."""

    tracker: OpportunityTracker = field(
        default_factory=lambda: OpportunityTracker(
            KEY,
            threshold_bps=D(10),
            min_net_profit_usdt=D(5),
            reference_size_usdt=D(5000),
            min_persistence_ms=300,
            close_grace_ms=200,
        )
    )
    events: list[OpportunityEvent] = field(default_factory=list)

    def at(self, ms: int, net_bps: str | None, net_usdt: str = "10") -> list[OpportunityEvent]:
        item = None if net_bps is None else evaluation(net_bps, ms, net_usdt)
        new = self.tracker.observe(item, ms * MS, T0_UTC_NS + ms * MS)
        self.events += new
        return new

    def tick(self, ms: int) -> list[OpportunityEvent]:
        new = self.tracker.tick(ms * MS, T0_UTC_NS + ms * MS)
        self.events += new
        return new

    def shutdown(self, ms: int) -> list[OpportunityEvent]:
        new = self.tracker.shutdown(ms * MS, T0_UTC_NS + ms * MS)
        self.events += new
        return new

    def state(self) -> TrackerState:
        return self.tracker.state  # a call, so that mypy does not narrow it between steps

    def closed(self) -> list[OpportunityClosed]:
        return [e for e in self.events if isinstance(e, OpportunityClosed)]

    def opened(self) -> list[OpportunityOpened]:
        return [e for e in self.events if isinstance(e, OpportunityOpened)]


def utc(ms: int) -> int:
    return T0_UTC_NS + ms * MS


def test_range_and_duration() -> None:
    s = Script()
    assert s.at(0, "12") == []  # start
    assert s.state() is TrackerState.PENDING
    s.at(100, "20")  # peak
    assert s.tick(250) == []
    [opened] = s.tick(300)  # persistence reached
    assert isinstance(opened, OpportunityOpened)
    assert opened.started_utc_ns == utc(0)
    assert opened.opened_utc_ns == utc(300)
    assert opened.evaluation.net_bps == D(20)  # latest evaluation above
    assert s.state() is TrackerState.OPEN
    s.at(500, "15")
    s.at(700, "5")  # drop: end candidate
    assert s.tick(850) == []  # within the grace period
    [closed] = s.tick(900)
    assert isinstance(closed, OpportunityClosed)
    assert (closed.threshold_bps, closed.max_net_bps) == (D(10), D(20))  # [10 bps : 20 bps]
    assert (closed.started_utc_ns, closed.ended_utc_ns) == (utc(0), utc(700))
    assert closed.duration_ms == 700.0
    assert closed.peak.at_utc_ns == utc(100)
    assert closed.gross_bps_at_max == D(40)
    assert closed.reason is CloseReason.BELOW_THRESHOLD
    assert closed.reference_size_usdt == D(5000)
    assert s.state() is TrackerState.IDLE


def test_short_dip_within_grace_keeps_one_opportunity() -> None:
    s = Script()
    s.at(0, "12")
    s.at(400, "8")  # dip...
    s.tick(500)
    s.at(550, "30")  # ...back after 150 ms < 200 ms: same opportunity, new peak
    s.at(800, None)  # pair no longer evaluable counts as below
    s.tick(1000)
    [closed] = s.closed()
    assert closed.duration_ms == 800.0
    assert closed.max_net_bps == D(30)
    assert len(s.opened()) == 1


def test_dip_longer_than_grace_splits_the_opportunity() -> None:
    s = Script()
    s.at(0, "12")
    s.at(400, "8")
    s.tick(600)  # 200 ms below: closed at 400
    s.at(650, "14")  # a new opportunity
    s.at(1000, "9")
    s.tick(1200)
    assert [c.duration_ms for c in s.closed()] == [400.0, 350.0]
    assert [c.max_net_bps for c in s.closed()] == [D(12), D(14)]


def test_too_short_opportunity_is_neither_alerted_nor_recorded() -> None:
    s = Script()
    s.at(0, "50")
    s.at(250, "5")
    s.tick(449)
    [discarded] = s.tick(450)
    assert discarded == OpportunityDiscarded(key=KEY, duration_ms=250.0)
    assert s.opened() == []
    assert s.closed() == []


def test_persistence_reached_between_two_updates_without_tick() -> None:
    # Above from 0 to 320 ms with no tick in between: it lasted 320 >= 300 ms.
    s = Script()
    s.at(0, "12")
    events = s.at(320, "3")
    assert [type(e) for e in events] == [OpportunityOpened]
    s.tick(520)
    [closed] = s.closed()
    assert closed.duration_ms == 320.0


def test_late_tick_still_uses_the_drop_time() -> None:
    s = Script()
    s.at(0, "12")
    s.tick(300)
    s.at(400, "1")
    # No tick until an update at 700 ms (above again): the grace expired at 600 ms.
    events = s.at(700, "25")
    assert [type(e) for e in events] == [OpportunityClosed]
    assert s.closed()[0].duration_ms == 400.0
    assert s.state() is TrackerState.PENDING  # a new opportunity started at 700


def test_both_thresholds_apply_and_are_inclusive() -> None:
    s = Script()
    s.at(0, "15", net_usdt="4.99")  # enough bps, not enough USDT
    assert s.state() is TrackerState.IDLE
    s.at(10, "9.99", net_usdt="50")
    assert s.state() is TrackerState.IDLE
    s.at(20, "10", net_usdt="5")  # exactly the thresholds
    assert s.state() is TrackerState.PENDING


def test_first_evaluation_wins_a_tie_at_the_peak() -> None:
    s = Script()
    s.at(0, "20")
    s.at(100, "20")
    s.tick(300)
    s.at(400, "0")
    s.tick(600)
    assert s.closed()[0].peak.at_utc_ns == utc(0)


def test_shutdown_closes_the_opportunity_in_progress() -> None:
    s = Script()
    s.at(0, "12")
    s.tick(300)
    [closed] = s.shutdown(1000)
    assert isinstance(closed, OpportunityClosed)
    assert closed.reason is CloseReason.SHUTDOWN
    assert closed.ended_utc_ns == utc(1000)
    assert closed.duration_ms == 1000.0


def test_shutdown_during_grace_ends_at_the_drop() -> None:
    s = Script()
    s.at(0, "12")
    s.at(500, "1")
    s.shutdown(600)
    [closed] = s.closed()
    assert closed.duration_ms == 500.0  # persistence reached at 500 ms (opened then)
    assert len(s.opened()) == 1


def test_shutdown_of_a_pending_opportunity_discards_it() -> None:
    s = Script()
    s.at(0, "12")
    [discarded] = s.shutdown(100)
    assert discarded == OpportunityDiscarded(key=KEY, duration_ms=100.0)


def test_no_persistence_opens_at_once() -> None:
    tracker = OpportunityTracker(
        KEY,
        threshold_bps=D(10),
        min_net_profit_usdt=D(0),
        reference_size_usdt=D(5000),
        min_persistence_ms=0,
        close_grace_ms=0,
    )
    [opened] = tracker.observe(evaluation("11", 0), 0, utc(0))
    assert isinstance(opened, OpportunityOpened)
    assert tracker.observe(evaluation("9", 5), 5 * MS, utc(5)) == []
    [closed] = tracker.tick(5 * MS, utc(5))  # grace 0: closes at the next tick
    assert isinstance(closed, OpportunityClosed)
    assert closed.duration_ms == 5.0
