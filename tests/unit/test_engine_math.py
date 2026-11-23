"""VWAP, market constraints, profit net of fees and maximum profitable size, on books built
by hand. Every expected value below is worked out by hand in the comments."""

from __future__ import annotations

from decimal import Decimal

import pytest

from arbitrage.engine.book_math import amount_for_notional, fill_amount
from arbitrage.engine.constraints import below_minimum, common_amount, floor_amount
from arbitrage.engine.economics import max_profitable_size, trade_economics
from arbitrage.engine.evaluate import SizeSettings, evaluate_pair
from arbitrage.engine.types import (
    Fill,
    MaxProfitableSize,
    PairEvaluation,
    SizeLimit,
    Unavailable,
)
from arbitrage.models import BookLevel, MarketSpec, PrecisionMode
from tests.helpers import make_book, market_spec

D = Decimal


def levels(*rows: tuple[str, str]) -> tuple[BookLevel, ...]:
    return tuple(BookLevel(D(price), D(amount)) for price, amount in rows)


ASKS = levels(("100", "1"), ("101", "2"), ("103", "5"))  # worth 100 + 202 + 515 = 817 USDT


# -- VWAP ------------------------------------------------------------------------------


def test_fill_across_levels() -> None:
    fill = fill_amount(ASKS, D("2.5"))  # 1 @ 100 + 1.5 @ 101 = 100 + 151.5
    assert fill == Fill(amount=D("2.5"), notional_usdt=D("251.5"), levels=2)
    assert fill.vwap == D("100.6")


def test_fill_ending_exactly_on_a_level() -> None:
    fill = fill_amount(ASKS, D(3))  # 1 @ 100 + 2 @ 101 = 302
    assert fill is not None
    assert (fill.notional_usdt, fill.levels) == (D(302), 2)


def test_fill_needs_enough_depth() -> None:
    assert fill_amount(ASKS, D(8)) is not None  # all levels: 1 + 2 + 5
    assert fill_amount(ASKS, D("8.00001")) is None
    with pytest.raises(ValueError, match="positive"):
        fill_amount(ASKS, D(0))


def test_amount_for_a_notional() -> None:
    assert amount_for_notional(ASKS, D("251.5")) == D("2.5")  # 1 + 151.5 / 101
    assert amount_for_notional(ASKS, D(302)) == D(3)  # level 2 exactly
    assert amount_for_notional(ASKS, D(50)) == D("0.5")  # within the best level
    assert amount_for_notional(ASKS, D(817)) == D(8)
    assert amount_for_notional(ASKS, D("817.01")) is None
    with pytest.raises(ValueError, match="positive"):
        amount_for_notional(ASKS, D(-1))


# -- market constraints ------------------------------------------------------------------


def test_floor_amount_in_every_precision_mode() -> None:
    assert floor_amount(market_spec(amount_step="0.001"), D("1.23456")) == D("1.234")
    assert floor_amount(market_spec(amount_step="0.001"), D("1.234")) == D("1.234")
    places = market_spec(amount_step="8", mode=PrecisionMode.DECIMAL_PLACES)
    assert floor_amount(places, D("0.123456789")) == D("0.12345678")
    digits = market_spec(amount_step="3", mode=PrecisionMode.SIGNIFICANT_DIGITS)
    assert floor_amount(digits, D("123.456")) == D(123)
    assert floor_amount(digits, D("0.0012345")) == D("0.00123")
    assert floor_amount(market_spec(amount_step=None), D("1.23456")) == D("1.23456")


def test_bitfinex_amounts_use_decimal_places() -> None:
    # Prices in significant digits, amounts with up to 8 decimals.
    spec = MarketSpec(
        exchange="bitfinex",
        symbol="BTC/USDT",
        market_id="tBTCUST",
        precision_mode=PrecisionMode.SIGNIFICANT_DIGITS,
        amount_precision_mode=PrecisionMode.DECIMAL_PLACES,
        price_precision=D(5),
        amount_precision=D(8),
        min_amount=None,
        min_cost_usdt=None,
    )
    assert floor_amount(spec, D("0.0817123456789")) == D("0.08171234")


def test_common_amount_satisfies_both_legs() -> None:
    fine, coarse = market_spec(amount_step="0.0001"), market_spec(amount_step="0.01")
    assert common_amount(fine, coarse, D("1.23456")) == D("1.23")
    assert common_amount(coarse, fine, D("1.23456")) == D("1.23")
    assert common_amount(fine, coarse, D("0.009")) is None  # rounds to zero
    # Steps 0.3 and 0.2: 1.0 -> 0.9 -> 0.8, which is not a multiple of 0.3.
    odd, even = market_spec(amount_step="0.3"), market_spec(amount_step="0.2")
    assert common_amount(odd, even, D(1)) is None


def test_minimum_amount_and_cost() -> None:
    spec = market_spec(min_amount="0.001", min_cost_usdt="5")
    assert not below_minimum(spec, D("0.001"), D(5))  # boundaries are valid
    assert below_minimum(spec, D("0.0009"), D(100))
    assert below_minimum(spec, D(1), D("4.99"))
    assert not below_minimum(market_spec(), D("0.00000001"), D("0.01"))  # none published


