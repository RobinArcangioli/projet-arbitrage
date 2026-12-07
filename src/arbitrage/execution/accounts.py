"""Read access to the execution accounts: balances, account trading fees, market rules.

Nothing here sends an order. Each reader wraps a ccxt ``async_support`` instance holding
the key (``credentials.private_exchange``) and calls the documented endpoints through
ccxt's implicit methods; the parsing functions are pure and tested on documented payloads.

Sources (checked 2026-12-07):
  * Gate EU, https://www.gate.com/en-eu/docs/developers/apiv4/en/
      - GET /spot/accounts: ``currency``, ``available``, ``locked`` ("Locked amount, used in
        trading");
      - GET /wallet/fee ``currency_pair``: "Query personal trading fees", ``taker_fee``,
        ``maker_fee``;
      - GET /spot/currency_pairs: ``id``, ``min_base_amount`` / ``min_quote_amount``
        ("Minimum amount of base / quote currency to trade"), ``amount_precision``
        ("Amount scale"), ``precision`` ("Price scale"), ``trade_status`` (``tradable``:
        "can be bought and sold"). The 0.2 % ``fee`` of that list is "Trading fee
        rate(deprecated)", not the account's rate.
  * Bullish, https://docs.exchange.bullish.com/rest/
      - GET /trading-api/v1/users/hmac/login (ccxt ``sign_in``): JWT of the trading
        endpoints (authentication);
      - GET /v1/accounts/trading-accounts (api/get-trading-accounts):
        ``tradingAccountId``, ``isPrimaryAccount`` ("whether this is the primary
        account"), ``tradeFeeRate`` ("Trade fees per feeGroupId": ``feeGroupId``,
        ``makerFee``, ``takerFee``, "in decimal value"; the top-level ``makerFee`` /
        ``takerFee`` are "Deprecated and no longer accurate");
      - GET /v1/accounts/asset ``tradingAccountId`` (api/get-asset-accounts):
        ``assetSymbol``, ``availableQuantity``, ``lockedQuantity`` ("locked in orders,
        loans and AMM instructions");
      - GET /v1/markets/:symbol (api/get-market-by-symbol): ``feeGroupId`` ("Used with
        tradeFeeRate at Get Trading Account"), ``minQuantityLimit`` ("order quantity
        should be > min"), ``quantityPrecision`` ("number of decimal digits 'after the
        dot' for quantity"), ``tickSize``, ``orderTypes``, ``spotTradingEnabled``,
        ``marketEnabled``, ``createOrderEnabled`` ("Always false while the exchange is
        halted").
  * Mid price: ccxt ``fetch_order_book`` (Gate EU GET /spot/order_book, Bullish GET
    /v1/markets/:symbol/orderbook/hybrid), public.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from arbitrage.config import ExchangeId


class AccountError(Exception):
    """An account answer is missing or not in the documented format."""


@dataclass(frozen=True, slots=True)
class Balance:
    asset: str
    free: Decimal
    locked: Decimal

    @property
    def total(self) -> Decimal:
        return self.free + self.locked


@dataclass(frozen=True, slots=True)
class TradingFee:
    """The account's own rates, as fractions (0.001 = 0.1 %)."""

    taker: Decimal
    maker: Decimal


@dataclass(frozen=True, slots=True)
class MarketRules:
    symbol: str
    # Smallest accepted quantity; ``min_quantity_exclusive``: the quantity must exceed it.
    min_quantity: Decimal
    min_quantity_exclusive: bool
    quantity_step: Decimal
    price_step: Decimal
    min_notional: Decimal | None  # in USDC; None: no minimum
    market_orders: bool  # market orders accepted on both sides now

    def accepts_quantity(self, quantity: Decimal) -> bool:
        if self.min_quantity_exclusive:
            return quantity > self.min_quantity
        return quantity >= self.min_quantity


class AccountReader(Protocol):
    exchange: ExchangeId

    async def balances(self) -> dict[str, Balance]: ...

    async def trading_fee(self, symbol: str) -> TradingFee: ...

    async def market_rules(self, symbol: str) -> MarketRules: ...

    async def mid_price(self, symbol: str) -> Decimal: ...

    async def close(self) -> None: ...


def _decimal(payload: Mapping[str, Any], field: str) -> Decimal:
    value = payload.get(field)
    if value is None or isinstance(value, bool):
        raise AccountError(f"field {field!r} missing")
    try:
        return Decimal(str(value))
    except ArithmeticError as exc:
        raise AccountError(f"field {field!r} is not a number: {value!r}") from exc


def _scale_step(scale: Any, field: str) -> Decimal:
    try:
        digits = int(scale)
    except (TypeError, ValueError) as exc:
        raise AccountError(f"field {field!r} is not an integer: {scale!r}") from exc
    if not 0 <= digits <= 18:
        raise AccountError(f"field {field!r} out of range: {digits}")
    return Decimal(1).scaleb(-digits)


def _nonzero(balances: Iterable[Balance]) -> dict[str, Balance]:
    return {b.asset: b for b in balances if b.free or b.locked}


# -- Gate EU ---------------------------------------------------------------------------


def parse_gate_balances(rows: Iterable[Mapping[str, Any]]) -> dict[str, Balance]:
    return _nonzero(
        Balance(str(r["currency"]), _decimal(r, "available"), _decimal(r, "locked")) for r in rows
    )


def parse_gate_fee(payload: Mapping[str, Any]) -> TradingFee:
    return TradingFee(_decimal(payload, "taker_fee"), _decimal(payload, "maker_fee"))


