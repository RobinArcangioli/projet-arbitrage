"""Holdings, balance reconciliation, pauses and kill switch (milestone 2.3, D39)."""

from __future__ import annotations

from decimal import Decimal

from arbitrage.execution.accounts import Balance
from arbitrage.execution.decision import Holdings
from arbitrage.execution.inventory import Inventory, free_of
from arbitrage.execution.orders import OrderRequest, Side
from arbitrage.execution.risk import NS_PER_H, NS_PER_MIN, Risk, next_utc_midnight_ns, utc_day
from tests.helpers import EXECUTION, FakeGateway

D = Decimal
# 2023-11-14 22:13:20 UTC
T0 = 1_700_000_000 * 10**9


def _inventory() -> Inventory:
    inventory = Inventory(["bullish", "gateeu"], "SOL", D(200))
    inventory.baseline({"bullish": (D(150), D("0.3")), "gateeu": (D(40), D(2))}, mid=D(100))
    return inventory


def test_free_balances_of_a_read() -> None:
    read = {"USDC": Balance("USDC", D(10), D(1)), "SOL": Balance("SOL", D(2), D(0))}
    assert free_of(read, "SOL") == (D(10), D(2))
    assert free_of({}, "SOL") == (D(0), D(0))


def test_baseline_caps_the_holdings_at_half_of_the_allocation() -> None:
    inventory = _inventory()
    assert inventory.ready
    # 100 USDC and 100 USDC of SOL at most per exchange; never more than the balance.
    assert inventory.holdings() == {
        "bullish": Holdings(D(100), D("0.3")),
        "gateeu": Holdings(D(40), D(1)),
    }
    assert inventory.expected() == {"bullish": (D(150), D("0.3")), "gateeu": (D(40), D(2))}


async def test_fills_move_holdings_and_expected_balances() -> None:
    inventory = _inventory()
    buy = await FakeGateway("bullish", "100").place(
        OrderRequest(Side.BUY, D("0.5"), quote=D(50)), "1"
    )
    inventory.apply(buy)
    assert inventory.holdings()["bullish"] == Holdings(D(50), D("0.8"))
    assert inventory.expected()["bullish"] == (D(100), D("0.8"))


def test_reconcile_adopts_balances_within_the_tolerance() -> None:
    inventory = _inventory()
    # A few cents less (a fee, rounding): tolerated and adopted; the holdings never
    # exceed the balances read.
    read = {"bullish": (D("149.7"), D("0.3")), "gateeu": (D("39.8"), D(2))}
    assert inventory.reconcile(read, D(100), D("0.5")) == []
    assert inventory.expected()["bullish"] == (D("149.7"), D("0.3"))
    assert inventory.holdings()["gateeu"] == Holdings(D("39.8"), D(1))


def test_reconcile_reports_a_gap_above_the_tolerance() -> None:
    inventory = _inventory()
    read = {"bullish": (D(150), D("0.29")), "gateeu": (D(40), D(2))}
    (gap,) = inventory.reconcile(read, D(100), D("0.5"))
    assert (gap.exchange, gap.value_usdc) == ("bullish", D("1.00"))
    assert gap.describe("SOL") == (
        "bullish: USDC 150 read, 150 expected; SOL 0.29 read, 0.3 expected (gap worth 1.00 USDC)"
    )
    # Nothing adopted.
    assert inventory.expected()["bullish"] == (D(150), D("0.3"))


def test_utc_days() -> None:
    assert utc_day(T0) == "2023-11-14"
    assert next_utc_midnight_ns(T0) == 1_700_006_400 * 10**9  # 2023-11-15 00:00 UTC


def test_a_leg_left_alone_pauses_and_two_in_a_day_stop() -> None:
    risk = Risk(EXECUTION)
    assert risk.blocking_reason(T0) is None
    assert not risk.leg_alone(T0)
    assert risk.blocking_reason(T0 + 29 * NS_PER_MIN) == "paused: leg left alone"
    assert risk.blocking_reason(T0 + 30 * NS_PER_MIN) is None
    assert risk.leg_alone(T0 + 23 * NS_PER_H)  # second within 24 h: kill switch
    # More than 24 h apart: a pause only.
    risk = Risk(EXECUTION)
    risk.leg_alone(T0)
    assert not risk.leg_alone(T0 + 25 * NS_PER_H)


def test_a_burst_of_api_errors_stops() -> None:
    risk = Risk(EXECUTION)
    assert not risk.api_errors(4, T0)
    assert not risk.api_errors(1, T0 + 11 * NS_PER_MIN)  # the first four have expired
    assert risk.api_errors(4, T0 + 12 * NS_PER_MIN)


def test_the_daily_loss_limit_pauses_until_utc_midnight() -> None:
    risk = Risk(EXECUTION)
    assert not risk.realised(D(-3), T0)
    assert risk.day_pnl(T0) == D(-3)
    assert risk.realised(D(-2), T0 + NS_PER_MIN)  # 5 USDC lost today
    midnight = next_utc_midnight_ns(T0)
    assert risk.paused_until_ns == midnight
    assert risk.blocking_reason(midnight - 1) == "paused: daily loss limit reached"
    assert risk.blocking_reason(midnight) is None
    assert risk.day_pnl(midnight) == D(0)
    assert not risk.realised(D(-1), midnight)


def test_kill_switch_and_resume() -> None:
    risk = Risk(EXECUTION)
    risk.pause(T0 + NS_PER_H, "leg left alone")
    assert risk.stop("balance gap")
    assert not risk.stop("another reason")  # already stopped: the first reason stays
    assert risk.blocking_reason(T0) == "stopped: balance gap"
    risk.resume()
    assert risk.blocking_reason(T0) is None
    # The leg-alone count starts again after a resume.
    assert not risk.leg_alone(T0)
