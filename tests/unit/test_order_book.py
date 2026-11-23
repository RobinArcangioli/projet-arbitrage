from __future__ import annotations

from decimal import Decimal

import pytest

from arbitrage.clock import ManualClock
from arbitrage.models import InvalidationReason
from arbitrage.orderbook.store import BookEntry, BookStatus, BookStore, Freshness, FreshnessPolicy
from tests.helpers import TEST_FRESHNESS, make_book

MS = 1_000_000


def test_best_levels() -> None:
    book = make_book([("100.5", "1"), ("100", "2")], [("101", "3"), ("102", "4")])
    assert book.best_bid is not None
    assert book.best_bid.price == Decimal("100.5")
    assert book.best_ask is not None
    assert book.best_ask.amount == Decimal(3)
    assert not book.is_crossed


def test_crossed_when_bid_equals_or_exceeds_ask() -> None:
    assert make_book([("101", "1")], [("101", "1")]).is_crossed
    assert make_book([("102", "1")], [("101", "1")]).is_crossed


def test_one_sided_or_empty_book_is_not_crossed() -> None:
    assert not make_book([("100", "1")], []).is_crossed
    assert not make_book([], []).is_crossed
    assert make_book([], []).best_bid is None


def test_age_and_exchange_latency() -> None:
    book = make_book(
        [("1", "1")],
        [("2", "1")],
        received_mono_ns=10 * MS,
        received_utc_ns=1_700_000_000_250 * MS,
        exchange_ts_ms=1_700_000_000_000,
    )
    assert book.age_ms(now_mono_ns=35 * MS) == 25.0
    assert book.exchange_latency_ms == 250.0
    assert make_book([], []).exchange_latency_ms is None


def _status(entry: BookEntry) -> BookStatus:
    return entry.status  # defeats mypy's narrowing across mutations


def test_store_lifecycle() -> None:
    clock = ManualClock()
    store = BookStore(clock, TEST_FRESHNESS)
    entry = store.register("binance", "BTC/USDT")
    assert _status(entry) is BookStatus.SYNCING
    assert not store.is_valid(entry, clock.monotonic_ns())

    store.apply(make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns()))
    assert _status(entry) is BookStatus.LIVE
    assert store.is_valid(entry, clock.monotonic_ns())

    clock.advance_ms(1499)
    assert store.is_valid(entry, clock.monotonic_ns())
    clock.advance_ms(1)
    # Stale (spec 3.4: age < max_book_age_ms) and no sign of life.
    assert not store.is_valid(entry, clock.monotonic_ns())

    store.invalidate("binance", "BTC/USDT", InvalidationReason.SEQUENCE_GAP)
    assert _status(entry) is BookStatus.SYNCING
    assert entry.invalid_reason is InvalidationReason.SEQUENCE_GAP
    assert entry.book is not None  # last book kept for diagnostics
    assert not store.is_valid(entry, entry.book.received_mono_ns)

    store.apply(make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns()))
    assert store.is_valid(entry, clock.monotonic_ns())
    assert entry.invalid_reason is None


def test_crossed_book_in_store_is_never_valid() -> None:
    clock = ManualClock()
    store = BookStore(clock, TEST_FRESHNESS)
    entry = store.apply(make_book([("101", "1")], [("100", "1")]))
    assert entry.status is BookStatus.LIVE
    assert not store.is_valid(entry, 0)


def test_quiet_book_stays_valid_while_every_connection_is_alive() -> None:
    clock = ManualClock()
    store = BookStore(clock, FreshnessPolicy(max_age_ms=1500, max_quiet_age_ms=10_000))
    entry = store.apply(
        make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns())
    )

    def check() -> tuple[Freshness, bool]:
        now = clock.monotonic_ns()
        return store.freshness(entry, now), store.is_valid(entry, now)

    assert check() == (Freshness.UPDATED, True)
    clock.advance_ms(4000)  # the book has not changed for 4 s...
    assert check() == (Freshness.STALE, False)  # ...and nothing proves the stream is alive
    store.mark_alive("okx", clock.monotonic_ns())  # another exchange proves nothing
    assert check() == (Freshness.STALE, False)
    store.mark_alive("binance", clock.monotonic_ns() - 1600 * MS)  # one connection too quiet
    assert check() == (Freshness.STALE, False)
    store.mark_alive("binance", clock.monotonic_ns() - 1499 * MS)
    assert check() == (Freshness.QUIET, True)
    clock.advance_ms(1)  # no frame since: the connections may be dead
    assert check() == (Freshness.STALE, False)

    clock.advance_ms(5998)  # book age 9999 ms
    store.mark_alive("binance", clock.monotonic_ns())
    assert check() == (Freshness.QUIET, True)
    clock.advance_ms(2)  # beyond the quiet limit (book_silence_timeout_s)
    store.mark_alive("binance", clock.monotonic_ns())
    assert check() == (Freshness.STALE, False)

    store.invalidate("binance", "BTC/USDT", InvalidationReason.DISCONNECTED)
    # A resynchronising book is never valid, whatever its age.
    entry.book = make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns())
    assert check() == (Freshness.UPDATED, False)


def test_freshness_policy_is_consistent() -> None:
    with pytest.raises(ValueError, match="max_age_ms <= max_quiet_age_ms"):
        FreshnessPolicy(max_age_ms=2000, max_quiet_age_ms=1000)
    with pytest.raises(ValueError, match="0 < max_age_ms"):
        FreshnessPolicy(max_age_ms=0, max_quiet_age_ms=1000)


def test_store_iteration_and_lookup() -> None:
    store = BookStore(ManualClock(), TEST_FRESHNESS)
    store.register("binance", "BTC/USDT")
    store.register("binance", "ETH/USDT")
    store.register("binance", "BTC/USDT")
    assert len(store) == 2
    assert {e.symbol for e in store} == {"BTC/USDT", "ETH/USDT"}
    assert store.get("okx", "BTC/USDT") is None
