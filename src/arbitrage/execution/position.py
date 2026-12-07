"""One position: both legs sent at once, then the leg left alone handled (milestone 2.3,
D37, D39).

* Both legs filled: ``complete``.
* Neither filled (fill-or-kill not possible, or refused): ``failed``, nothing to undo.
* One leg filled, the other not: the missing leg is sent again at once (``complete``
  order). Filled: ``completed_late``. Otherwise the filled leg is undone on its exchange
  (``undo`` order): ``undone``.
* An order partly filled, or in an unknown state, or an undo that fails: ``unresolved``.
  The engine then stops the link; the position stays ``open`` in the ledger until the
  owner settles it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum

from arbitrage.clock import Clock
from arbitrage.engine.types import BPS
from arbitrage.execution.decision import Plan
from arbitrage.execution.orders import (
    ClientOrderIds,
    OrderGateway,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Side,
    place_order,
)

_ZERO = Decimal(0)
_UNSETTLED = (OrderStatus.PARTIALLY_FILLED, OrderStatus.UNKNOWN)


class PositionStatus(StrEnum):
    COMPLETE = "complete"
    COMPLETED_LATE = "completed_late"
    UNDONE = "undone"
    FAILED = "failed"
    UNRESOLVED = "unresolved"  # stays "open" in the ledger


@dataclass(frozen=True, slots=True)
class PositionOutcome:
    plan: Plan
    status: PositionStatus
    orders: tuple[OrderResult, ...]
    note: str
    finished_utc_ns: int

    @property
    def leg_alone(self) -> bool:
        return self.status in (PositionStatus.COMPLETED_LATE, PositionStatus.UNDONE)

    @property
    def api_errors(self) -> int:
        failed = (OrderStatus.REJECTED, OrderStatus.UNKNOWN)
        return sum(1 for o in self.orders if o.status in failed)

    @property
    def pnl_usdc(self) -> Decimal:
        """Change of USDC plus the asset's change valued at the sell price, fees included."""
        asset = usdc = _ZERO
        for order in self.orders:
            a, u = order.deltas()
            asset += a
            usdc += u
        return usdc + asset * self._valuation_price()

    @property
    def cost_usdc(self) -> Decimal:
        """USDC spent by the buy leg (and its completion)."""
        buys = [o for o in self.orders if o.request.side is Side.BUY and o.request.role != "undo"]
        return sum((-o.deltas()[1] for o in buys), _ZERO)

    @property
    def net_bps(self) -> Decimal | None:
        cost = self.cost_usdc
        return self.pnl_usdc / cost * BPS if cost > 0 else None

    def _valuation_price(self) -> Decimal:
        sells = [o for o in self.orders if o.request.side is Side.SELL and o.fills]
        if sells:
            quantity = sum((o.filled_quantity for o in sells), _ZERO)
            if quantity > 0:
                return sum((o.filled_quote for o in sells), _ZERO) / quantity
        return self.plan.economics.sell.vwap


FloorQuantity = Callable[[str, Decimal], Decimal]


async def execute_position(
    plan: Plan,
    gateways: Mapping[str, OrderGateway],
    ids: ClientOrderIds,
    clock: Clock,
    floor_quantity: FloorQuantity,
) -> PositionOutcome:
    """Send both legs at once and settle a leg left alone. Never raises."""
    buy_request = OrderRequest(Side.BUY, plan.quantity, quote=plan.buy_quote)
    sell_request = OrderRequest(Side.SELL, plan.quantity)
    buy, sell = await asyncio.gather(
        place_order(gateways[plan.buy_exchange], buy_request, ids.next(), clock),
        place_order(gateways[plan.sell_exchange], sell_request, ids.next(), clock),
    )
    orders = [buy, sell]

    def outcome(status: PositionStatus, note: str) -> PositionOutcome:
        return PositionOutcome(plan, status, tuple(orders), note, clock.time_ns())

    if any(o.status in _UNSETTLED for o in orders):
        return outcome(PositionStatus.UNRESOLVED, _describe(orders))
    if buy.filled and sell.filled:
        return outcome(PositionStatus.COMPLETE, "")
    if not buy.filled and not sell.filled:
        return outcome(PositionStatus.FAILED, _describe(orders))

    filled, missing = (buy, sell) if buy.filled else (sell, buy)
    retry = await place_order(
        gateways[missing.exchange.value],
        replace(missing.request, role="complete"),
        ids.next(),
        clock,
    )
    orders.append(retry)
    if retry.filled:
        note = f"{missing.exchange.value} leg completed late"
        return outcome(PositionStatus.COMPLETED_LATE, note)
    if retry.status in _UNSETTLED:
        return outcome(PositionStatus.UNRESOLVED, _describe(orders))

    undo_request = _undo_request(filled, floor_quantity)
    if undo_request is None:
        return outcome(PositionStatus.UNRESOLVED, f"cannot undo: {_describe(orders)}")
    undo = await place_order(gateways[filled.exchange.value], undo_request, ids.next(), clock)
    orders.append(undo)
    if undo.filled:
        return outcome(PositionStatus.UNDONE, f"{filled.exchange.value} leg undone")
    return outcome(PositionStatus.UNRESOLVED, _describe(orders))


def _undo_request(filled: OrderResult, floor_quantity: FloorQuantity) -> OrderRequest | None:
    """Reverse a filled leg on its own exchange."""
    exchange = filled.exchange.value
    asset_delta, usdc_delta = filled.deltas()
    if filled.request.side is Side.BUY:
        # Sell what was received (net of a fee charged in the asset).
        quantity = floor_quantity(exchange, asset_delta)
        if quantity <= 0:
            return None
        return OrderRequest(Side.SELL, quantity, role="undo")
    # Buy back what was sold, for the USDC it brought.
    quantity = filled.filled_quantity
    if quantity <= 0:
        return None
    return OrderRequest(Side.BUY, quantity, quote=usdc_delta, role="undo")


def _describe(orders: list[OrderResult]) -> str:
    return "; ".join(
        f"{o.request.role} {o.request.side.value} {o.exchange.value}: {o.status.value}"
        + (f" ({o.error})" if o.error else "")
        for o in orders
    )
