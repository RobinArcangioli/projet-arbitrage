"""Writes a position's outcome to the ledger (``storage/ledger.py``), in one transaction,
after the orders: the database never delays an order (D38)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import asyncpg

from arbitrage.execution.orders import OrderResult
from arbitrage.execution.position import PositionOutcome, PositionStatus
from arbitrage.storage.ledger import (
    Fill,
    OrderSent,
    OrderState,
    PositionOpened,
    close_position,
    note_position,
    open_position,
    record_fill,
    record_order,
    update_order,
)


def utc(at_ns: int) -> datetime:
    return datetime.fromtimestamp(at_ns / 1e9, tz=UTC)


def _utc_or_none(at_ns: int | None) -> datetime | None:
    return None if at_ns is None else utc(at_ns)


def _fee(order: OrderResult) -> tuple[Decimal | None, str | None]:
    """Total fee of the order when charged in one currency."""
    currencies = {f.fee_currency for f in order.fills}
    if len(currencies) != 1:
        return None, None
    return sum((f.fee for f in order.fills), Decimal(0)), currencies.pop()


async def write_outcome(conn: asyncpg.Connection, outcome: PositionOutcome) -> int:
    """Record the position, its orders and their fills; return the position id. An
    unresolved position stays ``open``."""
    plan = outcome.plan
    economics = plan.economics
    async with conn.transaction():
        position_id = await open_position(
            conn,
            PositionOpened(
                symbol=plan.symbol,
                buy_exchange=plan.buy_exchange,
                sell_exchange=plan.sell_exchange,
                quantity=plan.quantity,
                decided_at=utc(plan.decided_utc_ns),
                detected_net_bps=economics.net_bps,
                detected_buy_vwap=economics.buy.vwap,
                detected_sell_vwap=economics.sell.vwap,
            ),
        )
        for order in outcome.orders:
            order_id = await record_order(
                conn,
                OrderSent(
                    position_id=position_id,
                    role=order.request.role,
                    exchange=order.exchange.value,
                    symbol=order.symbol,
                    side=order.request.side.value,
                    client_order_id=order.client_order_id,
                    sent_at=utc(order.sent_utc_ns),
                    requested_quantity=None
                    if order.requested_quote is not None
                    else order.request.quantity,
                    requested_quote=order.requested_quote,
                ),
            )
            fee, fee_currency = _fee(order)
            await update_order(
                conn,
                order_id,
                OrderState(
                    status=order.status.value,
                    exchange_order_id=order.exchange_order_id,
                    acknowledged_at=_utc_or_none(order.acknowledged_utc_ns),
                    finished_at=_utc_or_none(order.finished_utc_ns),
                    filled_quantity=order.filled_quantity if order.fills else None,
                    filled_quote=order.filled_quote if order.fills else None,
                    average_price=order.average_price,
                    fee=fee,
                    fee_currency=fee_currency,
                    error=order.error or None,
                ),
            )
            finished = order.finished_utc_ns or outcome.finished_utc_ns
            for f in order.fills:
                await record_fill(
                    conn,
                    order_id,
                    Fill(
                        exchange_trade_id=f.trade_id,
                        filled_at=utc(f.at_utc_ms * 1_000_000 if f.at_utc_ms else finished),
                        price=f.price,
                        quantity=f.quantity,
                        fee=f.fee,
                        fee_currency=f.fee_currency,
                        is_taker=f.is_taker,
                    ),
                )
        if outcome.status is PositionStatus.UNRESOLVED:
            await note_position(conn, position_id, f"unresolved: {outcome.note}")
        else:
            await close_position(
                conn,
                position_id,
                status=outcome.status.value,
                closed_at=utc(outcome.finished_utc_ns),
                realised_net_bps=outcome.net_bps,
                realised_pnl_usdc=outcome.pnl_usdc,
                note=outcome.note or None,
            )
    return position_id
