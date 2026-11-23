"""Walking one side of an order book (asks to buy, bids to sell), best level first."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from arbitrage.engine.types import Fill
from arbitrage.models import BookLevel

_ZERO = Decimal(0)


def fill_amount(levels: Sequence[BookLevel], amount: Decimal) -> Fill | None:
    """Take ``amount`` from ``levels``; ``None`` if the levels hold less than that."""
    if amount <= _ZERO:
        raise ValueError(f"amount must be positive, got {amount}")
    remaining = amount
    notional = _ZERO
    for used, level in enumerate(levels, start=1):
        take = level.amount if level.amount < remaining else remaining
        notional += take * level.price
        remaining -= take
        if remaining == _ZERO:
            return Fill(amount=amount, notional_usdt=notional, levels=used)
    return None


def amount_for_notional(levels: Sequence[BookLevel], notional_usdt: Decimal) -> Decimal | None:
    """Base amount that ``notional_usdt`` (before fees) buys or sells on ``levels``;
    ``None`` if the levels are worth less than that."""
    if notional_usdt <= _ZERO:
        raise ValueError(f"notional must be positive, got {notional_usdt}")
    remaining = notional_usdt
    amount = _ZERO
    for level in levels:
        level_notional = level.price * level.amount
        if level_notional >= remaining:
            return amount + remaining / level.price
        amount += level.amount
        remaining -= level_notional
    return None
