"""Profit net of fees at a given size (specification section 3.2) and maximum profitable
size (section 3.3)."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from arbitrage.engine.book_math import fill_amount
from arbitrage.engine.constraints import below_minimum, common_amount
from arbitrage.engine.types import BPS, Fill, MaxProfitableSize, SizeLimit, TradeEconomics
from arbitrage.models import BookLevel, MarketSpec

_ONE = Decimal(1)
_ZERO = Decimal(0)


def trade_economics(
    buy: Fill,
    sell: Fill,
    *,
    buy_fee_rate: Decimal,
    sell_fee_rate: Decimal,
    rebalancing_cost_bps: Decimal,
) -> TradeEconomics:
    """Formulas of section 3.2. Both legs are in USDT, so the conversion rate is 1 and
    there is no conversion cost (docs/DECISIONS.md D1)."""
    if buy.amount != sell.amount:
        raise ValueError(f"legs differ: buy {buy.amount}, sell {sell.amount}")
    buy_fee = buy.notional_usdt * buy_fee_rate
    sell_fee = sell.notional_usdt * sell_fee_rate
    cost = buy.notional_usdt + buy_fee  # buy VWAP x Q x (1 + taker fee A)
    proceeds = sell.notional_usdt - sell_fee  # sell VWAP x Q x (1 - taker fee B)
    rebalancing = cost * rebalancing_cost_bps / BPS
    net = proceeds - cost - rebalancing
    return TradeEconomics(
        amount=buy.amount,
        buy=buy,
        sell=sell,
        buy_fee_rate=buy_fee_rate,
        sell_fee_rate=sell_fee_rate,
        buy_fee_usdt=buy_fee,
        sell_fee_usdt=sell_fee,
        buy_cost_usdt=cost,
        sell_proceeds_usdt=proceeds,
        rebalancing_usdt=rebalancing,
        net_profit_usdt=net,
        net_bps=net / cost * BPS,
        gross_bps=(sell.notional_usdt - buy.notional_usdt) / buy.notional_usdt * BPS,
        fees_bps=(buy_fee + sell_fee) / cost * BPS,
        rebalancing_bps=rebalancing / cost * BPS,
    )


def max_profitable_size(
    asks: Sequence[BookLevel],
    bids: Sequence[BookLevel],
    *,
    buy_spec: MarketSpec,
    sell_spec: MarketSpec,
    buy_fee_rate: Decimal,
    sell_fee_rate: Decimal,
    rebalancing_cost_bps: Decimal,
    max_notional_usdt: Decimal,
) -> MaxProfitableSize | None:
    """Walk the asks of the buy exchange and the bids of the sell exchange together while
    the marginal sell price net of fees stays above the marginal buy price fees included
    (section 3.3), the latter including the rebalancing cost, which is proportional to the
    buy cost. The buy notional is capped at ``max_notional_usdt``.

    The result is rounded down to a valid amount on both exchanges; ``None`` when not even
    the best levels are profitable or the size is under an exchange minimum.
    """
    cost_factor = (_ONE + buy_fee_rate) * (_ONE + rebalancing_cost_bps / BPS)
    proceeds_factor = _ONE - sell_fee_rate
    i = j = 0
    ask_left = asks[0].amount if asks else _ZERO
    bid_left = bids[0].amount if bids else _ZERO
    amount = notional = _ZERO
    limit = SizeLimit.BOOK_DEPTH
    while i < len(asks) and j < len(bids):
        ask, bid = asks[i], bids[j]
        if bid.price * proceeds_factor <= ask.price * cost_factor:
            limit = SizeLimit.PROFITABILITY
            break
        take = ask_left if ask_left < bid_left else bid_left
        room = max_notional_usdt - notional
        if take * ask.price >= room:
            amount += room / ask.price
            limit = SizeLimit.MAX_TRADE_SIZE
            break
        amount += take
        notional += take * ask.price
        ask_left -= take
        bid_left -= take
        if ask_left == _ZERO:
            i += 1
            ask_left = asks[i].amount if i < len(asks) else _ZERO
        if bid_left == _ZERO:
            j += 1
            bid_left = bids[j].amount if j < len(bids) else _ZERO
    if amount <= _ZERO:
        return None
    rounded = common_amount(buy_spec, sell_spec, amount)
    if rounded is None:
        return None
    buy = fill_amount(asks, rounded)
    sell = fill_amount(bids, rounded)
    if buy is None or sell is None:  # cannot happen: rounded <= amount walked
        return None
    if below_minimum(buy_spec, rounded, buy.notional_usdt) or below_minimum(
        sell_spec, rounded, sell.notional_usdt
    ):
        return None
    economics = trade_economics(
        buy,
        sell,
        buy_fee_rate=buy_fee_rate,
        sell_fee_rate=sell_fee_rate,
        rebalancing_cost_bps=rebalancing_cost_bps,
    )
    return MaxProfitableSize(economics=economics, limited_by=limit)
