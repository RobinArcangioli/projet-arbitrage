from __future__ import annotations

from decimal import Decimal

from arbitrage.clock import ManualClock
from arbitrage.dispatcher import MarketDataDispatcher
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.models import (
    ConnectorEvent,
    ConnectorEventKind,
    InvalidationReason,
    MarketSpec,
    OrderBookUpdate,
    PrecisionMode,
)
from arbitrage.orderbook.store import BookStatus, BookStore
from tests.helpers import TEST_FRESHNESS, make_book

MS = 1_000_000


def _setup() -> tuple[ManualClock, BookStore, Metrics, MarketDataDispatcher]:
    clock = ManualClock(start_monotonic_ns=1_000 * MS, start_time_ns=1_700_000_000_000 * MS)
    store = BookStore(clock, TEST_FRESHNESS)
    metrics = Metrics()
    metrics.register_book_state(store, clock)
    return clock, store, metrics, MarketDataDispatcher(store, metrics)


def _value(metrics: Metrics, name: str, **labels: str) -> float | None:
    return metrics.registry.get_sample_value(name, labels)


def test_update_feeds_store_and_metrics() -> None:
    clock, store, metrics, dispatcher = _setup()
    book = make_book(
        [("100", "1")],
        [("101", "1")],
        received_mono_ns=clock.monotonic_ns(),
        received_utc_ns=clock.time_ns(),
        exchange_ts_ms=1_700_000_000_000 - 120,  # 120 ms before local receipt
    )
    dispatcher.on_book_update(OrderBookUpdate(book=book, first_after_sync=True))

    entry = store.get("binance", "BTC/USDT")
    assert entry is not None
    assert entry.status is BookStatus.LIVE
    lbl = {"exchange": "binance", "symbol": "BTC/USDT"}
    assert _value(metrics, "arb_book_updates_total", **lbl) == 1
    assert _value(metrics, "arb_exchange_latency_seconds_sum", exchange="binance") == 0.12
    assert _value(metrics, "arb_book_valid", **lbl) == 1

    clock.advance_ms(2000)
    assert _value(metrics, "arb_book_valid", **lbl) == 0  # stale at scrape time
    assert _value(metrics, "arb_book_age_seconds", **lbl) == 2.0


def test_negative_latency_is_counted_not_observed() -> None:
    clock, _, metrics, dispatcher = _setup()
    book = make_book(
        [("100", "1")],
        [("101", "1")],
        received_utc_ns=clock.time_ns(),
        exchange_ts_ms=1_700_000_000_000 + 50,  # exchange clock ahead of ours
    )
    dispatcher.on_book_update(OrderBookUpdate(book=book, first_after_sync=False))
    assert _value(metrics, "arb_exchange_negative_latency_total", exchange="binance") == 1
    assert _value(metrics, "arb_exchange_latency_seconds_sum", exchange="binance") == 0


def test_invalidation_counts_resyncs_except_stop() -> None:
    _, store, metrics, dispatcher = _setup()
    dispatcher.on_book_invalidated("binance", "BTC/USDT", InvalidationReason.SEQUENCE_GAP, "gap")
    dispatcher.on_book_invalidated("binance", "BTC/USDT", InvalidationReason.STOPPED, None)
    entry = store.get("binance", "BTC/USDT")
    assert entry is not None
    assert entry.status is BookStatus.SYNCING
    gap = {"exchange": "binance", "symbol": "BTC/USDT", "reason": "sequence_gap"}
    stopped = {**gap, "reason": "stopped"}
    assert _value(metrics, "arb_book_resyncs_total", **gap) == 1
    assert _value(metrics, "arb_book_resyncs_total", **stopped) is None


def test_market_not_listed_is_neither_a_resync_nor_an_invalid_book() -> None:
    _, _, metrics, dispatcher = _setup()
    dispatcher.on_book_invalidated("bybit", "TAO/USDT", InvalidationReason.NOT_LISTED, "no")
    dispatcher.on_book_invalidated("bybit", "BTC/USDT", InvalidationReason.UNAVAILABLE, "no")
    for symbol, reason in (("TAO/USDT", "not_listed"), ("BTC/USDT", "unavailable")):
        labels = {"exchange": "bybit", "symbol": symbol, "reason": reason}
        assert _value(metrics, "arb_book_resyncs_total", **labels) is None
    # Not monitored there: no validity series at all (an unusable market reports 0).
    assert _value(metrics, "arb_book_valid", exchange="bybit", symbol="TAO/USDT") is None
    assert _value(metrics, "arb_book_valid", exchange="bybit", symbol="BTC/USDT") == 0


