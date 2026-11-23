"""Fan-out of connector events to the book store, metrics and logs.

From milestone 3 the detection engine is called from ``on_book_update``; from milestone 4
connector events are also queued for persistence and system alerts.
"""

from __future__ import annotations

from arbitrage.logs import get_logger
from arbitrage.metrics import Metrics
from arbitrage.models import (
    ConnectorEvent,
    ConnectorEventKind,
    InvalidationReason,
    OrderBookUpdate,
)
from arbitrage.orderbook.store import BookStore

_log = get_logger(__name__)


class MarketDataDispatcher:
    """Implements ``MarketDataSink``; every method is synchronous and non-blocking."""

    def __init__(self, store: BookStore, metrics: Metrics) -> None:
        self._store = store
        self._metrics = metrics

    def on_book_update(self, update: OrderBookUpdate) -> None:
        book = update.book
        self._store.apply(book)
        self._metrics.observe_book(book)
        if update.first_after_sync:
            _log.info(
                "book_synced",
                exchange=book.exchange,
                symbol=book.symbol,
                sequence=book.sequence,
                bid_levels=len(book.bids),
                ask_levels=len(book.asks),
            )

    def on_book_invalidated(
        self, exchange: str, symbol: str, reason: InvalidationReason, detail: str | None
    ) -> None:
        self._store.invalidate(exchange, symbol, reason)
        self._metrics.observe_invalidation(exchange, symbol, reason)

    def on_connector_event(self, event: ConnectorEvent) -> None:
        fields = {
            "exchange": event.exchange,
            "symbol": event.symbol,
            "reason": event.reason.value if event.reason else None,
            "detail": event.detail,
        }
        if event.kind is ConnectorEventKind.CONNECTED:
            self._metrics.connector_connected.labels(exchange=event.exchange).set(1)
            _log.info("connector_connected", **fields)
        elif event.kind is ConnectorEventKind.DISCONNECTED:
            self._metrics.connector_connected.labels(exchange=event.exchange).set(0)
            if event.reason is InvalidationReason.STOPPED:
                _log.info("connector_disconnected", **fields)
            else:
                self._metrics.connector_reconnects.labels(exchange=event.exchange).inc()
                _log.warning("connector_disconnected", **fields)
        elif event.kind is ConnectorEventKind.RESYNC:
            _log.warning("book_resync", **fields)
        else:
            _log.error("symbol_unavailable", **fields)

    def on_raw_message(self, exchange: str, message: object) -> None:
        self._metrics.observe_raw_message(exchange)
