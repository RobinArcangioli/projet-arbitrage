"""Account reads of the execution exchanges: parsing of the documented payloads, and the
readers on a fake ccxt instance (no network, no key)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from arbitrage.config import ExchangeId
from arbitrage.execution.accounts import (
    AccountError,
    Balance,
    BullishAccount,
    GateEuAccount,
    MarketRules,
    TradingFee,
    mid_of,
    parse_bullish_balances,
    parse_bullish_fee,
    parse_bullish_rules,
    parse_gate_balances,
    parse_gate_fee,
    parse_gate_rules,
    primary_trading_account,
)

# Shapes of the answers read on 2026-12-07 (fields as documented; ids made up).
GATE_ACCOUNTS = [
    {"currency": "SOL", "available": "1.765233", "locked": "0", "update_id": 7},
    {"currency": "USDC", "available": "108.46515", "locked": "0", "update_id": 9},
    {"currency": "BTC", "available": "0", "locked": "0", "update_id": 1},
]
GATE_FEE = {"user_id": 1, "taker_fee": "0.001", "maker_fee": "0.001", "gt_discount": False}
GATE_PAIRS = [
    {"id": "BTC_USDC", "min_base_amount": "0.00001", "amount_precision": 5, "precision": 1},
    {
        "id": "SOL_USDC",
        "fee": "0.2",
        "min_base_amount": "0.001",
        "min_quote_amount": "1",
        "amount_precision": 3,
        "precision": 2,
        "trade_status": "tradable",
        "slippage": "0.05",
    },
]
BULLISH_ACCOUNTS = [
    {
        "tradingAccountId": "111000000000001",
        "isPrimaryAccount": "true",
        "makerFee": "0.00000000",  # deprecated
        "takerFee": "0.00020000",  # deprecated
        "tradeFeeRate": [
            {"feeGroupId": "1", "makerFee": "0.00000000", "takerFee": "0.00000000"},
            {"feeGroupId": "5", "makerFee": "0.00000000", "takerFee": "0.00005000"},
        ],
    }
]
BULLISH_ASSETS = [
    {"assetSymbol": "USDC", "availableQuantity": "106.3394", "lockedQuantity": "0.0000"},
    {"assetSymbol": "SOL", "availableQuantity": "1.7652000", "lockedQuantity": "0.0000000"},
    {"assetSymbol": "BTC", "availableQuantity": "0.00000000", "lockedQuantity": "0.00000000"},
]
BULLISH_MARKET = {
    "symbol": "SOLUSDC",
    "feeGroupId": "5",
    "minQuantityLimit": "0.1000000",
    "quantityPrecision": "7",
    "tickSize": "0.0010",
    "orderTypes": ["LMT", "MKT", "STOP_LIMIT", "POST_ONLY"],
    "spotTradingEnabled": True,
    "marketEnabled": True,
    "createOrderEnabled": True,
}
BOOK = {"bids": [[60.927, 3.0]], "asks": [[60.928, 2.0]]}


def test_gate_payloads() -> None:
    assert parse_gate_balances(GATE_ACCOUNTS) == {
        "SOL": Balance("SOL", Decimal("1.765233"), Decimal(0)),
        "USDC": Balance("USDC", Decimal("108.46515"), Decimal(0)),
    }
    assert parse_gate_fee(GATE_FEE) == TradingFee(Decimal("0.001"), Decimal("0.001"))
    rules = parse_gate_rules(GATE_PAIRS, "SOL_USDC", "SOL/USDC")
    assert rules == MarketRules(
        symbol="SOL/USDC",
        min_quantity=Decimal("0.001"),
        min_quantity_exclusive=False,
        quantity_step=Decimal("0.001"),
        price_step=Decimal("0.01"),
        min_notional=Decimal(1),
        market_orders=True,
    )
    assert rules.accepts_quantity(Decimal("0.001"))


def test_gate_pair_not_tradable_or_missing() -> None:
    pairs = [{**GATE_PAIRS[1], "trade_status": "sellable"}]
    assert not parse_gate_rules(pairs, "SOL_USDC", "SOL/USDC").market_orders
    with pytest.raises(AccountError, match="SOL_USDC not listed"):
        parse_gate_rules(GATE_PAIRS[:1], "SOL_USDC", "SOL/USDC")


def test_bullish_payloads() -> None:
    account = primary_trading_account(BULLISH_ACCOUNTS)
    # The fee group of the market, not the deprecated top-level fields.
    assert parse_bullish_fee(account, BULLISH_MARKET) == TradingFee(Decimal("0.00005"), Decimal(0))
    assert parse_bullish_balances(BULLISH_ASSETS) == {
        "USDC": Balance("USDC", Decimal("106.3394"), Decimal(0)),
        "SOL": Balance("SOL", Decimal("1.7652"), Decimal(0)),
    }
    rules = parse_bullish_rules(BULLISH_MARKET, "SOL/USDC")
    assert rules.quantity_step == Decimal("0.0000001")
    assert rules.price_step == Decimal("0.001")
    assert rules.market_orders
    assert rules.min_notional is None
    # "order quantity should be > min"
    assert not rules.accepts_quantity(Decimal("0.1"))
    assert rules.accepts_quantity(Decimal("0.101"))


def test_bullish_market_halted_or_without_market_orders() -> None:
    halted = {**BULLISH_MARKET, "createOrderEnabled": False}
    assert not parse_bullish_rules(halted, "SOL/USDC").market_orders
    no_market = {**BULLISH_MARKET, "orderTypes": ["LMT", "POST_ONLY"]}
    assert not parse_bullish_rules(no_market, "SOL/USDC").market_orders


def test_bullish_fee_group_missing() -> None:
    with pytest.raises(AccountError, match="feeGroupId 9"):
        parse_bullish_fee(BULLISH_ACCOUNTS[0], {**BULLISH_MARKET, "feeGroupId": 9})


def test_primary_trading_account_must_be_unique() -> None:
    with pytest.raises(AccountError, match="found 0"):
        primary_trading_account([{**BULLISH_ACCOUNTS[0], "isPrimaryAccount": "false"}])
    with pytest.raises(AccountError, match="found 2"):
        primary_trading_account(BULLISH_ACCOUNTS * 2)


def test_bad_numbers_are_reported() -> None:
    with pytest.raises(AccountError, match="'taker_fee' missing"):
        parse_gate_fee({"maker_fee": "0.001"})
    with pytest.raises(AccountError, match="not a number"):
        parse_gate_fee({"taker_fee": "n/a", "maker_fee": "0.001"})
    with pytest.raises(AccountError, match="amount_precision"):
        parse_gate_rules([{**GATE_PAIRS[1], "amount_precision": None}], "SOL_USDC", "SOL/USDC")


def test_mid_of() -> None:
    assert mid_of(BOOK) == Decimal("60.9275")
    with pytest.raises(AccountError, match="empty order book"):
        mid_of({"bids": [], "asks": [[1, 1]]})


class FakeCcxt:
    """The ccxt calls the readers make, answering with the payloads above."""

    def __init__(self, market_ids: dict[str, str]) -> None:
        self.market_ids = market_ids
        self.calls: list[tuple[str, Any]] = []
        self.closed = False

    async def load_markets(self) -> None:
        self.calls.append(("load_markets", None))

    def market_id(self, symbol: str) -> str:
        return self.market_ids[symbol]

    async def fetch_order_book(self, symbol: str, limit: int) -> dict[str, Any]:
        self.calls.append(("fetch_order_book", symbol))
        return BOOK

    async def close(self) -> None:
        self.closed = True

    # Gate EU
    async def private_spot_get_accounts(self) -> list[dict[str, Any]]:
        self.calls.append(("private_spot_get_accounts", None))
        return GATE_ACCOUNTS

    async def private_wallet_get_fee(self, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("private_wallet_get_fee", params))
        return GATE_FEE

    async def public_spot_get_currency_pairs(self) -> list[dict[str, Any]]:
        return GATE_PAIRS

    # Bullish
    async def sign_in(self) -> str:
        self.calls.append(("sign_in", None))
        return "jwt"

    async def private_get_v1_accounts_trading_accounts(self) -> list[dict[str, Any]]:
        return BULLISH_ACCOUNTS

    async def private_get_v1_accounts_asset(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append(("private_get_v1_accounts_asset", params))
        return BULLISH_ASSETS

    async def public_get_v1_markets_symbol(self, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("public_get_v1_markets_symbol", params))
        return BULLISH_MARKET


async def test_gate_reader() -> None:
    fake = FakeCcxt({"SOL/USDC": "SOL_USDC"})
    reader = GateEuAccount(fake)
    assert reader.exchange is ExchangeId.GATEEU
    assert set(await reader.balances()) == {"SOL", "USDC"}
    assert (await reader.trading_fee("SOL/USDC")).taker == Decimal("0.001")
    assert ("private_wallet_get_fee", {"currency_pair": "SOL_USDC"}) in fake.calls
    assert (await reader.market_rules("SOL/USDC")).quantity_step == Decimal("0.001")
    assert await reader.mid_price("SOL/USDC") == Decimal("60.9275")
    await reader.close()
    assert fake.closed


async def test_bullish_reader_signs_in_once() -> None:
    fake = FakeCcxt({"SOL/USDC": "SOLUSDC"})
    reader = BullishAccount(fake)
    assert set(await reader.balances()) == {"SOL", "USDC"}
    assert (await reader.trading_fee("SOL/USDC")).taker == Decimal("0.00005")
    assert ("private_get_v1_accounts_asset", {"tradingAccountId": "111000000000001"}) in fake.calls
    assert ("public_get_v1_markets_symbol", {"symbol": "SOLUSDC"}) in fake.calls
    assert [c for c in fake.calls if c[0] == "sign_in"] == [("sign_in", None)]