# -- profit net of fees (section 3.2) ----------------------------------------------------

BUY = Fill(amount=D("2.5"), notional_usdt=D("251.5"), levels=2)  # VWAP 100.6
SELL = Fill(amount=D("2.5"), notional_usdt=D("254.75"), levels=2)  # 2 @ 102 + 0.5 @ 101.5


def test_trade_economics_by_hand() -> None:
    economics = trade_economics(
        BUY, SELL, buy_fee_rate=D("0.001"), sell_fee_rate=D("0.002"), rebalancing_cost_bps=D(2)
    )
    # buy cost   = 251.5 x 1.001             = 251.7515
    # proceeds   = 254.75 x (1 - 0.002)      = 254.2405
    # rebalancing = 251.7515 x 2 / 10 000    = 0.0503503
    # net        = 254.2405 - 251.7515 - 0.0503503 = 2.4386497
    assert economics.buy_fee_usdt == D("0.2515")
    assert economics.sell_fee_usdt == D("0.50950")
    assert economics.buy_cost_usdt == D("251.7515")
    assert economics.sell_proceeds_usdt == D("254.24050")
    assert economics.rebalancing_usdt == D("0.0503503")
    assert economics.net_profit_usdt == D("2.4386497")
    # net / cost = 2.4386497 / 251.7515 = 96.8673 bps
    assert round(economics.net_bps, 4) == D("96.8673")
    # gross = (254.75 - 251.5) / 251.5 = 3.25 / 251.5 = 129.2247 bps
    assert round(economics.gross_bps, 4) == D("129.2247")
    # fees = (0.2515 + 0.5095) / 251.7515 = 30.2282 bps; rebalancing exactly 2 bps
    assert round(economics.fees_bps, 4) == D("30.2282")
    assert economics.rebalancing_bps == D(2)


def test_negative_net_and_zero_fees() -> None:
    free = trade_economics(
        BUY, SELL, buy_fee_rate=D(0), sell_fee_rate=D(0), rebalancing_cost_bps=D(0)
    )
    assert free.net_profit_usdt == D("3.25")  # gross spread only
    assert free.net_bps == free.gross_bps
    losing = trade_economics(
        SELL, BUY, buy_fee_rate=D("0.001"), sell_fee_rate=D("0.001"), rebalancing_cost_bps=D(0)
    )
    # buy 254.75 x 1.001 = 255.00475, sell 251.5 x 0.999 = 251.2485 -> -3.75625
    assert losing.net_profit_usdt == D("-3.75625")


def test_legs_must_have_the_same_amount() -> None:
    with pytest.raises(ValueError, match="legs differ"):
        trade_economics(
            BUY,
            Fill(amount=D(1), notional_usdt=D(100), levels=1),
            buy_fee_rate=D(0),
            sell_fee_rate=D(0),
            rebalancing_cost_bps=D(0),
        )


# -- maximum profitable size (section 3.3) -------------------------------------------------

ZERO, MAX_NOTIONAL = D(0), D(50_000)
A_ASKS = levels(("100", "1"), ("100.5", "1"), ("101", "5"))
B_BIDS = levels(("101", "1.5"), ("100.6", "1"), ("100", "5"))


def _max_size(
    asks: tuple[BookLevel, ...],
    bids: tuple[BookLevel, ...],
    *,
    buy_spec: MarketSpec | None = None,
    sell_spec: MarketSpec | None = None,
    rebalancing_cost_bps: Decimal = ZERO,
    max_notional_usdt: Decimal = MAX_NOTIONAL,
) -> MaxProfitableSize | None:
    return max_profitable_size(
        asks,
        bids,
        buy_spec=buy_spec or market_spec(),
        sell_spec=sell_spec or market_spec("okx"),
        buy_fee_rate=D("0.001"),
        sell_fee_rate=D("0.001"),
        rebalancing_cost_bps=rebalancing_cost_bps,
        max_notional_usdt=max_notional_usdt,
    )


def test_max_size_stops_when_the_next_unit_is_not_profitable() -> None:
    # Marginal buy = ask x 1.001, marginal sell = bid x 0.999:
    #   100   -> 100.1     vs 101 -> 100.899   take 1   (ask level 1 used up)
    #   100.5 -> 100.6005  vs 101 -> 100.899   take 0.5 (bid level 1 used up)
    #   100.5 -> 100.6005  vs 100.6 -> 100.4994  stop
    result = _max_size(A_ASKS, B_BIDS)
    assert result is not None
    assert result.amount == D("1.5")
    assert result.limited_by is SizeLimit.PROFITABILITY
    economics = result.economics
    # buy 150.25 x 1.001 = 150.40025, sell 151.5 x 0.999 = 151.3485 -> 0.94825
    assert economics.buy.notional_usdt == D("150.25")
    assert economics.net_profit_usdt == D("0.94825")


