"""Latest order book per (exchange, symbol), with its synchronisation status.

A book is usable for calculations only when it is ``LIVE``, not crossed and fresh, all
measured on the local monotonic clock (see ``docs/DECISIONS.md`` D11). A book is fresh
when one of these holds:

* ``UPDATED``: it was updated within ``max_age_ms`` (``detection.max_book_age_ms``);
* ``QUIET``: it has not changed for longer than that, but every connection of its
  exchange delivered a frame within ``max_age_ms``. Exchanges push a book only when it
  changes, so the data is still current. This holds for at most ``max_quiet_age_ms``
  (``connectors.book_silence_timeout_s``), after which the connector restarts the session
  anyway.

A connection that goes silent therefore excludes its books after ``max_age_ms``, as
before. A quiet book on a live connection stays usable.

Local times alone cannot see a stream that arrives late: a delayed connection keeps
delivering frames, so its books look fresh while they describe the market of several
seconds ago. A fresh book is therefore ``LAGGING``, and excluded, when (D18):

* its last update reached us more than ``max_lag_ms`` (``detection.max_exchange_lag_ms``)
  after the exchange timestamp it carries, until an update arrives in time; or
* any book of the same exchange received such a late update within ``max_age_ms``: the
  connection is late, so an unchanged book on it may hide changes not received yet.

The first book of a synchronisation is not judged by its own lag (D22): a subscription
snapshot may carry the time of the book's last change, not of the message (Phemex: seconds
old on a quiet market). The next update of that book is judged, and so are the updates of
the other books on the same connection, which reveal a late stream.

Updates without an exchange timestamp (REST snapshots, D4) cannot be measured and pass
the first rule. Exchanges that send no timestamp at all cannot be enabled (D19).

A market that an exchange does not list keeps the ``NOT_LISTED`` reason (D21): it is not
monitored there, and the health report, metrics, system alerts and spread samples leave it
out instead of reporting a failure.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum

from arbitrage.clock import NS_PER_MS, Clock
from arbitrage.models import InvalidationReason, OrderBook


class BookStatus(StrEnum):
    SYNCING = "syncing"  # no data yet, or (re)synchronisation in progress
    LIVE = "live"


class Freshness(StrEnum):
    UPDATED = "updated"  # updated within max_age_ms
    QUIET = "quiet"  # unchanged for longer, while every connection of the exchange is alive
    LAGGING = "lagging"  # fresh locally, but the exchange's stream arrives late
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class FreshnessPolicy:
    max_age_ms: float  # detection.max_book_age_ms
    max_quiet_age_ms: float  # connectors.book_silence_timeout_s, in milliseconds
    max_lag_ms: float  # detection.max_exchange_lag_ms

    def __post_init__(self) -> None:
        if not 0 < self.max_age_ms <= self.max_quiet_age_ms:
            raise ValueError("expected 0 < max_age_ms <= max_quiet_age_ms")
        if not self.max_lag_ms > 0:
            raise ValueError("expected 0 < max_lag_ms")


@dataclass(slots=True)
class BookEntry:
    exchange: str
    symbol: str
    status: BookStatus
    status_since_mono_ns: int
    book: OrderBook | None = None  # last received book, kept for diagnostics when invalid
    invalid_reason: InvalidationReason | None = None
    # False for the first book of a synchronisation: its lag is not judged (see above).
    lag_checked: bool = True

    @property
    def not_listed(self) -> bool:
        """The exchange does not list this market: it is not monitored there (D21)."""
        return self.invalid_reason is InvalidationReason.NOT_LISTED


class BookStore:
    def __init__(self, clock: Clock, policy: FreshnessPolicy) -> None:
        self._clock = clock
        self._policy = policy
        self._entries: dict[tuple[str, str], BookEntry] = {}
        # Per exchange: every connection of the current session delivered a frame at or
        # after this time.
        self._alive_mono_ns: dict[str, int] = {}
        # Per exchange: local receive time of the last update that arrived late.
        self._late_mono_ns: dict[str, int] = {}

    @property
    def policy(self) -> FreshnessPolicy:
        return self._policy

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

    def apply(self, book: OrderBook, *, first_after_sync: bool = False) -> BookEntry:
        entry = self.register(book.exchange, book.symbol)
        if entry.status is not BookStatus.LIVE:
            entry.status = BookStatus.LIVE
            entry.status_since_mono_ns = book.received_mono_ns
            entry.invalid_reason = None
        entry.book = book
        entry.lag_checked = not first_after_sync
        if entry.lag_checked and self.is_late(book):
            self._late_mono_ns[book.exchange] = book.received_mono_ns
        return entry

    def invalidate(self, exchange: str, symbol: str, reason: InvalidationReason) -> BookEntry:
        entry = self.register(exchange, symbol)
        if entry.status is not BookStatus.SYNCING or entry.invalid_reason is None:
            entry.status_since_mono_ns = self._clock.monotonic_ns()
        entry.status = BookStatus.SYNCING
        entry.invalid_reason = reason
        return entry

    def mark_alive(self, exchange: str, connections_alive_mono_ns: int) -> None:
        """Every connection of ``exchange`` delivered a frame at or after this time."""
        self._alive_mono_ns[exchange] = connections_alive_mono_ns

    def connections_alive_mono_ns(self, exchange: str) -> int | None:
        return self._alive_mono_ns.get(exchange)

    def is_late(self, book: OrderBook) -> bool:
        """The book reached us more than ``max_lag_ms`` after its exchange timestamp."""
        latency_ms = book.exchange_latency_ms
        return latency_ms is not None and latency_ms > self._policy.max_lag_ms

    def exchange_lagging(self, exchange: str, now_mono_ns: int) -> bool:
        """A book of ``exchange`` received a late update within ``max_age_ms``."""
        late = self._late_mono_ns.get(exchange)
        return late is not None and (now_mono_ns - late) / NS_PER_MS < self._policy.max_age_ms

    def freshness(self, entry: BookEntry, now_mono_ns: int) -> Freshness:
        book = entry.book
        if book is None:
            return Freshness.STALE
        age_ms = book.age_ms(now_mono_ns)
        if age_ms < self._policy.max_age_ms:  # spec 3.4: age < max_book_age_ms
            fresh = Freshness.UPDATED
        else:
            alive = self._alive_mono_ns.get(entry.exchange)
            if (
                alive is None
                or (now_mono_ns - alive) / NS_PER_MS >= self._policy.max_age_ms
                or age_ms > self._policy.max_quiet_age_ms
            ):
                return Freshness.STALE
            fresh = Freshness.QUIET
        late = entry.lag_checked and self.is_late(book)
        if late or self.exchange_lagging(entry.exchange, now_mono_ns):
            return Freshness.LAGGING
        return fresh

    def is_valid(self, entry: BookEntry, now_mono_ns: int) -> bool:
        book = entry.book
        return (
            entry.status is BookStatus.LIVE
            and book is not None
            and not book.is_crossed
            and self.freshness(entry, now_mono_ns) in _USABLE
        )

    def get(self, exchange: str, symbol: str) -> BookEntry | None:
        return self._entries.get((exchange, symbol))

    def __iter__(self) -> Iterator[BookEntry]:
        return iter(list(self._entries.values()))

    def __len__(self) -> int:
        return len(self._entries)


_USABLE = frozenset({Freshness.UPDATED, Freshness.QUIET})
