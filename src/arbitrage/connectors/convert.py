"""Conversion of ccxt order book structures to immutable ``OrderBook`` snapshots."""

from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from arbitrage.models import BookLevel, OrderBook


class MalformedBookError(ValueError):
    pass


def to_decimal(value: object) -> Decimal:
    """Convert a ccxt numeric value to ``Decimal`` without float rounding artefacts.

    ccxt parses the exchange's decimal strings into floats. ``repr`` of a float is the
    shortest string that round-trips to the same float, which is the original decimal
    string for any value with at most 15 significant digits (prices and amounts here
    have far fewer). See docs/DECISIONS.md, D3.
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise MalformedBookError(f"non-finite number {value!r}")
        return Decimal(repr(value))
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, str):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise MalformedBookError(f"invalid number {value!r}") from exc
        if not result.is_finite():
            raise MalformedBookError(f"non-finite number {value!r}")
        return result
    raise MalformedBookError(f"unsupported number type {type(value).__name__}")


def _parse_side(levels: object, depth: int, *, descending: bool) -> tuple[BookLevel, ...]:
    if not isinstance(levels, list):
        raise MalformedBookError("order book side missing")
    parsed: list[BookLevel] = []
    previous: Decimal | None = None
    for entry in levels[:depth]:
        try:
            price, amount = to_decimal(entry[0]), to_decimal(entry[1])
        except (TypeError, IndexError) as exc:
            raise MalformedBookError(f"invalid level {entry!r}") from exc
        if price <= 0 or amount <= 0:
            raise MalformedBookError(f"non-positive level {entry!r}")
        if previous is not None and (price >= previous if descending else price <= previous):
            raise MalformedBookError("levels are not strictly sorted")
        previous = price
        parsed.append(BookLevel(price, amount))
    return tuple(parsed)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


def book_from_ccxt(
    raw: Mapping[str, Any],
    *,
    exchange: str,
    symbol: str,
    depth: int,
    received_mono_ns: int,
    received_utc_ns: int,
) -> OrderBook:
    """Normalise a ccxt order book structure (https://docs.ccxt.com/#/?id=order-book-structure)."""
    return OrderBook(
        exchange=exchange,
        symbol=symbol,
        bids=_parse_side(raw.get("bids"), depth, descending=True),
        asks=_parse_side(raw.get("asks"), depth, descending=False),
        received_mono_ns=received_mono_ns,
        received_utc_ns=received_utc_ns,
        exchange_ts_ms=_optional_int(raw.get("timestamp")),
        sequence=_optional_int(raw.get("nonce")),
    )
