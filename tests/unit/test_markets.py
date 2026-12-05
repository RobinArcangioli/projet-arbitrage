from __future__ import annotations

from decimal import Decimal

import pytest
from ccxt.base.decimal_to_precision import SIGNIFICANT_DIGITS, TICK_SIZE

from arbitrage.connectors.markets import (
    MarketMismatchError,
    MarketNotListedError,
    market_spec_from_ccxt,
)
from arbitrage.market_registry import MarketRegistry
from arbitrage.models import MarketSpec, PrecisionMode
from tests.helpers import ccxt_market


def test_tick_size_market() -> None:
    spec = market_spec_from_ccxt(
        exchange="okx",
        symbol="BTC/USDC",
        market=ccxt_market(
            "BTC/USDC",
            id="BTC-USDC",
            precision={"price": 0.1, "amount": 1e-08},
            limits={"amount": {"min": 1e-05}, "cost": {"min": None}},
        ),
        ccxt_precision_mode=TICK_SIZE,
    )
    assert spec.market_id == "BTC-USDC"
    assert spec.precision_mode is PrecisionMode.TICK_SIZE
    assert spec.price_precision == Decimal("0.1")
    assert spec.amount_precision == Decimal("1e-08")
    assert spec.min_amount == Decimal("1e-05")
    assert spec.min_cost_usdc is None  # not published by the exchange


def test_significant_digits_market_with_aliased_quote() -> None:
    # Bitfinex: tBTCUDC (quote id UDC) is unified as BTC/USDC; prices have 5 significant
    # digits.
    spec = market_spec_from_ccxt(
        exchange="bitfinex",
        symbol="BTC/USDC",
        market=ccxt_market(
            "BTC/USDC", id="tBTCUDC", quoteId="UDC", precision={"price": 5, "amount": 8}
        ),
        ccxt_precision_mode=SIGNIFICANT_DIGITS,
    )
    assert spec.market_id == "tBTCUDC"
    assert spec.precision_mode is PrecisionMode.SIGNIFICANT_DIGITS
    assert spec.price_precision == Decimal(5)
    # Amounts have 8 decimal places, not 8 significant digits
    # (https://docs.bitfinex.com/docs/introduction#amount-precision).
    assert spec.amount_mode is PrecisionMode.DECIMAL_PLACES
    assert spec.amount_precision == Decimal(8)
    assert spec.min_amount == Decimal("1e-05")


def test_amount_mode_follows_the_exchange_mode_elsewhere() -> None:
    spec = market_spec_from_ccxt(
        exchange="binance",
        symbol="BTC/USDC",
        market=ccxt_market("BTC/USDC"),
        ccxt_precision_mode=TICK_SIZE,
    )
    assert spec.amount_mode is PrecisionMode.TICK_SIZE


@pytest.mark.parametrize(
    ("market", "message"),
    [
        (None, "BTC/USDC is not listed on test"),
        (ccxt_market("BTC/USDC", quote="USD"), "resolves to BTC/USD"),
        (ccxt_market("BTC/USDC", base="WBTC"), "resolves to WBTC/USDC"),
        ({**ccxt_market("BTC/USDC"), "symbol": "BTC/USDC:USDC"}, "resolves to"),
        (ccxt_market("BTC/USDC", spot=False, type="swap"), "is not a spot market"),
        (ccxt_market("BTC/USDC", active=False), "is not active"),
        (ccxt_market("BTC/USDC", id=""), "has no market id"),
        (ccxt_market("BTC/USDC", precision={"price": "abc"}), "invalid number"),
    ],
)
def test_mismatching_markets_are_rejected(market: object, message: str) -> None:
    with pytest.raises(MarketMismatchError, match=message) as error:
        market_spec_from_ccxt(
            exchange="test",
            symbol="BTC/USDC",
            market=market,  # type: ignore[arg-type]
            ccxt_precision_mode=TICK_SIZE,
        )
    # Only a missing market means "not listed" (not monitored there, D21); the other
    # cases are markets that exist but cannot be used.
    assert isinstance(error.value, MarketNotListedError) is (market is None)


def test_unknown_precision_mode_is_rejected() -> None:
    with pytest.raises(MarketMismatchError, match="unknown ccxt precision mode"):
        market_spec_from_ccxt(
            exchange="test",
            symbol="BTC/USDC",
            market=ccxt_market("BTC/USDC"),
            ccxt_precision_mode=9,
        )


def test_registry_reports_new_and_changed_specs_only() -> None:
    registry = MarketRegistry()

    def spec(tick: float) -> MarketSpec:
        return market_spec_from_ccxt(
            exchange="okx",
            symbol="BTC/USDC",
            market=ccxt_market("BTC/USDC", precision={"price": tick, "amount": 1e-08}),
            ccxt_precision_mode=TICK_SIZE,
        )

    first = spec(0.1)
    assert registry.update([first]) == [first]
    assert registry.update([spec(0.1)]) == []
    changed = spec(0.01)
    assert registry.update([changed]) == [changed]
    assert registry.get("okx", "BTC/USDC") == changed
    assert registry.get("okx", "ETH/USDC") is None
    assert len(registry) == 1