def test_rebalancing_counts_in_the_marginal_cost() -> None:
    # 60 bps of rebalancing: 100 x 1.001 x 1.006 = 100.7006 < 100.899 (take 1), then
    # 100.5 x 1.001 x 1.006 = 101.204... > 100.899: stop after the first unit.
    result = _max_size(A_ASKS, B_BIDS, rebalancing_cost_bps=D(60))
    assert result is not None
    assert result.amount == D(1)


def test_max_size_is_capped_by_max_trade_size() -> None:
    # 100 USDT on level 1, then 20 / 100.5 = 0.19900497... on level 2, floored to 0.19900.
    result = _max_size(A_ASKS, B_BIDS, max_notional_usdt=D(120))
    assert result is not None
    assert result.amount == D("1.19900")
    assert result.limited_by is SizeLimit.MAX_TRADE_SIZE
    assert result.economics.buy.notional_usdt == D("119.99950")


def test_max_size_limited_by_book_depth() -> None:
    result = _max_size(A_ASKS[:2], B_BIDS[:1])  # bids hold 1.5 only
    assert result is not None
    assert result.amount == D("1.5")
    assert result.limited_by is SizeLimit.BOOK_DEPTH


def test_no_profitable_size() -> None:
    # 100.05 x 0.999 = 99.95 <= 100 x 1.001 = 100.1
    assert _max_size(A_ASKS, levels(("100.05", "1"))) is None
    assert _max_size((), B_BIDS) is None


def test_max_size_respects_steps_and_minimums() -> None:
    coarse = market_spec("okx", amount_step="1")
    result = _max_size(A_ASKS, B_BIDS, sell_spec=coarse)
    assert result is not None
    assert result.amount == D(1)
    assert _max_size(A_ASKS, B_BIDS, sell_spec=market_spec("okx", min_cost_usdt="200")) is None
    assert _max_size(A_ASKS, B_BIDS, buy_spec=market_spec(min_amount="2")) is None


# -- one ordered pair at the reference size ------------------------------------------------

SIZES = SizeSettings(
    reference_trade_size_usdt=D(500),
    max_trade_size_usdt=D(50_000),
    rebalancing_cost_bps=D(2),
)


def _evaluate(**kw: object) -> PairEvaluation | Unavailable:
    params: dict[str, object] = {
        "buy_book": make_book([("99", "10")], [("100", "10"), ("101", "10")], received_mono_ns=0),
        "sell_book": make_book(
            [("100.5", "10"), ("100", "10")],
            [("101", "1")],
            exchange="okx",
            received_mono_ns=200_000_000,
        ),
        "buy_spec": market_spec(),
        "sell_spec": market_spec("okx"),
        "buy_fee_rate": D("0.001"),
        "sell_fee_rate": D("0.001"),
        "sizes": SIZES,
        "now_mono_ns": 500_000_000,
        "now_utc_ns": 1_700_000_000_000_000_000,
    }
    params.update(kw)
    return evaluate_pair(**params)  # type: ignore[arg-type]


def test_pair_at_the_reference_size() -> None:
    result = _evaluate()
    assert isinstance(result, PairEvaluation)
    assert (result.symbol, result.buy_exchange, result.sell_exchange) == (
        "BTC/USDT",
        "binance",
        "okx",
    )
    ref = result.reference
    # 500 USDT buys 5 BTC at 100; they sell at 100.5 for 502.5.
    # cost 500.5, proceeds 502.5 x 0.999 = 501.9975, rebalancing 500.5 x 0.0002 = 0.1001
    # net = 1.3974 USDT = 1.3974 / 500.5 = 27.9201 bps
    assert ref.amount == D(5)
    assert (ref.buy.vwap, ref.sell.vwap) == (D(100), D("100.5"))
    assert ref.net_profit_usdt == D("1.3974")
    assert round(result.net_bps, 4) == D("27.9201")
    assert (result.buy_book_age_ms, result.sell_book_age_ms) == (500.0, 300.0)
    # Max size: 100 x 1.001 x 1.0002 = 100.12 < 100.5 x 0.999 = 100.3995 for 10 BTC, then
    # 101 x 1.001 x 1.0002 = 101.12 > 100.3995: stop at 10.
    assert result.max_size is not None
    assert result.max_size.amount == D(10)


def test_pair_needs_depth_and_minimums() -> None:
    assert _evaluate(sizes=SizeSettings(D(5000), D(50_000), D(2))) is Unavailable.INSUFFICIENT_DEPTH
    thin = make_book([("100.5", "1")], [("101", "1")], exchange="okx")
    assert _evaluate(sell_book=thin) is Unavailable.INSUFFICIENT_DEPTH  # 5 BTC to sell
    expensive = market_spec("okx", min_cost_usdt="1000")
    assert _evaluate(sell_spec=expensive) is Unavailable.BELOW_MINIMUM
    assert _evaluate(buy_spec=market_spec(amount_step="10")) is Unavailable.BELOW_MINIMUM


def test_unprofitable_pair_is_still_evaluated() -> None:
    # The net spread is needed even below the threshold (metrics, spread samples).
    result = _evaluate(
        sell_book=make_book([("100", "10")], [("101", "1")], exchange="okx", received_mono_ns=0)
    )
    assert isinstance(result, PairEvaluation)
    assert result.net_bps < 0
    assert result.max_size is None
