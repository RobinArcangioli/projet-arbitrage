"""Market orders on the execution exchanges (milestone 2.3, D39): the only module that
sends orders, and only through a gateway built in ``app.mode`` ``live``.

A gateway sends one market order, follows it to its final state and reads its fills. It
never raises for an exchange answer: a refusal is ``REJECTED``, an order whose state stays
unknown is ``UNKNOWN`` (the caller then stops the link). Orders are fill-or-kill: filled in
full at once, or not at all.

Sources (read 2026-12-07):
  * Gate EU, https://www.gate.com/en-eu/docs/developers/apiv4/en/
      - POST /spot/orders: ``text`` "prefixed with t-", "no longer than 28 bytes without
        t- prefix", 0-9 A-Z a-z _ - .; ``type`` market; ``amount`` "side: buy refers to
        quote currency", "side: sell refers to base currency"; ``time_in_force`` "Only ioc
        and fok are supported when type=market", fok "fill either completely or none";
        ``action_mode`` FULL (default) answers with the order: ``status`` open, closed
        ("filled"), cancelled; ``finish_as``; ``left``; ``filled_amount``;
        ``filled_total`` ("Total filled in quote currency"); ``avg_deal_price``.
      - GET /spot/orders/{order_id} ``currency_pair``: "Order ID returned, or user custom
        ID (i.e., text field)", the custom ID while the order is open and "within 1 hour
        after the end of the order".
      - GET /spot/my_trades ``currency_pair``, ``order_id``: ``id``, ``create_time_ms``,
        ``amount``, ``price``, ``role``, ``fee``, ``fee_currency``.
  * Bullish, https://docs.exchange.bullish.com/rest/
      - POST /trading-api/v2/orders (api/create-order-v-2): ``commandType``
        V3CreateOrder, ``clientOrderId`` "Unique numeric (i64) identifier ... expressed as
        a string value" without leading zeros (general/numeric-identifier-constraints),
        ``symbol``, ``type`` MARKET, ``side`` BUY / SELL, ``quantity`` (required),
        ``timeInForce`` FOK "if the order cannot immediately be filled in full it is
        canceled" (general/order-type), ``allowBorrow``, ``tradingAccountId``. The answer
        only acknowledges (``orderId``): "To check the current status of the order, query
        Get Order by ID".
      - GET /trading-api/v2/orders/:orderId ``tradingAccountId`` (api/get-order-by-id-v-2):
        ``status`` OPEN, CLOSED, CANCELLED, REJECTED (api/get-orders-v-2),
        ``statusReason``, ``quantity``, ``quantityFilled``, ``averageFillPrice``.
      - GET /trading-api/v2/orders ``clientOrderId``, ``tradingAccountId``
        (api/get-orders-v-2).
      - GET /trading-api/v1/trades ``orderId``, ``tradingAccountId`` (api/get-trades):
        ``tradeId``, ``price``, ``quantity``, ``baseFee``, ``quoteFee``, ``isTaker``,
        ``createdAtTimestamp``; "Only the last 24 hours".
      - 50 requests per second per category of private endpoints (general/rate-limits).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Protocol

import ccxt.async_support as ccxt

from arbitrage.clock import Clock
from arbitrage.config import REFERENCE_CURRENCY, ExchangeId
from arbitrage.execution.accounts import primary_trading_account
from arbitrage.logs import get_logger, redact

_log = get_logger(__name__)

_ZERO = Decimal(0)
_CENT = Decimal("0.01")
POLL_INTERVAL_S = 0.1  # 10 requests per second at most, far below 50 (Bullish)
FILL_READS = 6  # fills read up to this many times while they catch up with the order
LOOKUP_DELAY_S = 1.0  # before looking for an order whose sending failed

Sleep = Callable[[float], Awaitable[None]]


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderStatus(StrEnum):
    """Final state of an order (values of ``exec_orders.status``)."""

    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"  # not expected with fill-or-kill
    CANCELLED = "cancelled"  # not filled: fill-or-kill not possible
    REJECTED = "rejected"  # refused, or never placed
    UNKNOWN = "unknown"  # state not known within the timeout


@dataclass(frozen=True, slots=True)
class OrderRequest:
    side: Side
    quantity: Decimal  # asset quantity
    # Gate EU market buy: the USDC to spend (the quantity's equivalent, D37).
    quote: Decimal | None = None
    role: str = "leg"  # leg, complete, undo


@dataclass(frozen=True, slots=True)
class TradeFill:
    trade_id: str
    at_utc_ms: int | None  # exchange time
    price: Decimal
    quantity: Decimal  # asset
    fee: Decimal
    fee_currency: str
    is_taker: bool | None = None

    @property
    def quote(self) -> Decimal:
        return self.price * self.quantity


@dataclass(frozen=True, slots=True)
class OrderResult:
    exchange: ExchangeId
    symbol: str
    request: OrderRequest
    client_order_id: str
    status: OrderStatus
    sent_utc_ns: int
    exchange_order_id: str | None = None
    acknowledged_utc_ns: int | None = None  # answer to the order received
    finished_utc_ns: int | None = None  # final state known
    fills: tuple[TradeFill, ...] = ()
    average_price: Decimal | None = None
    error: str | None = None
    # USDC amount sent instead of the quantity (Gate EU market buy).
    requested_quote: Decimal | None = None

    @property
    def filled(self) -> bool:
        return self.status is OrderStatus.FILLED

    @property
    def filled_quantity(self) -> Decimal:
        return sum((f.quantity for f in self.fills), _ZERO)

    @property
    def filled_quote(self) -> Decimal:
        return sum((f.quote for f in self.fills), _ZERO)

    @property
    def asset(self) -> str:
        return self.symbol.partition("/")[0]

    def deltas(self) -> tuple[Decimal, Decimal]:
        """Change of the (asset, USDC) balances from the fills, fees included."""
        asset_delta = usdc_delta = _ZERO
        sign = 1 if self.request.side is Side.BUY else -1
        for f in self.fills:
            asset_delta += sign * f.quantity
            usdc_delta -= sign * f.quote
            if f.fee_currency == self.asset:
                asset_delta -= f.fee
            elif f.fee_currency == REFERENCE_CURRENCY:
                usdc_delta -= f.fee
        return asset_delta, usdc_delta


class OrderGateway(Protocol):
    exchange: ExchangeId

    async def place(self, request: OrderRequest, client_order_id: str) -> OrderResult: ...

    async def refresh_session(self) -> None: ...

    async def close(self) -> None: ...


class ClientOrderIds:
    """Numeric ids, increasing, without leading zero (Bullish) and short enough for Gate
    EU's ``text`` (17 digits): microseconds since the epoch and a sequence digit."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._last = 0
        self._sequence = itertools.count()

    def next(self) -> str:
        value = max(self._clock.time_ns() // 1000 * 10 + next(self._sequence) % 10, self._last + 1)
        self._last = value
        return str(value)


def _decimal(payload: Mapping[str, Any], name: str) -> Decimal | None:
    value = payload.get(name)
    if value is None or value == "" or isinstance(value, bool):
        return None
    return Decimal(str(value))


def _error_text(exc: BaseException) -> str:
    return redact(f"{type(exc).__name__}: {exc}")[:500]


class _Gateway:
    """Common flow: send, follow to the final state, read the fills."""

    exchange: ExchangeId

    def __init__(
        self,
        ccxt_exchange: Any,
        symbol: str,
        clock: Clock,
        *,
        timeout_s: float,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._ex = ccxt_exchange
        self._symbol = symbol
        self._asset = symbol.partition("/")[0]
        self._clock = clock
        self._timeout_ns = int(timeout_s * 1e9)
        self._sleep = sleep
        self._market_id: str | None = None

    async def close(self) -> None:
        await self._ex.close()

    async def refresh_session(self) -> None:
        return None

    async def _market(self) -> str:
        if self._market_id is None:
            await self._ex.load_markets()
            self._market_id = str(self._ex.market_id(self._symbol))
        return self._market_id

    def _warn(self, event: str, exc: BaseException) -> None:
        _log.warning(event, exchange=self.exchange.value, error=_error_text(exc))

    def _result(
        self, request: OrderRequest, client_order_id: str, sent: int, **fields: Any
    ) -> OrderResult:
        return OrderResult(
            exchange=self.exchange,
            symbol=self._symbol,
            request=request,
            client_order_id=client_order_id,
            sent_utc_ns=sent,
            requested_quote=self._requested_quote(request),
            **fields,
        )

    def _requested_quote(self, request: OrderRequest) -> Decimal | None:
        return None


# -- Gate EU ---------------------------------------------------------------------------


def gate_order_body(pair_id: str, request: OrderRequest, client_order_id: str) -> dict[str, Any]:
    """POST /spot/orders body of a fill-or-kill market order."""
    if request.side is Side.BUY:
        if request.quote is None or request.quote <= 0:
            raise ValueError("a Gate EU market buy needs its USDC amount")
        amount = gate_quote_amount(request.quote)
    else:
        amount = request.quantity
    return {
        "text": f"t-{client_order_id}",
        "currency_pair": pair_id,
        "type": "market",
        "account": "spot",
        "side": request.side.value,
        "amount": format(amount, "f"),
        "time_in_force": "fok",
    }


def gate_quote_amount(quote: Decimal) -> Decimal:
    """USDC amount of a market buy, to the cent."""
    return quote.quantize(_CENT, rounding=ROUND_HALF_UP)


def gate_order_state(order: Mapping[str, Any]) -> OrderStatus | None:
    """Final status of a Gate EU order; None while it is open."""
    status = order.get("status")
    if status == "open":
        return None
    filled_total = _decimal(order, "filled_total") or _ZERO
    if status == "closed":
        return OrderStatus.FILLED
    if status == "cancelled":
        return OrderStatus.PARTIALLY_FILLED if filled_total > 0 else OrderStatus.CANCELLED
    return OrderStatus.UNKNOWN


def parse_gate_fills(rows: Iterable[Mapping[str, Any]]) -> tuple[TradeFill, ...]:
    fills = []
    for r in rows:
        at = r.get("create_time_ms")
        fills.append(
            TradeFill(
                trade_id=str(r["id"]),
                at_utc_ms=int(Decimal(str(at))) if at not in (None, "") else None,
                price=Decimal(str(r["price"])),
                quantity=Decimal(str(r["amount"])),
                fee=_decimal(r, "fee") or _ZERO,
                fee_currency=str(r.get("fee_currency") or REFERENCE_CURRENCY),
                is_taker=None if r.get("role") is None else r.get("role") == "taker",
            )
        )
    return tuple(fills)


class GateEuOrders(_Gateway):
    exchange = ExchangeId.GATEEU

    def _requested_quote(self, request: OrderRequest) -> Decimal | None:
        if request.side is Side.BUY and request.quote is not None:
            return gate_quote_amount(request.quote)
        return None

    async def place(self, request: OrderRequest, client_order_id: str) -> OrderResult:
        pair_id = await self._market()
        body = gate_order_body(pair_id, request, client_order_id)
        sent = self._clock.time_ns()
        try:
            order: Mapping[str, Any] = await self._ex.private_spot_post_orders(body)
        except ccxt.NetworkError as exc:
            # The order may have reached the exchange: look for it by its custom id.
            await self._sleep(LOOKUP_DELAY_S)
            found = await self._lookup(pair_id, f"t-{client_order_id}")
            if found is None:
                return self._result(
                    request,
                    client_order_id,
                    sent,
                    status=OrderStatus.REJECTED,
                    finished_utc_ns=self._clock.time_ns(),
                    error=f"not placed: {_error_text(exc)}",
                )
            order = found
        except ccxt.BaseError as exc:
            return self._result(
                request,
                client_order_id,
                sent,
                status=OrderStatus.REJECTED,
                acknowledged_utc_ns=self._clock.time_ns(),
                finished_utc_ns=self._clock.time_ns(),
                error=_error_text(exc),
            )
        acknowledged = self._clock.time_ns()
        order_id = str(order.get("id"))
        status = gate_order_state(order)
        while status is None and self._clock.time_ns() - sent < self._timeout_ns:
            await self._sleep(POLL_INTERVAL_S)
            try:
                order = await self._ex.private_spot_get_orders_order_id(
                    {"order_id": order_id, "currency_pair": pair_id}
                )
                status = gate_order_state(order)
            except ccxt.BaseError as exc:
                self._warn("order_poll_failed", exc)
        finished = self._clock.time_ns()
        if status is None:
            status = OrderStatus.UNKNOWN
        fills: tuple[TradeFill, ...] = ()
        if status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED, OrderStatus.UNKNOWN):
            fills = await self._fills(pair_id, order_id, _decimal(order, "filled_amount"))
        return self._result(
            request,
            client_order_id,
            sent,
            status=status,
            exchange_order_id=order_id,
            acknowledged_utc_ns=acknowledged,
            finished_utc_ns=finished,
            fills=fills,
            average_price=_decimal(order, "avg_deal_price"),
            error=None if status is OrderStatus.FILLED else str(order.get("finish_as") or ""),
        )

    async def _lookup(self, pair_id: str, order_id: str) -> Mapping[str, Any] | None:
        for _ in range(3):
            try:
                found: Mapping[str, Any] = await self._ex.private_spot_get_orders_order_id(
                    {"order_id": order_id, "currency_pair": pair_id}
                )
                return found
            except ccxt.OrderNotFound:
                return None
            except ccxt.BaseError as exc:
                self._warn("order_lookup_failed", exc)
                await self._sleep(LOOKUP_DELAY_S)
        raise _LookupFailedError(order_id)

    async def _fills(
        self, pair_id: str, order_id: str, expected: Decimal | None
    ) -> tuple[TradeFill, ...]:
        fills: tuple[TradeFill, ...] = ()
        for attempt in range(FILL_READS):
            try:
                fills = parse_gate_fills(
                    await self._ex.private_spot_get_my_trades(
                        {"currency_pair": pair_id, "order_id": order_id}
                    )
                )
            except ccxt.BaseError as exc:
                self._warn("fills_read_failed", exc)
            total = sum((f.quantity for f in fills), _ZERO)
            if fills and (expected is None or total >= expected):
                break
            if attempt < FILL_READS - 1:
                await self._sleep(POLL_INTERVAL_S * 2)
        return fills


# -- Bullish ---------------------------------------------------------------------------


def bullish_order_body(
    market_id: str, account_id: str, request: OrderRequest, client_order_id: str
) -> dict[str, Any]:
    """POST /trading-api/v2/orders body of a fill-or-kill market order."""
    return {
        "commandType": "V3CreateOrder",
        "clientOrderId": client_order_id,
        "symbol": market_id,
        "type": "MARKET",
        "side": request.side.value.upper(),
        "quantity": format(request.quantity, "f"),
        "timeInForce": "FOK",
        "allowBorrow": False,
        "tradingAccountId": account_id,
    }


def bullish_order_state(order: Mapping[str, Any]) -> OrderStatus | None:
    """Final status of a Bullish order; None while it is open."""
    status = order.get("status")
    if status == "OPEN":
        return None
    filled = _decimal(order, "quantityFilled") or _ZERO
    quantity = _decimal(order, "quantity")
    if status == "CLOSED":
        if quantity is not None and filled < quantity:
            return OrderStatus.PARTIALLY_FILLED
        return OrderStatus.FILLED
    if status == "CANCELLED":
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.CANCELLED
    if status == "REJECTED":
        return OrderStatus.REJECTED
    return OrderStatus.UNKNOWN


def parse_bullish_fills(rows: Iterable[Mapping[str, Any]], asset: str) -> tuple[TradeFill, ...]:
    fills = []
    for r in rows:
        price = Decimal(str(r["price"]))
        base_fee = _decimal(r, "baseFee") or _ZERO
        quote_fee = _decimal(r, "quoteFee") or _ZERO
        if base_fee and not quote_fee:
            fee, currency = base_fee, asset
        else:  # both charged (not expected): the base part valued at the trade price
            fee, currency = quote_fee + base_fee * price, REFERENCE_CURRENCY
        at = r.get("createdAtTimestamp")
        taker = r.get("isTaker")
        fills.append(
            TradeFill(
                trade_id=str(r["tradeId"]),
                at_utc_ms=int(str(at)) if at not in (None, "") else None,
                price=price,
                quantity=Decimal(str(r["quantity"])),
                fee=fee,
                fee_currency=currency,
                is_taker=None if taker is None else str(taker).lower() == "true",
            )
        )
    return tuple(fills)


class BullishOrders(_Gateway):
    exchange = ExchangeId.BULLISH

    # A JWT "is valid for 24 hours" (authentication); renewed well before.
    SESSION_MAX_AGE_NS = 12 * 3600 * 10**9

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._account_id: str | None = None
        self._signed_in_mono_ns: int | None = None

    async def refresh_session(self) -> None:
        """Sign in again when the JWT is old (called between positions, never before an
        order)."""
        now = time.monotonic_ns()
        signed_in = self._signed_in_mono_ns
        if signed_in is None or now - signed_in > self.SESSION_MAX_AGE_NS:
            await self._ex.sign_in()
            self._signed_in_mono_ns = now
            if self._account_id is None:
                account = primary_trading_account(
                    await self._ex.private_get_v1_accounts_trading_accounts()
                )
                self._account_id = str(account["tradingAccountId"])

    async def place(self, request: OrderRequest, client_order_id: str) -> OrderResult:
        market_id = await self._market()
        account_id = self._account_id
        if account_id is None:
            raise RuntimeError("Bullish session not opened (refresh_session)")
        body = bullish_order_body(market_id, account_id, request, client_order_id)
        sent = self._clock.time_ns()
        order_id: str | None
        try:
            ack: Mapping[str, Any] = await self._ex.private_post_v2_orders(body)
            order_id = str(ack.get("orderId")) if ack.get("orderId") is not None else None
        except ccxt.NetworkError as exc:
            await self._sleep(LOOKUP_DELAY_S)
            order_id = await self._lookup(account_id, client_order_id)
            if order_id is None:
                return self._result(
                    request,
                    client_order_id,
                    sent,
                    status=OrderStatus.REJECTED,
                    finished_utc_ns=self._clock.time_ns(),
                    error=f"not placed: {_error_text(exc)}",
                )
        except ccxt.BaseError as exc:
            return self._result(
                request,
                client_order_id,
                sent,
                status=OrderStatus.REJECTED,
                acknowledged_utc_ns=self._clock.time_ns(),
                finished_utc_ns=self._clock.time_ns(),
                error=_error_text(exc),
            )
        acknowledged = self._clock.time_ns()
        if order_id is None:
            return self._result(
                request,
                client_order_id,
                sent,
                status=OrderStatus.UNKNOWN,
                acknowledged_utc_ns=acknowledged,
                error="acknowledgement without orderId",
            )
        order: Mapping[str, Any] = {}
        status: OrderStatus | None = None
        while status is None and self._clock.time_ns() - sent < self._timeout_ns:
            try:
                order = await self._ex.private_get_v2_orders_orderid(
                    {"orderId": order_id, "tradingAccountId": account_id}
                )
                status = bullish_order_state(order)
            except ccxt.OrderNotFound:
                pass  # acknowledged, not visible yet
            except ccxt.BaseError as exc:
                self._warn("order_poll_failed", exc)
            if status is None:
                await self._sleep(POLL_INTERVAL_S)
        finished = self._clock.time_ns()
        if status is None:
            status = OrderStatus.UNKNOWN
        fills: tuple[TradeFill, ...] = ()
        if status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED, OrderStatus.UNKNOWN):
            fills = await self._fills(account_id, order_id, _decimal(order, "quantityFilled"))
        error = None
        if status is not OrderStatus.FILLED:
            error = str(order.get("statusReason") or order.get("statusReasonCode") or "")
        return self._result(
            request,
            client_order_id,
            sent,
            status=status,
            exchange_order_id=order_id,
            acknowledged_utc_ns=acknowledged,
            finished_utc_ns=finished,
            fills=fills,
            average_price=_decimal(order, "averageFillPrice"),
            error=error,
        )

    async def _lookup(self, account_id: str, client_order_id: str) -> str | None:
        for _ in range(3):
            try:
                rows = await self._ex.private_get_v2_orders(
                    {"clientOrderId": client_order_id, "tradingAccountId": account_id}
                )
            except ccxt.BaseError as exc:
                self._warn("order_lookup_failed", exc)
                await self._sleep(LOOKUP_DELAY_S)
                continue
            for row in rows or []:
                if str(row.get("clientOrderId")) == client_order_id and row.get("orderId"):
                    return str(row["orderId"])
            return None
        raise _LookupFailedError(client_order_id)

    async def _fills(
        self, account_id: str, order_id: str, expected: Decimal | None
    ) -> tuple[TradeFill, ...]:
        fills: tuple[TradeFill, ...] = ()
        for attempt in range(FILL_READS):
            try:
                fills = parse_bullish_fills(
                    await self._ex.private_get_v1_trades(
                        {"orderId": order_id, "tradingAccountId": account_id}
                    ),
                    self._asset,
                )
            except ccxt.BaseError as exc:
                self._warn("fills_read_failed", exc)
            total = sum((f.quantity for f in fills), _ZERO)
            if fills and (expected is None or total >= expected):
                break
            if attempt < FILL_READS - 1:
                await self._sleep(POLL_INTERVAL_S * 2)
        return fills


class _LookupFailedError(Exception):
    """The order could not be looked up after its sending failed: its state is unknown."""


async def place_order(
    gateway: OrderGateway, request: OrderRequest, client_order_id: str, clock: Clock
) -> OrderResult:
    """``gateway.place`` that never raises: an unexpected failure gives ``UNKNOWN``."""
    sent = clock.time_ns()
    try:
        return await gateway.place(request, client_order_id)
    except Exception as exc:
        _log.exception("order_failed", exchange=gateway.exchange.value, role=request.role)
        symbol = getattr(gateway, "_symbol", "")
        return OrderResult(
            exchange=gateway.exchange,
            symbol=symbol,
            request=request,
            client_order_id=client_order_id,
            status=OrderStatus.UNKNOWN,
            sent_utc_ns=sent,
            error=_error_text(exc),
        )


GATEWAYS: Mapping[ExchangeId, type[GateEuOrders] | type[BullishOrders]] = {
    ExchangeId.GATEEU: GateEuOrders,
    ExchangeId.BULLISH: BullishOrders,
}
