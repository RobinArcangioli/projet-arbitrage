"""Market constraints of each exchange (specification section 3.2): an amount must be a
valid order amount on both legs and reach both exchanges' minimums.

Prices need no rounding here: VWAPs come from book levels, which are on each exchange's
price grid, and the worst level used is a valid limit price for an aggressive order.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

from arbitrage.models import MarketSpec, PrecisionMode

_ONE = Decimal(1)


def floor_amount(spec: MarketSpec, amount: Decimal) -> Decimal:
    """Largest valid order amount of ``spec`` that does not exceed ``amount``."""
    precision = spec.amount_precision
    if precision is None or amount <= 0:
        return amount
    mode = spec.amount_mode
    if mode is PrecisionMode.TICK_SIZE:
        if precision <= 0:
            return amount
        return (amount // precision) * precision
    if mode is PrecisionMode.DECIMAL_PLACES:
        return amount.quantize(_ONE.scaleb(-int(precision)), rounding=ROUND_DOWN)
    # SIGNIFICANT_DIGITS: keep the first ``precision`` digits.
    exponent = amount.adjusted() - int(precision) + 1
    return amount.quantize(_ONE.scaleb(exponent), rounding=ROUND_DOWN)


def common_amount(buy: MarketSpec, sell: MarketSpec, amount: Decimal) -> Decimal | None:
    """``amount`` rounded down to a valid order amount on both legs; ``None`` if no
    positive amount satisfies both (incompatible steps)."""
    rounded = floor_amount(sell, floor_amount(buy, amount))
    if rounded <= 0 or floor_amount(buy, rounded) != rounded:
        return None
    return rounded


def below_minimum(spec: MarketSpec, amount: Decimal, notional_usdt: Decimal) -> bool:
    """True when an order of ``amount`` worth ``notional_usdt`` is under the exchange's
    minimum amount or minimum cost."""
    if spec.min_amount is not None and amount < spec.min_amount:
        return True
    return spec.min_cost_usdt is not None and notional_usdt < spec.min_cost_usdt
