"""Core domain models shared across the application.

Prices and amounts are always ``Decimal``; floats are never used for financial values.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from arbitrage.clock import NS_PER_MS


@dataclass(frozen=True, slots=True)
class BookLevel:
    """One price level of an order book side."""

    price: Decimal
    amount: Decimal  # in units of the base asset


@dataclass(frozen=True, slots=True)
class OrderBook:
    """Immutable top-of-book snapshot of one market on one exchange.

    ``bids`` are sorted by strictly decreasing price, ``asks`` by strictly increasing price,
    so index 0 is always the best level.
    """

    exchange: str
    symbol: str  # unified symbol, e.g. "BTC/USDT"
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    received_mono_ns: int  # local monotonic receive time
    received_utc_ns: int  # local UTC receive time (ns since epoch)
    exchange_ts_ms: int | None  # exchange event time if the exchange provides one
    sequence: int | None  # exchange update id / nonce if provided

    @property
    def best_bid(self) -> BookLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> BookLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def is_crossed(self) -> bool:
        """True when the best bid is at or above the best ask (inconsistent book)."""
        bid, ask = self.best_bid, self.best_ask
        return bid is not None and ask is not None and bid.price >= ask.price

    def age_ms(self, now_mono_ns: int) -> float:
        """Time elapsed since the book was received locally."""
        return (now_mono_ns - self.received_mono_ns) / NS_PER_MS

    @property
    def exchange_latency_ms(self) -> float | None:
        """Exchange event time to local receive time, if the exchange sent a timestamp."""
        if self.exchange_ts_ms is None:
            return None
        return self.received_utc_ns / NS_PER_MS - self.exchange_ts_ms


@dataclass(frozen=True, slots=True)
class OrderBookUpdate:
    """Event emitted by a connector each time a book changes."""

    book: OrderBook
    first_after_sync: bool  # first update after a (re)connection or resynchronisation


class PrecisionMode(StrEnum):
    """How an exchange expresses price and amount precision (ccxt ``precisionMode``)."""

    TICK_SIZE = "tick_size"  # precision is the smallest increment, e.g. 0.01
    SIGNIFICANT_DIGITS = "significant_digits"  # precision is a number of significant digits
    DECIMAL_PLACES = "decimal_places"  # precision is a number of decimal places


@dataclass(frozen=True, slots=True)
class MarketSpec:
    """Trading constraints of one market, discovered over REST at connection time.

    Amounts are in units of the base asset; costs are in USDT (the quote currency).
    ``None`` means the exchange does not publish that constraint.
    """

    exchange: str
    symbol: str  # unified symbol, e.g. "BTC/USDT"
    market_id: str  # exchange-native id, e.g. "BTCUSDT", "BTC-USDT", "tBTCUST"
    precision_mode: PrecisionMode  # how price_precision is expressed
    price_precision: Decimal | None
    amount_precision: Decimal | None
    min_amount: Decimal | None
    min_cost_usdt: Decimal | None
    # How amount_precision is expressed, when it differs from precision_mode (Bitfinex).
    amount_precision_mode: PrecisionMode | None = None

    @property
    def amount_mode(self) -> PrecisionMode:
        return self.amount_precision_mode or self.precision_mode


class InvalidationReason(StrEnum):
    """Why a book was excluded from calculations."""

    DISCONNECTED = "disconnected"
    SEQUENCE_GAP = "sequence_gap"  # sequence gap or checksum mismatch detected
    CROSSED_BOOK = "crossed_book"
    STALE_STREAM = "stale_stream"  # no message / no book update within a silence timeout
    MALFORMED = "malformed"
    UNAVAILABLE = "unavailable"  # market inactive or not the expected one on the exchange
    NOT_LISTED = "not_listed"  # the exchange does not list the market: not monitored there
    STOPPED = "stopped"


class ConnectorState(StrEnum):
    STOPPED = "stopped"
    CONNECTING = "connecting"
    CONNECTED = "connected"  # at least one book update received in the current session
    BACKOFF = "backoff"  # waiting before the next reconnection attempt


class ConnectorEventKind(StrEnum):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    RESYNC = "resync"
    SYMBOL_UNAVAILABLE = "symbol_unavailable"


@dataclass(frozen=True, slots=True)
class ConnectorEvent:
    """Connection lifecycle event (persisted to ``connector_events`` from milestone 4)."""

    kind: ConnectorEventKind
    exchange: str
    at_utc_ns: int
    symbol: str | None = None
    reason: InvalidationReason | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ConnectorHealth:
    exchange: str
    state: ConnectorState
    symbols: tuple[str, ...]
    reconnects: int
    session_started_utc_ns: int | None
    last_message_mono_ns: int | None
    last_error: str | None
