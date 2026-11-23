"""Latest order book per (exchange, symbol), with its synchronisation status.

A book is usable for calculations only when it is ``LIVE``, not crossed and fresh
(age below ``max_book_age_ms``, measured on the local monotonic clock).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum

from arbitrage.clock import Clock
from arbitrage.models import InvalidationReason, OrderBook


class BookStatus(StrEnum):
    SYNCING = "syncing"  # no data yet, or (re)synchronisation in progress
    LIVE = "live"


@dataclass(slots=True)
class BookEntry:
    exchange: str
    symbol: str
    status: BookStatus
    status_since_mono_ns: int
    book: OrderBook | None = None  # last received book, kept for diagnostics when invalid
    invalid_reason: InvalidationReason | None = None

    def is_valid(self, now_mono_ns: int, max_age_ms: float) -> bool:
        book = self.book
        return (
            self.status is BookStatus.LIVE
            and book is not None
            and not book.is_crossed
            and book.age_ms(now_mono_ns) <= max_age_ms
        )


class BookStore:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._entries: dict[tuple[str, str], BookEntry] = {}

    def register(self, exchange: str, symbol: str) -> BookEntry:
        key = (exchange, symbol)
        entry = self._entries.get(key)
        if entry is None:
            entry = BookEntry(
                exchange=exchange,
                symbol=symbol,
                status=BookStatus.SYNCING,
                status_since_mono_ns=self._clock.monotonic_ns(),
            )
            self._entries[key] = entry
        return entry

    def apply(self, book: OrderBook) -> BookEntry:
        entry = self.register(book.exchange, book.symbol)
        if entry.status is not BookStatus.LIVE:
            entry.status = BookStatus.LIVE
            entry.status_since_mono_ns = book.received_mono_ns
            entry.invalid_reason = None
        entry.book = book
        return entry

    def invalidate(self, exchange: str, symbol: str, reason: InvalidationReason) -> BookEntry:
        entry = self.register(exchange, symbol)
        if entry.status is not BookStatus.SYNCING or entry.invalid_reason is None:
            entry.status_since_mono_ns = self._clock.monotonic_ns()
        entry.status = BookStatus.SYNCING
        entry.invalid_reason = reason
        return entry

    def get(self, exchange: str, symbol: str) -> BookEntry | None:
        return self._entries.get((exchange, symbol))

    def __iter__(self) -> Iterator[BookEntry]:
        return iter(list(self._entries.values()))

    def __len__(self) -> int:
        return len(self._entries)
