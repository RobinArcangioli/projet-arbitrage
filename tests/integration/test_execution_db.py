"""Execution engine against a real PostgreSQL (milestone 2.3, D39): a position from a book
change to the ledger, the owner's commands, the kill switch across a restart, a balance
gap, the daily report. The exchanges are fakes: no network, no key, no order sent.

Needs ``ARB_TEST_DATABASE_URL`` (``make vps-test``).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from arbitrage.execution.accounts import Balance, MarketRules, TradingFee
from arbitrage.execution.decision import Holdings
from arbitrage.execution.engine import ExecutionEngine
from arbitrage.execution.messages import COMMANDS
from arbitrage.execution.orders import OrderRequest, OrderResult
from arbitrage.market_registry import MarketRegistry
from arbitrage.orderbook.store import BookStore
from tests.helpers import (
    EXECUTION,
    TEST_FRESHNESS,
    CollectedAlerts,
    FakeGateway,
    FakeTime,
    make_book,
    make_fees,
    market_spec,
)
from tests.integration.test_storage_db import connector, fetch

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not os.environ.get("ARB_TEST_DATABASE_URL"), reason="ARB_TEST_DATABASE_URL is not set"
    ),
]

D = Decimal
SOL = "SOL/USDC"
FEES = make_fees(bullish="0.00005", gateeu="0.001")
RULES = MarketRules(SOL, D("0.001"), False, D("0.001"), D("0.01"), D(1), True)
START_MS = int(datetime(2026, 12, 16, 6, 30, tzinfo=UTC).timestamp() * 1000)


class FakeExchange(FakeGateway):
    """Order gateway and account reader of one fake exchange: fills move its balances."""

    def __init__(self, exchange: str, price: str, *script: str) -> None:
        super().__init__(exchange, price, *script)
        self.free = {"USDC": D(120), "SOL": D("1.2")}
        self.taker = FEES.taker_fee(exchange, SOL)

    async def place(self, request: OrderRequest, client_order_id: str) -> OrderResult:
        result = await super().place(request, client_order_id)
        asset, usdc = result.deltas()
        self.free["SOL"] += asset
        self.free["USDC"] += usdc
        return result

    async def balances(self) -> dict[str, Balance]:
        return {asset: Balance(asset, value, D(0)) for asset, value in self.free.items()}

    async def trading_fee(self, symbol: str) -> TradingFee:
        return TradingFee(self.taker, self.taker)

    async def market_rules(self, symbol: str) -> MarketRules:
        return RULES

    async def mid_price(self, symbol: str) -> Decimal:
        return D(100)


class Link:
    def __init__(
        self,
        dsn: str,
        *,
        time: FakeTime | None = None,
        bullish: FakeExchange | None = None,
        gateeu: FakeExchange | None = None,
    ) -> None:
        self.time = time or FakeTime(start_utc_ms=START_MS)
        self.store = BookStore(self.time.clock, TEST_FRESHNESS)
        markets = MarketRegistry()
        markets.update(market_spec(ex, SOL, amount_step="0.001") for ex in ("bullish", "gateeu"))
        self.bullish = bullish or FakeExchange("bullish", "100")
        self.gateeu = gateeu or FakeExchange("gateeu", "101")
        self.alerts = CollectedAlerts()
        exchanges = {"bullish": self.bullish, "gateeu": self.gateeu}
        self.engine = ExecutionEngine(
            EXECUTION,
            store=self.store,
            markets=markets,
            fees=FEES,
            clock=self.time.clock,
            alerts=self.alerts,
            gateways=exchanges,
            readers=exchanges,
            connect=connector(dsn),
            sleep=self.time.sleep,
        )

    def book(self, exchange: str, bid: str, ask: str) -> None:
        clock = self.time.clock
        self.store.apply(
            make_book(
                [(bid, "10")],
                [(ask, "10")],
                exchange=exchange,
                symbol=SOL,
                received_mono_ns=clock.monotonic_ns(),
                received_utc_ns=clock.time_ns(),
                exchange_ts_ms=clock.time_ns() // 10**6 - 20,
            )
        )
        self.engine.on_book_changed(exchange, SOL)

    async def opportunity(self) -> None:
        """Bullish asks 100, Gate EU bids 101, OKX at 100.5: executed at once."""
        self.book("okx", "100.4", "100.6")
        self.book("bullish", "99.9", "100")
        self.book("gateeu", "101", "101.1")
        task = self.engine._task
        assert task is not None
        await task


async def test_a_book_change_opens_a_position_written_to_the_ledger(dsn: str) -> None:
    link = Link(dsn)
    engine = link.engine
    await engine.start()
    assert engine.state() == "trading"
    assert link.alerts.texts[0].startswith("LIVE: real orders on SOL/USDC Bullish <-> Gate EU")
    # At most half of the 200 USDC allocation in USDC and in SOL per exchange.
    assert engine.inventory.holdings()["bullish"] == Holdings(D(100), D(1))

    await link.opportunity()
    assert engine.health()["positions"] == {"complete": 1}
    assert engine.state() == "trading"
    assert link.bullish.requests[0].quote == D(50)
    assert engine.inventory.holdings() == {
        "bullish": Holdings(D(50), D("1.5")),
        "gateeu": Holdings(D("150.5"), D("0.5")),
    }
    assert link.alerts.texts[1].startswith("SOL Bullish -> Gate EU: complete")
    assert await fetch(
        dsn, "SELECT status, buy_exchange, sell_exchange, quantity FROM exec_positions"
    ) == [("complete", "bullish", "gateeu", D("0.5"))]
    assert await fetch(dsn, "SELECT realised_pnl_usdc, realised_net_bps FROM exec_positions") == [
        (D("0.5"), D(100))
    ]
    assert await fetch(
        dsn, "SELECT role, exchange, side, status FROM exec_orders ORDER BY exchange"
    ) == [("leg", "bullish", "buy", "filled"), ("leg", "gateeu", "sell", "filled")]
    assert await fetch(dsn, "SELECT count(*) FROM exec_fills") == [(2,)]
    sources = await fetch(dsn, "SELECT DISTINCT source FROM exec_balances ORDER BY 1")
    assert sources == [("reconcile",), ("start",)]

    status = await engine.command("/status")
    assert status.splitlines()[0] == "SOL/USDC Bullish <-> Gate EU: trading"
    assert "Arbitrage result today (UTC): +0.5000 USDC" in status
    report = await engine.command("/report")
    assert report.splitlines()[0] == "Execution report last 24 h, SOL/USDC"
    assert "Positions: 1: 1 complete, 0 completed late" in report
    assert await engine.command("/help") == COMMANDS

    assert await engine.command("/stop") == "Stopped. State: stopped: owner's /stop"
    link.book("gateeu", "101", "101.1")  # no position while stopped
    assert engine.health()["positions"] == {"complete": 1}
    resumed = await engine.command("/resume")
    assert resumed.startswith("RESUMED: real orders on SOL/USDC")
    assert engine.state() == "trading"
    kinds = await fetch(dsn, "SELECT kind FROM exec_events ORDER BY id")
    assert kinds == [("start",), ("stop",), ("resume",)]

    await engine.close()
    assert link.bullish.closed
    assert link.gateeu.closed


async def test_an_unresolved_position_stops_the_link_across_a_restart(dsn: str) -> None:
    link = Link(dsn, gateeu=FakeExchange("gateeu", "101", "partially_filled"))
    await link.engine.start()
    await link.opportunity()
    assert link.engine.health()["positions"] == {"unresolved": 1}
    assert link.engine.state().startswith("stopped: position unresolved")
    assert any(text.startswith("KILL SWITCH") for text in link.alerts.texts)
    await link.engine.close()
    ((position_id, status),) = await fetch(dsn, "SELECT id, status FROM exec_positions")
    assert status == "open"

    # Restarted a minute later: still stopped, nothing sent.
    link.time.clock.advance_ms(60_000)
    again = Link(dsn, time=link.time, bullish=link.bullish, gateeu=link.gateeu)
    await again.engine.start()
    assert again.engine.state().startswith("stopped: position unresolved")
    again.book("okx", "100.4", "100.6")
    again.book("bullish", "99.9", "100")
    again.book("gateeu", "101", "101.1")
    assert again.engine._task is None

    # The owner settles it on the exchanges, then resumes.
    assert (await again.engine.command("/resume")).startswith("RESUMED")
    assert again.engine.state() == "trading"
    ((status, note),) = await fetch(dsn, "SELECT status, note FROM exec_positions")
    assert status == "failed"
    assert note.endswith("settled by the owner (/resume)")
    assert await fetch(dsn, "SELECT kind, detail FROM exec_events WHERE kind = 'resume'") == [
        ("resume", f"settled positions [{position_id}]")
    ]
    await again.engine.close()


async def test_a_balance_gap_stops_the_link(dsn: str) -> None:
    link = Link(dsn)
    await link.engine.start()
    link.bullish.free["USDC"] -= D(5)  # moved outside the engine
    await link.engine._reconcile(record=False)
    gap = (
        "balance gap: bullish: USDC 115 read, 120 expected; SOL 1.2 read, 1.2 expected"
        " (gap worth 5.00 USDC)"
    )
    assert link.engine.state() == f"stopped: {gap}"
    assert link.alerts.texts[-1] == (
        f"KILL SWITCH: no new position. Reason: {gap}\nThe owner restarts with /resume."
    )
    kinds = await fetch(dsn, "SELECT kind FROM exec_events ORDER BY id")
    assert kinds == [("start",), ("balance_gap",), ("stop",)]
    await link.engine.close()


async def test_the_daily_report_is_sent_once_a_day(dsn: str) -> None:
    link = Link(dsn)  # 06:30 UTC
    await link.engine.start()
    await link.engine._daily_report()
    assert len(link.alerts.texts) == 1  # before 07:00 UTC: only the start message
    link.time.clock.advance_ms(31 * 60_000)
    await link.engine._daily_report()
    await link.engine._daily_report()
    reports = [t for t in link.alerts.texts if t.startswith("Execution report")]
    assert reports == [
        "Execution report 2026-12-15 (UTC), SOL/USDC\nState: trading\nPositions: none\n"
        "Held: 240.00 USDC and 2.4 SOL (about 480.00 USDC at 100)"
    ]
    await link.engine.close()
    # Not sent again after a restart the same day.
    again = Link(dsn, time=link.time)
    await again.engine.start()
    await again.engine._daily_report()
    assert not any(t.startswith("Execution report") for t in again.alerts.texts)
    await again.engine.close()
