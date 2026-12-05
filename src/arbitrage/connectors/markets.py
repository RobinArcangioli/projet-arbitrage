"""Market discovery: checks that a unified symbol maps to the expected spot market and
extracts its trading constraints.

Symbol normalisation is ccxt's: every exchange's native market id and currency codes are
mapped to unified ``BASE/QUOTE`` symbols when the markets are loaded over REST. The
mapping is verified here instead of being trusted blindly, because an alias can silently
point at another asset (Bitfinex calls USD Coin ``UDC``; ccxt maps it to ``USDC`` through
``commonCurrencies`` in ``ccxt/bitfinex.py``, and Bitfinex's own currency map confirms
``UDC`` is "USDc": https://api-pub.bitfinex.com/v2/conf/pub:map:currency:label, endpoint
documented at https://docs.bitfinex.com/reference/rest-public-conf, checked 2026-12-04).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from ccxt.base.decimal_to_precision import DECIMAL_PLACES, SIGNIFICANT_DIGITS, TICK_SIZE

from arbitrage.connectors.convert import MalformedBookError, to_decimal
from arbitrage.models import MarketSpec, PrecisionMode

_PRECISION_MODES = {
    TICK_SIZE: PrecisionMode.TICK_SIZE,
    SIGNIFICANT_DIGITS: PrecisionMode.SIGNIFICANT_DIGITS,
    DECIMAL_PLACES: PrecisionMode.DECIMAL_PLACES,
}


# Exchanges whose amounts follow another rule than their prices. Bitfinex prices have 5
# significant digits but "The amount field allows up to 8 decimals"
# (https://docs.bitfinex.com/docs/introduction#amount-precision); ccxt's
# bitfinex.amount_to_precision likewise truncates amounts to DECIMAL_PLACES.
_AMOUNT_PRECISION_MODES = {"bitfinex": PrecisionMode.DECIMAL_PLACES}


class MarketMismatchError(ValueError):
    """The exchange market behind a unified symbol is not the one we expect."""


class MarketNotListedError(MarketMismatchError):
    """The exchange does not list the market at all (absent from its market list)."""


def precision_mode(ccxt_mode: object) -> PrecisionMode:
    try:
        return _PRECISION_MODES[ccxt_mode]
    except (KeyError, TypeError) as exc:
        raise MarketMismatchError(f"unknown ccxt precision mode {ccxt_mode!r}") from exc


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return to_decimal(value)
    except MalformedBookError as exc:
        raise MarketMismatchError(str(exc)) from exc


def _limit(market: Mapping[str, Any], kind: str) -> Decimal | None:
    limits = market.get("limits") or {}
    return _optional_decimal((limits.get(kind) or {}).get("min"))


def market_spec_from_ccxt(
    *, exchange: str, symbol: str, market: Mapping[str, Any] | None, ccxt_precision_mode: object
) -> MarketSpec:
    """Validate a ccxt market structure (https://docs.ccxt.com/#/?id=market-structure).

    Raises ``MarketNotListedError`` when the market is missing, and ``MarketMismatchError``
    when it is inactive, not spot, or when its base/quote do not match the unified symbol.
    """
    if market is None:
        raise MarketNotListedError(f"{symbol} is not listed on {exchange}")
    base, _, quote = symbol.partition("/")
    if market.get("symbol") != symbol or market.get("base") != base or market.get("quote") != quote:
        raise MarketMismatchError(
            f"{symbol} on {exchange} resolves to {market.get('base')}/{market.get('quote')} "
            f"(id {market.get('id')})"
        )
    if not market.get("spot"):
        raise MarketMismatchError(f"{symbol} on {exchange} is not a spot market")
    if market.get("active") is False:
        raise MarketMismatchError(f"{symbol} is not active on {exchange}")
    market_id = market.get("id")
    if not isinstance(market_id, str) or not market_id:
        raise MarketMismatchError(f"{symbol} on {exchange} has no market id")
    precision = market.get("precision") or {}
    mode = precision_mode(ccxt_precision_mode)
    return MarketSpec(
        exchange=exchange,
        symbol=symbol,
        market_id=market_id,
        precision_mode=mode,
        amount_precision_mode=_AMOUNT_PRECISION_MODES.get(exchange, mode),
        price_precision=_optional_decimal(precision.get("price")),
        amount_precision=_optional_decimal(precision.get("amount")),
        min_amount=_limit(market, "amount"),
        min_cost_usdc=_limit(market, "cost"),
    )
