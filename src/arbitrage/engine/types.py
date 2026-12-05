"""Results of the detection engine, consumed by alerts and storage (milestone 4).

Every price, amount and money value is a ``Decimal``; money is in USDC (docs/DECISIONS.md
D1). Rates are fractions (0.001 = 0.1 %), spreads are in basis points (1 bps = 0.01 %).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

BPS = Decimal(10_000)


@dataclass(frozen=True, slots=True)
class Fill:
    """``amount`` of the base asset taken from one book side, best level first."""

    amount: Decimal
    notional_usdc: Decimal  # sum of price x amount over the levels used
    levels: int  # number of levels touched

    @property
    def vwap(self) -> Decimal:
        return self.notional_usdc / self.amount


@dataclass(frozen=True, slots=True)
class TradeEconomics:
    """Buy ``amount`` on one exchange and sell it on another, both as taker orders.

    Specification section 3.2, with USDC on both legs (no conversion, D1)::

        buy_cost_usdc      = buy VWAP x amount x (1 + buy fee)
        sell_proceeds_usdc = sell VWAP x amount x (1 - sell fee)
        rebalancing_usdc   = buy_cost_usdc x rebalancing_cost_bps / 10 000
        net_profit_usdc    = sell_proceeds_usdc - buy_cost_usdc - rebalancing_usdc
        net_bps            = net_profit_usdc / buy_cost_usdc x 10 000
    """

    amount: Decimal
    buy: Fill
    sell: Fill
    buy_fee_rate: Decimal
    sell_fee_rate: Decimal
    buy_fee_usdc: Decimal
    sell_fee_usdc: Decimal
    buy_cost_usdc: Decimal
    sell_proceeds_usdc: Decimal
    rebalancing_usdc: Decimal
    net_profit_usdc: Decimal
    net_bps: Decimal
    # Before fees: (sell VWAP - buy VWAP) / buy VWAP x 10 000.
    gross_bps: Decimal
    # Fees of both legs and rebalancing, in bps of buy_cost_usdc (like net_bps).
    fees_bps: Decimal
    rebalancing_bps: Decimal


class SizeLimit(StrEnum):
    """What stopped the search for the maximum profitable size."""

    PROFITABILITY = "profitability"  # the next unit would no longer be profitable
    MAX_TRADE_SIZE = "max_trade_size"  # detection.max_trade_size_usdc reached
    BOOK_DEPTH = "book_depth"  # every level kept in the books was used


@dataclass(frozen=True, slots=True)
class MaxProfitableSize:
    """Largest amount whose every unit is still profitable (section 3.3)."""

    economics: TradeEconomics
    limited_by: SizeLimit

    @property
    def amount(self) -> Decimal:
        return self.economics.amount


class Unavailable(StrEnum):
    """Why a pair could not be evaluated at the reference size."""

    BOOK_INVALID = "book_invalid"  # syncing, crossed or stale (orderbook/store.py)
    NO_MARKET = "no_market"  # market constraints not discovered yet
    NO_FEES = "no_fees"
    INSUFFICIENT_DEPTH = "insufficient_depth"  # the kept levels hold less than the size
    BELOW_MINIMUM = "below_minimum"  # amount or cost under an exchange minimum


@dataclass(frozen=True, slots=True)
class PairEvaluation:
    """One ordered pair (buy on ``buy_exchange``, sell on ``sell_exchange``) at one instant."""

    symbol: str
    buy_exchange: str
    sell_exchange: str
    reference: TradeEconomics  # at detection.reference_trade_size_usdc
    max_size: MaxProfitableSize | None  # None: not even the best levels are profitable
    buy_book_age_ms: float
    sell_book_age_ms: float
    at_mono_ns: int
    at_utc_ns: int

    @property
    def net_bps(self) -> Decimal:
        return self.reference.net_bps

    @property
    def net_profit_usdc(self) -> Decimal:
        return self.reference.net_profit_usdc


@dataclass(frozen=True, slots=True)
class OpportunityKey:
    """Specification section 3.5: one opportunity per (asset, buy exchange, sell exchange)."""

    symbol: str  # identical on both legs, e.g. "BTC/USDC" (D1)
    buy_exchange: str
    sell_exchange: str

    @property
    def asset(self) -> str:
        return self.symbol.partition("/")[0]

    def __str__(self) -> str:
        return f"{self.asset} {self.buy_exchange}->{self.sell_exchange}"


@dataclass(frozen=True, slots=True)
class OpportunityOpened:
    """The opportunity stayed above the threshold for ``min_persistence_ms``."""

    key: OpportunityKey
    threshold_bps: Decimal  # detection.min_net_profit_bps when it started
    min_net_profit_usdc: Decimal
    reference_size_usdc: Decimal
    started_utc_ns: int
    opened_utc_ns: int
    evaluation: PairEvaluation  # latest evaluation above the threshold


class CloseReason(StrEnum):
    BELOW_THRESHOLD = "below_threshold"  # net spread under the threshold (or pair invalid)
    SHUTDOWN = "shutdown"  # service stopping


@dataclass(frozen=True, slots=True)
class OpportunityClosed:
    """A finished opportunity, recorded as ``[threshold : max]`` and a duration (3.5)."""

    key: OpportunityKey
    threshold_bps: Decimal  # lower bound of the range (threshold in force at the start)
    min_net_profit_usdc: Decimal
    reference_size_usdc: Decimal
    started_utc_ns: int
    ended_utc_ns: int
    duration_ms: float
    peak: PairEvaluation  # evaluation with the highest net spread (upper bound)
    reason: CloseReason

    @property
    def max_net_bps(self) -> Decimal:
        return self.peak.net_bps

    @property
    def gross_bps_at_max(self) -> Decimal:
        return self.peak.reference.gross_bps


@dataclass(frozen=True, slots=True)
class OpportunityDiscarded:
    """Above the threshold for less than ``min_persistence_ms``: neither recorded nor
    alerted (section 3.5), only counted."""

    key: OpportunityKey
    duration_ms: float


OpportunityEvent = OpportunityOpened | OpportunityClosed | OpportunityDiscarded