def test_connector_events_drive_connected_gauge_and_reconnects() -> None:
    _, _, metrics, dispatcher = _setup()

    def event(kind: ConnectorEventKind, reason: InvalidationReason | None = None) -> None:
        dispatcher.on_connector_event(
            ConnectorEvent(kind=kind, exchange="binance", at_utc_ns=0, reason=reason)
        )

    event(ConnectorEventKind.CONNECTED)
    assert _value(metrics, "arb_connector_connected", exchange="binance") == 1
    event(ConnectorEventKind.DISCONNECTED, InvalidationReason.DISCONNECTED)
    assert _value(metrics, "arb_connector_connected", exchange="binance") == 0
    assert _value(metrics, "arb_connector_reconnects_total", exchange="binance") == 1
    event(ConnectorEventKind.DISCONNECTED, InvalidationReason.STOPPED)
    assert _value(metrics, "arb_connector_reconnects_total", exchange="binance") == 1
    event(ConnectorEventKind.RESYNC, InvalidationReason.SEQUENCE_GAP)
    event(ConnectorEventKind.SYMBOL_UNAVAILABLE, InvalidationReason.UNAVAILABLE)
    event(ConnectorEventKind.SYMBOL_UNAVAILABLE, InvalidationReason.NOT_LISTED)


def test_raw_messages_are_counted_and_mark_the_exchange_alive() -> None:
    clock, store, metrics, dispatcher = _setup()
    for _ in range(3):
        dispatcher.on_raw_message("binance", {}, clock.monotonic_ns() - 5 * MS)
    assert _value(metrics, "arb_ws_messages_total", exchange="binance") == 3
    assert store.connections_alive_mono_ns("binance") == clock.monotonic_ns() - 5 * MS
    assert store.connections_alive_mono_ns("okx") is None


def test_render_exposes_prometheus_text() -> None:
    _, _, metrics, _ = _setup()
    text = metrics.render().decode()
    assert 'arb_build_info{mode="alert_only",revision="unknown",version="0.1.0"} 1.0' in text
    assert "# TYPE arb_exchange_latency_seconds histogram" in text


def test_update_interval_is_observed_within_one_sync_only() -> None:
    clock, _, metrics, dispatcher = _setup()

    def update(first: bool) -> None:
        book = make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns())
        dispatcher.on_book_update(OrderBookUpdate(book=book, first_after_sync=first))

    lbl = {"exchange": "binance", "symbol": "BTC/USDT"}
    update(first=True)
    clock.advance_ms(250)
    update(first=False)
    clock.advance_ms(4000)
    update(first=True)  # a resynchronisation: not an interval of the same book
    assert _value(metrics, "arb_book_update_interval_seconds_count", **lbl) == 1
    assert _value(metrics, "arb_book_update_interval_seconds_sum", **lbl) == 0.25


def test_markets_are_registered() -> None:
    clock = ManualClock()
    store = BookStore(clock, TEST_FRESHNESS)
    registry = MarketRegistry()
    dispatcher = MarketDataDispatcher(store, Metrics(), registry)
    spec = MarketSpec(
        exchange="bitfinex",
        symbol="BTC/USDT",
        market_id="tBTCUST",
        precision_mode=PrecisionMode.SIGNIFICANT_DIGITS,
        price_precision=Decimal(5),
        amount_precision=Decimal(8),
        min_amount=Decimal("0.00004"),
        min_cost_usdt=None,
    )
    dispatcher.on_markets("bitfinex", [spec])
    dispatcher.on_markets("bitfinex", [spec])  # unchanged at the next session: kept as is
    assert registry.get("bitfinex", "BTC/USDT") == spec
    assert len(registry) == 1


def test_listener_sees_the_store_already_updated() -> None:
    clock, store, metrics, _ = _setup()
    seen: list[tuple[str, str, BookStatus | None]] = []

    class Listener:
        def on_book_changed(self, exchange: str, symbol: str) -> None:
            entry = store.get(exchange, symbol)
            seen.append((exchange, symbol, None if entry is None else entry.status))

    dispatcher = MarketDataDispatcher(store, metrics, listener=Listener())
    book = make_book([("100", "1")], [("101", "1")], received_mono_ns=clock.monotonic_ns())
    dispatcher.on_book_update(OrderBookUpdate(book=book, first_after_sync=True))
    dispatcher.on_book_invalidated("binance", "BTC/USDT", InvalidationReason.SEQUENCE_GAP, None)
    assert seen == [
        ("binance", "BTC/USDT", BookStatus.LIVE),
        ("binance", "BTC/USDT", BookStatus.SYNCING),
    ]
