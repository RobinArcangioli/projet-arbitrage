"""Phase 2 ledger: balances, positions, orders and fills (migration 0003, D38), and the
events of the execution link (migration 0004, D39).

Plain statements on an ``asyncpg`` connection, one call per event. The execution code
(milestone 2.3) writes after sending, never before: the database never delays an order.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

import asyncpg

POSITION_STATUSES = frozenset({"open", "complete", "completed_late", "undone", "failed"})
EVENT_KINDS = frozenset(
    {"start", "stop", "resume", "pause", "balance_gap", "blocked", "daily_report"}
)
ORDER_STATUSES = frozenset(
    {"sent", "open", "filled", "partially_filled", "cancelled", "rejected", "unknown"}
)


class BalanceLike(Protocol):
    @property
    def asset(self) -> str: ...

    @property
    def free(self) -> Decimal: ...

    @property
    def locked(self) -> Decimal: ...


@dataclass(frozen=True, slots=True)
class PositionOpened:
    symbol: str
    buy_exchange: str
    sell_exchange: str
    quantity: Decimal
    decided_at: datetime
    detected_net_bps: Decimal
    detected_buy_vwap: Decimal
    detected_sell_vwap: Decimal


@dataclass(frozen=True, slots=True)
class OrderSent:
    position_id: int
    role: str  # leg, complete, undo
    exchange: str
    symbol: str
    side: str  # buy, sell
    client_order_id: str
    sent_at: datetime
    requested_quantity: Decimal | None = None
    requested_quote: Decimal | None = None
    order_type: str = "market"


@dataclass(frozen=True, slots=True)
class OrderState:
    status: str
    exchange_order_id: str | None = None
    acknowledged_at: datetime | None = None
    finished_at: datetime | None = None
    filled_quantity: Decimal | None = None
    filled_quote: Decimal | None = None
    average_price: Decimal | None = None
    fee: Decimal | None = None
    fee_currency: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Fill:
    exchange_trade_id: str
    filled_at: datetime
    price: Decimal
    quantity: Decimal
    fee: Decimal
    fee_currency: str
    is_taker: bool | None = None


async def record_balances(
    conn: asyncpg.Connection,
    exchange: str,
    balances: Iterable[BalanceLike],
    *,
    read_at: datetime,
    source: str,
) -> int:
    """Insert one row per asset; return the number of rows."""
    rows = [(read_at, exchange, b.asset, b.free, b.locked, source) for b in balances]
    await conn.executemany(
        "INSERT INTO exec_balances (read_at, exchange, asset, free, locked, source)"
        " VALUES ($1, $2, $3, $4, $5, $6)",
        rows,
    )
    return len(rows)


async def open_position(conn: asyncpg.Connection, position: PositionOpened) -> int:
    position_id: int = await conn.fetchval(
        "INSERT INTO exec_positions (symbol, buy_exchange, sell_exchange, quantity,"
        " decided_at, detected_net_bps, detected_buy_vwap, detected_sell_vwap)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
        position.symbol,
        position.buy_exchange,
        position.sell_exchange,
        position.quantity,
        position.decided_at,
        position.detected_net_bps,
        position.detected_buy_vwap,
        position.detected_sell_vwap,
    )
    return position_id


async def record_order(conn: asyncpg.Connection, order: OrderSent) -> int:
    if (order.requested_quantity is None) == (order.requested_quote is None):
        raise ValueError("an order requests either a quantity or a quote amount")
    order_id: int = await conn.fetchval(
        "INSERT INTO exec_orders (position_id, role, exchange, symbol, side, order_type,"
        " requested_quantity, requested_quote, client_order_id, sent_at)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING id",
        order.position_id,
        order.role,
        order.exchange,
        order.symbol,
        order.side,
        order.order_type,
        order.requested_quantity,
        order.requested_quote,
        order.client_order_id,
        order.sent_at,
    )
    return order_id


async def update_order(conn: asyncpg.Connection, order_id: int, state: OrderState) -> None:
    """Set the order's state; fields left None keep their stored value."""
    if state.status not in ORDER_STATUSES:
        raise ValueError(f"unknown order status {state.status!r}")
    await conn.execute(
        "UPDATE exec_orders SET status = $2,"
        " exchange_order_id = COALESCE($3, exchange_order_id),"
        " acknowledged_at = COALESCE($4, acknowledged_at),"
        " finished_at = COALESCE($5, finished_at),"
        " filled_quantity = COALESCE($6, filled_quantity),"
        " filled_quote = COALESCE($7, filled_quote),"
        " average_price = COALESCE($8, average_price),"
        " fee = COALESCE($9, fee),"
        " fee_currency = COALESCE($10, fee_currency),"
        " error = COALESCE($11, error)"
        " WHERE id = $1",
        order_id,
        state.status,
        state.exchange_order_id,
        state.acknowledged_at,
        state.finished_at,
        state.filled_quantity,
        state.filled_quote,
        state.average_price,
        state.fee,
        state.fee_currency,
        state.error,
    )


