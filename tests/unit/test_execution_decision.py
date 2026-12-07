"""Execution decision (milestone 2.3, D39): every reason not to open a position."""

from __future__ import annotations

from decimal import Decimal

import pytest

from arbitrage.execution.decision import Decider, Holdings, Plan, Skip, median_mid
from arbitrage.market_registry import MarketRegistry
from arbitrage.orderbook.store import BookStore
from tests.helpers import EXECUTION, TEST_FRESHNESS, FakeTime, make_book, make_fees, market_spec

SOL = "SOL/USDC"
FEES = make_fees(bullish="0.00005", gateeu="0.001")
ENOUGH = {"bullish": Holdings(Decimal(100), Decimal(0)), "gateeu": Holdings(Decimal(0), Decimal(1))}


class Link:
    def __init__(self, *, markets_of: tuple[str, ...] = ("bullish", "gateeu")) -> None:
        self.time = FakeTime()
        self.store = BookStore(self.time.clock, TEST_FRESHNESS)
        markets = MarketRegistry()
        markets.update(market_spec(ex, SOL, amount_step="0.001") for ex in markets_of)
        self.decider = Decider(EXECUTION, store=self.store, markets=markets, fees=FEES)

    def book(self, exchange: str, bid: str, ask: str, *, lag_ms: int | None = 50) -> None:
        clock = self.time.clock
        received_utc_ns = clock.time_ns()
        self.store.apply(
            make_book(
                [(bid, "10")],
                [(ask, "10")],
                exchange=exchange,
                symbol=SOL,
                received_mono_ns=clock.monotonic_ns(),
                received_utc_ns=received_utc_ns,
                exchange_ts_ms=None if lag_ms is None else received_utc_ns // 10**6 - lag_ms,
            )
        )

    def opportunity(self) -> None:
        """Bullish asks 100, Gate EU bids 101 (about 90 bps net); references at 100.5."""
        self.book("bullish", "99.9", "100")
        self.book("gateeu", "101", "101.1")
        self.book("okx", "100.4", "100.6")
        self.book("bybiteu", "100.45", "100.55")

    def decide(
        self, buy: str = "bullish", sell: str = "gateeu", holdings: dict[str, Holdings] = ENOUGH
    ) -> Plan | Skip:
        clock = self.time.clock
        return self.decider.decide(buy, sell, holdings, clock.monotonic_ns(), clock.time_ns())


def test_a_plan_at_the_position_size() -> None:
    link = Link()
    link.opportunity()
    plan = link.decide()
    assert isinstance(plan, Plan)
    assert (plan.buy_exchange, plan.sell_exchange, plan.symbol) == ("bullish", "gateeu", SOL)
    assert plan.quantity == Decimal("0.5")
    assert plan.buy_quote == Decimal("50.0")  # 0.5 x 100, the Gate EU market buy amount
    assert plan.reference_mid == Decimal("100.5")
    assert plan.net_bps > 15


def test_the_other_direction_is_below_the_threshold() -> None:
    link = Link()
    link.opportunity()
    assert link.decide("gateeu", "bullish") is Skip.BELOW_THRESHOLD


def test_missing_or_lagging_books() -> None:
    link = Link()
    link.book("bullish", "99.9", "100")
    assert link.decide() is Skip.BOOK_INVALID
    # 700 ms late: valid for detection (1000 ms) but not for execution (500 ms).
    link.book("gateeu", "101", "101.1", lag_ms=700)
    assert link.decide() is Skip.LAGGING


def test_no_market_rules_is_not_evaluable() -> None:
    link = Link(markets_of=("bullish",))
    link.opportunity()
    assert link.decide() is Skip.NOT_EVALUABLE


def test_price_coherence_with_the_reference_exchanges() -> None:
    link = Link()
    link.book("bullish", "99.9", "100")
    link.book("gateeu", "101", "101.1")
    assert link.decide() is Skip.NO_REFERENCE
    link.book("okx", "89.9", "90.1")  # 100 is 1 111 bps above 90
    assert link.decide() is Skip.INCOHERENT_PRICE
    link.book("okx", "100.4", "100.6")  # one valid reference is enough
    assert isinstance(link.decide(), Plan)


def test_holdings_must_cover_the_position() -> None:
    link = Link()
    link.opportunity()
    short_usdc = {**ENOUGH, "bullish": Holdings(Decimal(49), Decimal(0))}
    assert link.decide(holdings=short_usdc) is Skip.NO_USDC
    # 0.5 SOL sold plus the 0.1 % fee: 0.5005 needed.
    short_asset = {**ENOUGH, "gateeu": Holdings(Decimal(0), Decimal("0.5004"))}
    assert link.decide(holdings=short_asset) is Skip.NO_ASSET
    exact = {**ENOUGH, "gateeu": Holdings(Decimal(0), Decimal("0.5005"))}
    assert isinstance(link.decide(holdings=exact), Plan)


@pytest.mark.parametrize(
    ("mids", "expected"),
    [((), None), (("okx",), Decimal("100.5")), (("okx", "bybiteu", "binance"), Decimal(101))],
)
def test_median_mid(mids: tuple[str, ...], expected: Decimal | None) -> None:
    link = Link()
    prices = {"okx": ("100.4", "100.6"), "bybiteu": ("100.9", "101.1"), "binance": ("101", "102")}
    for exchange in mids:
        link.book(exchange, *prices[exchange])
    now = link.time.clock.monotonic_ns()
    assert median_mid(link.store, ["okx", "bybiteu", "binance"], SOL, now) == expected
