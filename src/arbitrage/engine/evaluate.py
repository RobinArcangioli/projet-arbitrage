"""Evaluation of one ordered pair of exchanges at the reference size (section 3.3)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from arbitrage.engine.book_math import amount_for_notional, fill_amount
from arbitrage.engine.constraints import below_minimum, common_amount
from arbitrage.engine.economics import max_profitable_size, trade_economics
from arbitrage.engine.types import PairEvaluation, Unavailable
from arbitrage.models import MarketSpec, OrderBook


@dataclass(frozen=True, slots=True)
class SizeSettings:
    reference_trade_size_usdt: Decimal
    max_trade_size_usdt: Decimal
    rebalancing_cost_bps: Decimal


class PairEvaluator(Protocol):
    """Signature of ``evaluate_pair``; the replay shares evaluations between engines."""

    def __call__(
        self,
        *,
        buy_book: OrderBook,
        sell_book: OrderBook,
        buy_spec: MarketSpec,
        sell_spec: MarketSpec,
        buy_fee_rate: Decimal,
        sell_fee_rate: Decimal,
        sizes: SizeSettings,
        now_mono_ns: int,
        now_utc_ns: int,
    ) -> PairEvaluation | Unavailable: ...


def evaluate_pair(
    *,
    buy_book: OrderBook,
    sell_book: OrderBook,
    buy_spec: MarketSpec,
    sell_spec: MarketSpec,
    buy_fee_rate: Decimal,
    sell_fee_rate: Decimal,
    sizes: SizeSettings,
    now_mono_ns: int,
    now_utc_ns: int,
) -> PairEvaluation | Unavailable:
    """Buy on ``buy_book``'s asks and sell on ``sell_book``'s bids.

    The reference amount is what ``reference_trade_size_usdt`` (before fees) buys on the
    buy exchange, rounded down to a valid amount on both exchanges; the same amount is
    sold on the other exchange. The books must be valid (checked by the caller).
    """
    amount = amount_for_notional(buy_book.asks, sizes.reference_trade_size_usdt)
    if amount is None:
        return Unavailable.INSUFFICIENT_DEPTH
    rounded = common_amount(buy_spec, sell_spec, amount)
    if rounded is None:
        return Unavailable.BELOW_MINIMUM
    buy = fill_amount(buy_book.asks, rounded)
    sell = fill_amount(sell_book.bids, rounded)
    if buy is None or sell is None:
        return Unavailable.INSUFFICIENT_DEPTH
    if below_minimum(buy_spec, rounded, buy.notional_usdt) or below_minimum(
        sell_spec, rounded, sell.notional_usdt
    ):
        return Unavailable.BELOW_MINIMUM
    reference = trade_economics(
        buy,
        sell,
        buy_fee_rate=buy_fee_rate,
        sell_fee_rate=sell_fee_rate,
        rebalancing_cost_bps=sizes.rebalancing_cost_bps,
    )
    max_size = max_profitable_size(
        buy_book.asks,
        sell_book.bids,
        buy_spec=buy_spec,
        sell_spec=sell_spec,
        buy_fee_rate=buy_fee_rate,
        sell_fee_rate=sell_fee_rate,
        rebalancing_cost_bps=sizes.rebalancing_cost_bps,
        max_notional_usdt=sizes.max_trade_size_usdt,
    )
    return PairEvaluation(
        symbol=buy_book.symbol,
        buy_exchange=buy_book.exchange,
        sell_exchange=sell_book.exchange,
        reference=reference,
        max_size=max_size,
        buy_book_age_ms=buy_book.age_ms(now_mono_ns),
        sell_book_age_ms=sell_book.age_ms(now_mono_ns),
        at_mono_ns=now_mono_ns,
        at_utc_ns=now_utc_ns,
    )
