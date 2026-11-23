"""Connector interface.

A connector maintains live order books for a set of symbols on one exchange and pushes
normalised events to a ``MarketDataSink``. Sink methods are called synchronously from the
event loop and must return quickly (no I/O): slow consumers (Telegram, database) sit
behind their own queues.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Protocol

from arbitrage.models import (
    ConnectorEvent,
    ConnectorHealth,
    InvalidationReason,
    MarketSpec,
    OrderBookUpdate,
)


class MarketDataSink(Protocol):
    def on_markets(self, exchange: str, specs: Sequence[MarketSpec]) -> None:
        """Markets discovered at the start of a session (only those that will be watched)."""
        ...

    def on_book_update(self, update: OrderBookUpdate) -> None:
        """A book changed; ``update.book`` is the full top-N state after the change."""
        ...

    def on_book_invalidated(
        self, exchange: str, symbol: str, reason: InvalidationReason, detail: str | None
    ) -> None:
        """A book must be excluded from calculations until its next update."""
        ...

    def on_connector_event(self, event: ConnectorEvent) -> None:
        """Connection lifecycle event (connected, disconnected, resync, ...)."""
        ...

    def on_raw_message(
        self, exchange: str, message: object, connections_alive_mono_ns: int
    ) -> None:
        """Every decoded WebSocket frame, before parsing (metrics, recording).

        ``connections_alive_mono_ns``: every connection of the current session delivered a
        frame at or after this monotonic time. It shows that the streams are alive even
        when a book does not change.
        """
        ...


class MarketDataConnector(ABC):
    """Common interface of all market-data connectors."""

    @property
    @abstractmethod
    def exchange(self) -> str: ...

    @property
    @abstractmethod
    def symbols(self) -> Sequence[str]: ...

    @abstractmethod
    async def start(self) -> None:
        """Start streaming in the background; returns immediately."""

    @abstractmethod
    async def stop(self) -> None:
        """Close connections and invalidate all books. Idempotent."""

    @abstractmethod
    def health(self) -> ConnectorHealth: ...
