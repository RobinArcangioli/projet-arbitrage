"""Execution decision for one direction of the link (milestone 2.3, D39): pure, no I/O.

A position is opened when, at that instant:

1. both books are valid (D11, D18) and their last update arrived within
   ``execution.max_lag_ms`` of its exchange timestamp (stricter freshness for execution);
2. buying ``position_usdc`` on the buy exchange's asks and selling the same quantity on
   the sell exchange's bids nets at least ``min_net_profit_bps``, taker fees included and
   no rebalancing cost (no transfer before milestone 2.6, D37);
3. both legs' prices stay within ``price_coherence.max_deviation_bps`` of the median mid
   price of the reference exchanges (at least one of them valid);
4. the engine's holdings cover the position: USDC on the buy exchange, the asset on the
   sell exchange.

No persistence is required: opportunities last 0.8 s at the median (D35), and the checks
above replace it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from statistics import median

from arbitrage.config import ExecutionSection
from arbitrage.engine.evaluate import SizeSettings, evaluate_pair
from arbitrage.engine.types import BPS, PairEvaluation, TradeEconomics
from arbitrage.fees import FeeProvider
from arbitrage.market_registry import MarketRegistry
from arbitrage.orderbook.store import BookStore

_ZERO = Decimal(0)
_ONE = Decimal(1)


class Skip(StrEnum):
    """Why a direction is not executed now (counted, never alerted)."""

    BOOK_INVALID = "book_invalid"
    LAGGING = "lagging"
    NOT_EVALUABLE = "not_evaluable"  # depth, minimums, market rules or fees missing
    BELOW_THRESHOLD = "below_threshold"
    NO_REFERENCE = "no_reference"  # no valid book on the reference exchanges
    INCOHERENT_PRICE = "incoherent_price"
    NO_USDC = "no_usdc"  # buy exchange: not enough USDC in the holdings
    NO_ASSET = "no_asset"  # sell exchange: not enough of the asset in the holdings


@dataclass(frozen=True, slots=True)
class Holdings:
    usdc: Decimal
    asset: Decimal


@dataclass(frozen=True, slots=True)
class Plan:
    symbol: str
    buy_exchange: str
    sell_exchange: str
    economics: TradeEconomics  # at the position size, as detected
    reference_mid: Decimal  # median mid of the reference exchanges
    decided_mono_ns: int
    decided_utc_ns: int

    @property
    def quantity(self) -> Decimal:
        return self.economics.amount

    @property
    def buy_quote(self) -> Decimal:
        """USDC equivalent of the quantity on the buy exchange's asks (Gate EU's market
        buy is given in USDC, D37)."""
        return self.economics.buy.notional_usdc

    @property
    def net_bps(self) -> Decimal:
        return self.economics.net_bps


class Decider:
    def __init__(
        self,
        execution: ExecutionSection,
        *,
        store: BookStore,
        markets: MarketRegistry,
        fees: FeeProvider,
    ) -> None:
        self._execution = execution
        self._store = store
        self._markets = markets
        self._fees = fees
        self._symbol = execution.symbol
        self._max_lag_ms = float(execution.max_lag_ms)
        self._max_deviation = execution.price_coherence.max_deviation_bps
        self._references = [e.value for e in execution.price_coherence.reference_exchanges]
        self._sizes = SizeSettings(
            reference_trade_size_usdc=execution.position_usdc,
            max_trade_size_usdc=execution.position_usdc,
            rebalancing_cost_bps=_ZERO,
        )

    def decide(
        self,
        buy: str,
        sell: str,
        holdings: Mapping[str, Holdings],
        now_mono_ns: int,
        now_utc_ns: int,
    ) -> Plan | Skip:
        evaluation = self._evaluate(buy, sell, now_mono_ns, now_utc_ns)
        if not isinstance(evaluation, PairEvaluation):
            return evaluation
        economics = evaluation.reference
        if economics.net_bps < self._execution.min_net_profit_bps:
            return Skip.BELOW_THRESHOLD
        reference = self.reference_mid(now_mono_ns)
        if reference is None:
            return Skip.NO_REFERENCE
        for price in (economics.buy.vwap, economics.sell.vwap):
            if abs(price / reference - _ONE) * BPS > self._max_deviation:
                return Skip.INCOHERENT_PRICE
        if holdings[buy].usdc < economics.buy_cost_usdc:
            return Skip.NO_USDC
        if holdings[sell].asset < economics.amount * (_ONE + economics.sell_fee_rate):
            return Skip.NO_ASSET
        return Plan(
            symbol=self._symbol,
            buy_exchange=buy,
            sell_exchange=sell,
            economics=economics,
            reference_mid=reference,
            decided_mono_ns=now_mono_ns,
            decided_utc_ns=now_utc_ns,
        )

    def reference_mid(self, now_mono_ns: int) -> Decimal | None:
        """Median mid price of the valid reference books (None: none valid)."""
        return median_mid(self._store, self._references, self._symbol, now_mono_ns)

    def _evaluate(
        self, buy: str, sell: str, now_mono_ns: int, now_utc_ns: int
    ) -> PairEvaluation | Skip:
        store = self._store
        books = []
        for exchange in (buy, sell):
            entry = store.get(exchange, self._symbol)
            if entry is None or entry.book is None or not store.is_valid(entry, now_mono_ns):
                return Skip.BOOK_INVALID
            latency = entry.book.exchange_latency_ms
            if latency is not None and latency > self._max_lag_ms:
                return Skip.LAGGING
            books.append(entry.book)
        buy_spec = self._markets.get(buy, self._symbol)
        sell_spec = self._markets.get(sell, self._symbol)
        if buy_spec is None or sell_spec is None:
            return Skip.NOT_EVALUABLE
        try:
            buy_fee = self._fees.taker_fee(buy, self._symbol)
            sell_fee = self._fees.taker_fee(sell, self._symbol)
        except KeyError:
            return Skip.NOT_EVALUABLE
        result = evaluate_pair(
            buy_book=books[0],
            sell_book=books[1],
            buy_spec=buy_spec,
            sell_spec=sell_spec,
            buy_fee_rate=buy_fee,
            sell_fee_rate=sell_fee,
            sizes=self._sizes,
            now_mono_ns=now_mono_ns,
            now_utc_ns=now_utc_ns,
        )
        return result if isinstance(result, PairEvaluation) else Skip.NOT_EVALUABLE


def median_mid(
    store: BookStore, exchanges: Sequence[str], symbol: str, now_mono_ns: int
) -> Decimal | None:
    mids = []
    for exchange in exchanges:
        entry = store.get(exchange, symbol)
        if entry is None or entry.book is None or not store.is_valid(entry, now_mono_ns):
            continue
        bid, ask = entry.book.best_bid, entry.book.best_ask
        if bid is not None and ask is not None:
            mids.append((bid.price + ask.price) / 2)
    return median(mids) if mids else None
