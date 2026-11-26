"""Fan-out of connector events to the book store, the detection engine, metrics and logs.

The detection engine is told about every book change after the store is updated; from
milestone 4 connector events are also queued for persistence and system alerts.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from arbitrage.logs import get_logger
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.models import (
    ConnectorEvent,
    ConnectorEventKind,
    InvalidationReason,
    MarketSpec,
    OrderBookUpdate,
)
from arbitrage.orderbook.store import BookStore

_log = get_logger(__name__)


class BookListener(Protocol):
    def on_book_changed(self, exchange: str, symbol: str) -> None:
        """A book was updated or invalidated in the store (the detection engine)."""
        ...


class ConnectorEventListener(Protocol):
    def on_connector_event(self, event: ConnectorEvent) -> None:
        """A connection lifecycle event (recorded in ``connector_events``)."""
        ...


class MarketDataDispatcher:
    """Implements ``MarketDataSink``; every method is synchronous and non-blocking."""

    def __init__(
        self,
        store: BookStore,
        metrics: Metrics,
        markets: MarketRegistry | None = None,
        listener: BookListener | None = None,
        events: ConnectorEventListener | None = None,
    ) -> None:
        self._store = store
        self._metrics = metrics
        self._markets = markets if markets is not None else MarketRegistry()
        self._listener = listener
        self._events = events

    def on_markets(self, exchange: str, specs: Sequence[MarketSpec]) -> None:
        for spec in self._markets.update(specs):  # logged when new or changed only
            _log.info(
                "market_discovered",
                exchange=exchange,
                symbol=spec.symbol,
                market_id=spec.market_id,
                precision_mode=spec.precision_mode.value,
                amount_precision_mode=spec.amount_mode.value,
                price_precision=_text(spec.price_precision),
                amount_precision=_text(spec.amount_precision),
                min_amount=_text(spec.min_amount),
                min_cost_usdt=_text(spec.min_cost_usdt),
            )

    def on_book_update(self, update: OrderBookUpdate) -> None:
        book = update.book
        entry = self._store.get(book.exchange, book.symbol)
        # The interval is only meaningful within one synchronisation of the book.
        previous = entry.book if entry is not None and not update.first_after_sync else None
        self._store.apply(book, first_after_sync=update.first_after_sync)
        self._metrics.observe_book(book, previous)
        if self._listener is not None:
            self._listener.on_book_changed(book.exchange, book.symbol)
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
        if self._listener is not None:
            self._listener.on_book_changed(exchange, symbol)

    def on_connector_event(self, event: ConnectorEvent) -> None:
        if self._events is not None:
            self._events.on_connector_event(event)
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
        elif event.reason is InvalidationReason.NOT_LISTED:
            _log.warning("symbol_not_listed", **fields)  # expected: not monitored there
        else:
            _log.error("symbol_unavailable", **fields)

    def on_raw_message(
        self, exchange: str, message: object, connections_alive_mono_ns: int
    ) -> None:
        self._store.mark_alive(exchange, connections_alive_mono_ns)
        self._metrics.observe_raw_message(exchange)


def _text(value: object) -> str | None:
    return None if value is None else str(value)
