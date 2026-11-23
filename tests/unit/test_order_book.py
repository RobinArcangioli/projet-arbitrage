from __future__ import annotations

from decimal import Decimal

from arbitrage.clock import ManualClock
from arbitrage.models import InvalidationReason
from arbitrage.orderbook.store import BookEntry, BookStatus, BookStore
from tests.helpers import make_book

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
    store = BookStore(clock)
    entry = store.register("binance", "BTC/USDT")
    assert _status(entry) is BookStatus.SYNCING
    assert not entry.is_valid(clock.monotonic_ns(), max_age_ms=1500)

    store.apply(make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns()))
    assert _status(entry) is BookStatus.LIVE
    assert entry.is_valid(clock.monotonic_ns(), max_age_ms=1500)

    clock.advance_ms(1500)
    assert entry.is_valid(clock.monotonic_ns(), max_age_ms=1500)  # boundary: age == max is ok
    clock.advance_ms(1)
    assert not entry.is_valid(clock.monotonic_ns(), max_age_ms=1500)  # stale

    store.invalidate("binance", "BTC/USDT", InvalidationReason.SEQUENCE_GAP)
    assert _status(entry) is BookStatus.SYNCING
    assert entry.invalid_reason is InvalidationReason.SEQUENCE_GAP
    assert entry.book is not None  # last book kept for diagnostics
    assert not entry.is_valid(entry.book.received_mono_ns, max_age_ms=1500)

    store.apply(make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns()))
    assert entry.is_valid(clock.monotonic_ns(), max_age_ms=1500)
    assert entry.invalid_reason is None


def test_crossed_book_in_store_is_never_valid() -> None:
    clock = ManualClock()
    store = BookStore(clock)
    entry = store.apply(make_book([("101", "1")], [("100", "1")]))
    assert entry.status is BookStatus.LIVE
    assert not entry.is_valid(0, max_age_ms=1500)


def test_store_iteration_and_lookup() -> None:
    store = BookStore(ManualClock())
    store.register("binance", "BTC/USDT")
    store.register("binance", "ETH/USDT")
    store.register("binance", "BTC/USDT")
    assert len(store) == 2
    assert {e.symbol for e in store} == {"BTC/USDT", "ETH/USDT"}
    assert store.get("okx", "BTC/USDT") is None