def parse_gate_rules(pairs: Iterable[Mapping[str, Any]], pair_id: str, symbol: str) -> MarketRules:
    pair = next((p for p in pairs if p.get("id") == pair_id), None)
    if pair is None:
        raise AccountError(f"currency pair {pair_id} not listed")
    min_quote = pair.get("min_quote_amount")
    return MarketRules(
        symbol=symbol,
        min_quantity=_decimal(pair, "min_base_amount"),
        min_quantity_exclusive=False,
        quantity_step=_scale_step(pair.get("amount_precision"), "amount_precision"),
        price_step=_scale_step(pair.get("precision"), "precision"),
        min_notional=None if min_quote is None else _decimal(pair, "min_quote_amount"),
        market_orders=pair.get("trade_status") == "tradable",
    )


class GateEuAccount:
    exchange = ExchangeId.GATEEU

    def __init__(self, ccxt_exchange: Any) -> None:
        self._ex = ccxt_exchange

    async def balances(self) -> dict[str, Balance]:
        return parse_gate_balances(await self._ex.private_spot_get_accounts())

    async def trading_fee(self, symbol: str) -> TradingFee:
        pair_id = await self._market_id(symbol)
        return parse_gate_fee(await self._ex.private_wallet_get_fee({"currency_pair": pair_id}))

    async def market_rules(self, symbol: str) -> MarketRules:
        pair_id = await self._market_id(symbol)
        return parse_gate_rules(await self._ex.public_spot_get_currency_pairs(), pair_id, symbol)

    async def mid_price(self, symbol: str) -> Decimal:
        return mid_of(await self._ex.fetch_order_book(symbol, 10))

    async def close(self) -> None:
        await self._ex.close()

    async def _market_id(self, symbol: str) -> str:
        await self._ex.load_markets()
        return str(self._ex.market_id(symbol))


# -- Bullish ---------------------------------------------------------------------------


def primary_trading_account(accounts: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]:
    rows = list(accounts)
    primary = [a for a in rows if str(a.get("isPrimaryAccount")).lower() == "true"]
    if len(primary) != 1:
        raise AccountError(f"expected one primary trading account, found {len(primary)}")
    if not primary[0].get("tradingAccountId"):
        raise AccountError("primary trading account without tradingAccountId")
    return primary[0]


def parse_bullish_balances(rows: Iterable[Mapping[str, Any]]) -> dict[str, Balance]:
    return _nonzero(
        Balance(
            str(r["assetSymbol"]),
            _decimal(r, "availableQuantity"),
            _decimal(r, "lockedQuantity"),
        )
        for r in rows
    )


def parse_bullish_fee(account: Mapping[str, Any], market: Mapping[str, Any]) -> TradingFee:
    group = str(market.get("feeGroupId"))
    for rate in account.get("tradeFeeRate") or []:
        if str(rate.get("feeGroupId")) == group:
            return TradingFee(_decimal(rate, "takerFee"), _decimal(rate, "makerFee"))
    raise AccountError(f"no tradeFeeRate for feeGroupId {group}")


def parse_bullish_rules(market: Mapping[str, Any], symbol: str) -> MarketRules:
    enabled = all(
        market.get(flag) is True
        for flag in ("spotTradingEnabled", "marketEnabled", "createOrderEnabled")
    )
    return MarketRules(
        symbol=symbol,
        min_quantity=_decimal(market, "minQuantityLimit"),
        min_quantity_exclusive=True,
        quantity_step=_scale_step(market.get("quantityPrecision"), "quantityPrecision"),
        price_step=_decimal(market, "tickSize"),
        min_notional=None,
        market_orders=enabled and "MKT" in (market.get("orderTypes") or []),
    )


class BullishAccount:
    exchange = ExchangeId.BULLISH

    def __init__(self, ccxt_exchange: Any) -> None:
        self._ex = ccxt_exchange
        self._account: Mapping[str, Any] | None = None

    async def balances(self) -> dict[str, Balance]:
        account = await self._trading_account()
        rows = await self._ex.private_get_v1_accounts_asset(
            {"tradingAccountId": account["tradingAccountId"]}
        )
        return parse_bullish_balances(rows)

    async def trading_fee(self, symbol: str) -> TradingFee:
        account = await self._trading_account()
        return parse_bullish_fee(account, await self._market(symbol))

    async def market_rules(self, symbol: str) -> MarketRules:
        return parse_bullish_rules(await self._market(symbol), symbol)

    async def mid_price(self, symbol: str) -> Decimal:
        return mid_of(await self._ex.fetch_order_book(symbol, 10))

    async def close(self) -> None:
        await self._ex.close()

    async def _trading_account(self) -> Mapping[str, Any]:
        if self._account is None:
            await self._ex.sign_in()
            self._account = primary_trading_account(
                await self._ex.private_get_v1_accounts_trading_accounts()
            )
        return self._account

    async def _market(self, symbol: str) -> Mapping[str, Any]:
        await self._ex.load_markets()
        market: Mapping[str, Any] = await self._ex.public_get_v1_markets_symbol(
            {"symbol": self._ex.market_id(symbol)}
        )
        return market


# -- Common ----------------------------------------------------------------------------


def mid_of(order_book: Mapping[str, Any]) -> Decimal:
    """Mid price of a ccxt order book (best bid and best ask)."""
    bids, asks = order_book.get("bids") or [], order_book.get("asks") or []
    if not bids or not asks:
        raise AccountError("empty order book")
    return (Decimal(str(bids[0][0])) + Decimal(str(asks[0][0]))) / 2


READERS: Mapping[ExchangeId, type[GateEuAccount] | type[BullishAccount]] = {
    ExchangeId.GATEEU: GateEuAccount,
    ExchangeId.BULLISH: BullishAccount,
}
