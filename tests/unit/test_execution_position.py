"""One position: both legs at once, then the leg left alone (milestone 2.3, D37, D39)."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

from arbitrage.execution.orders import ClientOrderIds, OrderStatus, Side
from arbitrage.execution.position import PositionOutcome, PositionStatus, execute_position
from tests.helpers import FakeGateway, FakeTime, make_plan

D = Decimal


def _floor(exchange: str, quantity: Decimal) -> Decimal:
    return quantity.quantize(D("0.001"), rounding=ROUND_DOWN)


async def _execute(
    bullish: FakeGateway, gateeu: FakeGateway, quantity: str = "0.5"
) -> PositionOutcome:
    time = FakeTime()
    gateways = {"bullish": bullish, "gateeu": gateeu}
    return await execute_position(
        make_plan(quantity=quantity), gateways, ClientOrderIds(time.clock), time.clock, _floor
    )


async def test_both_legs_filled() -> None:
    bullish, gateeu = FakeGateway("bullish", "100"), FakeGateway("gateeu", "101")
    outcome = await _execute(bullish, gateeu)
    assert outcome.status is PositionStatus.COMPLETE
    (buy,) = bullish.requests
    (sell,) = gateeu.requests
    assert (buy.side, buy.quantity, buy.quote) == (Side.BUY, D("0.5"), D(50))
    assert (sell.side, sell.quantity, sell.quote) == (Side.SELL, D("0.5"), None)
    # 0.5 x (101 - 100), no fee in the fake: 100 bps of the 50 USDC spent.
    assert outcome.pnl_usdc == D("0.5")
    assert outcome.cost_usdc == D(50)
    assert outcome.net_bps == D(100)
    assert not outcome.leg_alone
    assert outcome.api_errors == 0
    assert len({o.client_order_id for o in outcome.orders}) == 2


async def test_neither_leg_filled() -> None:
    outcome = await _execute(
        FakeGateway("bullish", "100", "cancelled"), FakeGateway("gateeu", "101", "rejected")
    )
    assert outcome.status is PositionStatus.FAILED
    assert outcome.note == "leg buy bullish: cancelled; leg sell gateeu: rejected (refused)"
    assert outcome.pnl_usdc == 0
    assert outcome.net_bps is None
    assert outcome.api_errors == 1


async def test_missing_leg_completed_late() -> None:
    gateeu = FakeGateway("gateeu", "101", "cancelled", "filled")
    outcome = await _execute(FakeGateway("bullish", "100"), gateeu)
    assert outcome.status is PositionStatus.COMPLETED_LATE
    assert [r.role for r in gateeu.requests] == ["leg", "complete"]
    assert outcome.note == "gateeu leg completed late"
    assert outcome.leg_alone
    assert outcome.pnl_usdc == D("0.5")


async def test_bought_leg_undone() -> None:
    bullish = FakeGateway("bullish", "100", "filled", "filled")
    gateeu = FakeGateway("gateeu", "101", "cancelled")
    outcome = await _execute(bullish, gateeu)
    assert outcome.status is PositionStatus.UNDONE
    assert [(r.role, r.side) for r in bullish.requests] == [
        ("leg", Side.BUY),
        ("undo", Side.SELL),
    ]
    assert bullish.requests[1].quantity == D("0.5")
    assert outcome.leg_alone
    assert outcome.pnl_usdc == 0  # bought and sold back at 100, no fee in the fake
    assert outcome.cost_usdc == D(50)  # the undo is not part of the cost


async def test_sold_leg_bought_back_for_its_usdc() -> None:
    bullish = FakeGateway("bullish", "100", "cancelled")
    gateeu = FakeGateway("gateeu", "101", "filled", "filled")
    outcome = await _execute(bullish, gateeu)
    assert outcome.status is PositionStatus.UNDONE
    undo = gateeu.requests[1]
    assert (undo.role, undo.side, undo.quantity, undo.quote) == (
        "undo",
        Side.BUY,
        D("0.5"),
        D("50.5"),
    )


async def test_unsettled_orders_leave_the_position_unresolved() -> None:
    partial = await _execute(
        FakeGateway("bullish", "100", "partially_filled"), FakeGateway("gateeu", "101")
    )
    assert partial.status is PositionStatus.UNRESOLVED
    assert len(partial.orders) == 2  # nothing more is sent
    lost = await _execute(FakeGateway("bullish", "100"), FakeGateway("gateeu", "101", "raise"))
    assert lost.status is PositionStatus.UNRESOLVED
    assert lost.orders[1].status is OrderStatus.UNKNOWN
    assert lost.api_errors == 1


async def test_failed_undo_is_unresolved() -> None:
    outcome = await _execute(
        FakeGateway("bullish", "100", "filled", "rejected"),
        FakeGateway("gateeu", "101", "cancelled"),
    )
    assert outcome.status is PositionStatus.UNRESOLVED
    assert outcome.note.endswith("undo sell bullish: rejected (refused)")


async def test_nothing_to_undo_below_the_quantity_step() -> None:
    outcome = await _execute(
        FakeGateway("bullish", "100"), FakeGateway("gateeu", "101", "cancelled"), quantity="0.0005"
    )
    assert outcome.status is PositionStatus.UNRESOLVED
    assert outcome.note.startswith("cannot undo: ")