async def record_fill(conn: asyncpg.Connection, order_id: int, fill: Fill) -> bool:
    """Insert a fill; False when it was already recorded (same exchange trade id)."""
    inserted = await conn.fetchval(
        "INSERT INTO exec_fills (order_id, exchange_trade_id, filled_at, price, quantity,"
        " fee, fee_currency, is_taker) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)"
        " ON CONFLICT (order_id, exchange_trade_id) DO NOTHING RETURNING id",
        order_id,
        fill.exchange_trade_id,
        fill.filled_at,
        fill.price,
        fill.quantity,
        fill.fee,
        fill.fee_currency,
        fill.is_taker,
    )
    return inserted is not None


async def close_position(
    conn: asyncpg.Connection,
    position_id: int,
    *,
    status: str,
    closed_at: datetime,
    realised_net_bps: Decimal | None = None,
    realised_pnl_usdc: Decimal | None = None,
    note: str | None = None,
) -> None:
    if status not in POSITION_STATUSES - {"open"}:
        raise ValueError(f"cannot close a position as {status!r}")
    await conn.execute(
        "UPDATE exec_positions SET status = $2, closed_at = $3, realised_net_bps = $4,"
        " realised_pnl_usdc = $5, note = $6 WHERE id = $1",
        position_id,
        status,
        closed_at,
        realised_net_bps,
        realised_pnl_usdc,
        note,
    )


async def record_event(conn: asyncpg.Connection, kind: str, detail: str, *, at: datetime) -> None:
    if kind not in EVENT_KINDS:
        raise ValueError(f"unknown event kind {kind!r}")
    await conn.execute(
        "INSERT INTO exec_events (at, kind, detail) VALUES ($1, $2, $3)", at, kind, detail
    )


async def last_stop_or_resume(conn: asyncpg.Connection) -> tuple[str, str] | None:
    """The latest kill switch change: ("stop", reason) or ("resume", ...); None if none."""
    row = await conn.fetchrow(
        "SELECT kind, detail FROM exec_events WHERE kind IN ('stop', 'resume')"
        " ORDER BY at DESC, id DESC LIMIT 1"
    )
    return None if row is None else (row["kind"], row["detail"])


async def open_position_ids(conn: asyncpg.Connection) -> list[int]:
    """Positions never closed: unresolved, or interrupted by a crash."""
    rows = await conn.fetch("SELECT id FROM exec_positions WHERE status = 'open' ORDER BY id")
    return [row["id"] for row in rows]


async def leg_alone_times(conn: asyncpg.Connection, since: datetime) -> list[datetime]:
    """Closing times of the positions whose leg was left alone, since ``since``."""
    rows = await conn.fetch(
        "SELECT closed_at FROM exec_positions WHERE status IN ('completed_late', 'undone')"
        " AND closed_at >= $1 ORDER BY closed_at",
        since,
    )
    return [row["closed_at"] for row in rows]


async def realised_pnl(conn: asyncpg.Connection, since: datetime) -> Decimal:
    """Sum of the realised results of the positions closed since ``since``."""
    value = await conn.fetchval(
        "SELECT COALESCE(SUM(realised_pnl_usdc), 0) FROM exec_positions WHERE closed_at >= $1",
        since,
    )
    return Decimal(value)


async def note_position(conn: asyncpg.Connection, position_id: int, note: str) -> None:
    await conn.execute("UPDATE exec_positions SET note = $2 WHERE id = $1", position_id, note)


async def last_event(conn: asyncpg.Connection, kind: str) -> tuple[datetime, str] | None:
    row = await conn.fetchrow(
        "SELECT at, detail FROM exec_events WHERE kind = $1 ORDER BY at DESC, id DESC LIMIT 1",
        kind,
    )
    return None if row is None else (row["at"], row["detail"])


async def settle_open_positions(conn: asyncpg.Connection, *, closed_at: datetime) -> list[int]:
    """Close every open position as ``failed`` (the owner settled them; ``/resume``)."""
    rows = await conn.fetch(
        "UPDATE exec_positions SET status = 'failed', closed_at = $1,"
        " note = COALESCE(note || '; ', '') || 'settled by the owner (/resume)'"
        " WHERE status = 'open' RETURNING id",
        closed_at,
    )
    return [row["id"] for row in rows]
