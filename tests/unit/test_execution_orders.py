"""Order gateways (milestone 2.3): documented bodies and answers, and the flows on a fake
ccxt instance (no network, no key)."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import ccxt.async_support as ccxt
import pytest

from arbitrage.config import ExchangeId
from arbitrage.execution.orders import (
    BullishOrders,
    ClientOrderIds,
    GateEuOrders,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Side,
    TradeFill,
    bullish_order_body,
    bullish_order_state,
    gate_order_body,
    gate_order_state,
    parse_bullish_fills,
    parse_gate_fills,
    place_order,
)
from tests.helpers import FakeTime

BUY = OrderRequest(Side.BUY, Decimal("0.826"), quote=Decimal("49.9567"))
SELL = OrderRequest(Side.SELL, Decimal("0.826"))

# Shapes of the documented answers (fields as documented; values made up).
GATE_FILLED = {
    "id": "12332324",
    "text": "t-17000000000000000",
    "status": "closed",
    "type": "market",
    "side": "buy",
    "amount": "49.96",
    "left": "0",
    "filled_amount": "0.826",
    "filled_total": "49.96",
    "avg_deal_price": "60.48",
    "fee": "0.000826",
    "fee_currency": "SOL",
    "finish_as": "filled",
}
GATE_NOT_FILLED = {**GATE_FILLED, "status": "cancelled", "filled_total": "0", "finish_as": "fok"}
GATE_TRADES = [
    {
        "id": "1232893232",
        "create_time_ms": "1700000000123.456",
        "order_id": "12332324",
        "side": "buy",
        "role": "taker",
        "amount": "0.826",
        "price": "60.48",
        "fee": "0.000826",
        "fee_currency": "SOL",
    }
]
BULLISH_ACK = {
    "message": "Command acknowledged - CreateOrder",
    "requestId": "197735387747975680",
    "orderId": "297735387747975680",
    "clientOrderId": "17000000000000001",
}
BULLISH_OPEN = {"orderId": "297735387747975680", "status": "OPEN", "quantity": "0.8260000"}
BULLISH_CLOSED = {
    **BULLISH_OPEN,
    "status": "CLOSED",
    "quantityFilled": "0.8260000",
    "averageFillPrice": "60.5000",
    "statusReason": "Executed",
}
BULLISH_TRADES = [
    {
        "tradeId": "100020000000000060",
        "orderId": "297735387747975680",
        "price": "60.5000",
        "quantity": "0.8260000",
        "quoteAmount": "49.9730",
        "baseFee": "0.0000000",
        "quoteFee": "0.0025",
        "side": "SELL",
        "isTaker": True,
        "createdAtTimestamp": "1700000000200",
    }
]


def test_gate_body_buys_by_usdc_and_sells_by_quantity() -> None:
    body = gate_order_body("SOL_USDC", BUY, "17000000000000000")
    assert body == {
        "text": "t-17000000000000000",
        "currency_pair": "SOL_USDC",
        "type": "market",
        "account": "spot",
        "side": "buy",
        "amount": "49.96",  # to the cent
        "time_in_force": "fok",
    }
    assert gate_order_body("SOL_USDC", SELL, "1")["amount"] == "0.826"
    with pytest.raises(ValueError, match="USDC amount"):
        gate_order_body("SOL_USDC", OrderRequest(Side.BUY, Decimal(1)), "1")


def test_bullish_body() -> None:
    assert bullish_order_body("SOLUSDC", "111000000000001", SELL, "17000000000000001") == {
        "commandType": "V3CreateOrder",
        "clientOrderId": "17000000000000001",
        "symbol": "SOLUSDC",
        "type": "MARKET",
        "side": "SELL",
        "quantity": "0.826",
        "timeInForce": "FOK",
        "allowBorrow": False,
        "tradingAccountId": "111000000000001",
    }


def test_order_states() -> None:
    assert gate_order_state(GATE_FILLED) is OrderStatus.FILLED
    assert gate_order_state(GATE_NOT_FILLED) is OrderStatus.CANCELLED
    assert gate_order_state({**GATE_NOT_FILLED, "filled_total": "3"}) is (
        OrderStatus.PARTIALLY_FILLED
    )
    assert gate_order_state({"status": "open"}) is None
    assert bullish_order_state(BULLISH_OPEN) is None
    assert bullish_order_state(BULLISH_CLOSED) is OrderStatus.FILLED
    assert bullish_order_state({"status": "CANCELLED", "quantityFilled": "0"}) is (
        OrderStatus.CANCELLED
    )
    assert bullish_order_state({"status": "REJECTED"}) is OrderStatus.REJECTED
    assert bullish_order_state({**BULLISH_CLOSED, "quantityFilled": "0.5"}) is (
        OrderStatus.PARTIALLY_FILLED
    )


def test_fills_and_balance_deltas() -> None:
    (gate,) = parse_gate_fills(GATE_TRADES)
    assert gate == TradeFill(
        "1232893232", 1700000000123, Decimal("60.48"), Decimal("0.826"),
        Decimal("0.000826"), "SOL", True,
    )  # fmt: skip
    (bullish,) = parse_bullish_fills(BULLISH_TRADES, "SOL")
    assert (bullish.fee, bullish.fee_currency) == (Decimal("0.0025"), "USDC")
    buy = _result(ExchangeId.GATEEU, BUY, (gate,))
    # Buy: SOL received net of the fee charged in SOL, USDC spent.
    assert buy.deltas() == (Decimal("0.825174"), Decimal("-49.95648"))
    sell = _result(ExchangeId.BULLISH, SELL, (bullish,))
    assert sell.deltas() == (Decimal("-0.826"), Decimal("49.9705"))
    both = parse_bullish_fills([{**BULLISH_TRADES[0], "baseFee": "0.0001"}], "SOL")[0]
    assert (both.fee, both.fee_currency) == (Decimal("0.00855"), "USDC")


def test_client_order_ids_are_numeric_and_increasing() -> None:
    time = FakeTime()
    ids = ClientOrderIds(time.clock)
    first, second = ids.next(), ids.next()
    assert first.isdigit()
    assert not first.startswith("0")
    assert len(first) <= 28
    assert int(second) > int(first)


def _result(
    exchange: ExchangeId, request: OrderRequest, fills: tuple[TradeFill, ...]
) -> OrderResult:
    return OrderResult(
        exchange=exchange,
        symbol="SOL/USDC",
        request=request,
        client_order_id="1",
        status=OrderStatus.FILLED,
        sent_utc_ns=0,
        fills=fills,
    )


class FakeCcxt:
    """The ccxt calls of the gateways; each answer is a value or an exception, popped in
    order (the last one repeats)."""

    def __init__(self, market_id: str, **answers: list[Any]) -> None:
        self.market = market_id
        self.answers = answers
        self.calls: list[tuple[str, Any]] = []

    async def load_markets(self) -> None:
        return None

    def market_id(self, symbol: str) -> str:
        return self.market

    async def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name not in self.answers:
            raise AttributeError(name)

        async def call(params: Any = None) -> Any:
            self.calls.append((name, params))
            queue = self.answers[name]
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            return answer

        return call


def _gate(fake: FakeCcxt, time: FakeTime) -> GateEuOrders:
    return GateEuOrders(fake, "SOL/USDC", time.clock, timeout_s=10, sleep=time.sleep)


async def test_gate_filled_order_and_its_fills() -> None:
    time = FakeTime()
    fake = FakeCcxt(
        "SOL_USDC", private_spot_post_orders=[GATE_FILLED], private_spot_get_my_trades=[GATE_TRADES]
    )
    result = await _gate(fake, time).place(BUY, "17000000000000000")
    assert result.status is OrderStatus.FILLED
    assert result.requested_quote == Decimal("49.96")
    assert result.exchange_order_id == "12332324"
    assert result.filled_quantity == Decimal("0.826")
    assert (
        "private_spot_get_my_trades",
        {"currency_pair": "SOL_USDC", "order_id": "12332324"},
    ) in fake.calls


async def test_gate_fill_or_kill_not_filled() -> None:
    time = FakeTime()
    fake = FakeCcxt("SOL_USDC", private_spot_post_orders=[GATE_NOT_FILLED])
    result = await _gate(fake, time).place(SELL, "1")
    assert result.status is OrderStatus.CANCELLED
    assert result.fills == ()
    assert result.requested_quote is None


async def test_gate_refusal_is_rejected() -> None:
    time = FakeTime()
    fake = FakeCcxt(
        "SOL_USDC", private_spot_post_orders=[ccxt.InsufficientFunds("BALANCE_NOT_ENOUGH")]
    )
    result = await _gate(fake, time).place(SELL, "1")
    assert result.status is OrderStatus.REJECTED
    assert "BALANCE_NOT_ENOUGH" in (result.error or "")


async def test_gate_network_error_then_order_found_by_its_text() -> None:
    time = FakeTime()
    fake = FakeCcxt(
        "SOL_USDC",
        private_spot_post_orders=[ccxt.RequestTimeout("timed out")],
        private_spot_get_orders_order_id=[GATE_FILLED],
        private_spot_get_my_trades=[GATE_TRADES],
    )
    result = await _gate(fake, time).place(BUY, "17")
    assert result.status is OrderStatus.FILLED
    assert (
        "private_spot_get_orders_order_id",
        {"order_id": "t-17", "currency_pair": "SOL_USDC"},
    ) in fake.calls


async def test_gate_network_error_and_order_not_found_is_not_placed() -> None:
    time = FakeTime()
    fake = FakeCcxt(
        "SOL_USDC",
        private_spot_post_orders=[ccxt.RequestTimeout("timed out")],
        private_spot_get_orders_order_id=[ccxt.OrderNotFound("ORDER_NOT_FOUND")],
    )
    result = await _gate(fake, time).place(BUY, "17")
    assert result.status is OrderStatus.REJECTED
    assert (result.error or "").startswith("not placed")


async def test_lookup_failure_gives_unknown() -> None:
    time = FakeTime()
    fake = FakeCcxt(
        "SOL_USDC",
        private_spot_post_orders=[ccxt.RequestTimeout("timed out")],
        private_spot_get_orders_order_id=[ccxt.ExchangeNotAvailable("down")],
    )
    result = await place_order(_gate(fake, time), BUY, "17", time.clock)
    assert result.status is OrderStatus.UNKNOWN


def _bullish(fake: FakeCcxt, time: FakeTime) -> BullishOrders:
    return BullishOrders(fake, "SOL/USDC", time.clock, timeout_s=10, sleep=time.sleep)


def _bullish_fake(**answers: list[Any]) -> FakeCcxt:
    return FakeCcxt(
        "SOLUSDC",
        sign_in=["jwt"],
        private_get_v1_accounts_trading_accounts=[
            [{"tradingAccountId": "111000000000001", "isPrimaryAccount": "true"}]
        ],
        **answers,
    )


async def test_bullish_acknowledged_then_followed_to_its_fills() -> None:
    time = FakeTime()
    fake = _bullish_fake(
        private_post_v2_orders=[BULLISH_ACK],
        private_get_v2_orders_orderid=[BULLISH_OPEN, BULLISH_CLOSED],
        private_get_v1_trades=[BULLISH_TRADES],
    )
    gateway = _bullish(fake, time)
    with pytest.raises(RuntimeError, match="session"):
        await gateway.place(SELL, "17000000000000001")
    await gateway.refresh_session()
    result = await gateway.place(SELL, "17000000000000001")
    assert result.status is OrderStatus.FILLED
    assert result.filled_quantity == Decimal("0.826")
    assert result.average_price == Decimal("60.5000")
    assert fake.calls[2][1]["timeInForce"] == "FOK"
    assert (
        "private_get_v1_trades",
        {"orderId": "297735387747975680", "tradingAccountId": "111000000000001"},
    ) in fake.calls
    # Signed in once; the session is renewed only after 12 hours.
    await gateway.refresh_session()
    assert [c for c in fake.calls if c[0] == "sign_in"] == [("sign_in", None)]


async def test_bullish_rejected_and_timeout() -> None:
    time = FakeTime()
    rejected = _bullish_fake(
        private_post_v2_orders=[BULLISH_ACK],
        private_get_v2_orders_orderid=[{"status": "REJECTED", "statusReason": "Insufficient"}],
    )
    gateway = _bullish(rejected, time)
    await gateway.refresh_session()
    result = await gateway.place(BUY, "1")
    assert (result.status, result.error) == (OrderStatus.REJECTED, "Insufficient")
    stuck = _bullish_fake(
        private_post_v2_orders=[BULLISH_ACK],
        private_get_v2_orders_orderid=[BULLISH_OPEN],
        private_get_v1_trades=[[]],
    )
    gateway = _bullish(stuck, time)
    await gateway.refresh_session()
    result = await gateway.place(BUY, "2")
    assert result.status is OrderStatus.UNKNOWN


async def test_bullish_network_error_then_found_by_client_order_id() -> None:
    time = FakeTime()
    fake = _bullish_fake(
        private_post_v2_orders=[ccxt.NetworkError("reset")],
        private_get_v2_orders=[[{"clientOrderId": "5", "orderId": "297735387747975680"}]],
        private_get_v2_orders_orderid=[BULLISH_CLOSED],
        private_get_v1_trades=[BULLISH_TRADES],
    )
    gateway = _bullish(fake, time)
    await gateway.refresh_session()
    result = await gateway.place(SELL, "5")
    assert result.status is OrderStatus.FILLED
    assert result.exchange_order_id == "297735387747975680"
