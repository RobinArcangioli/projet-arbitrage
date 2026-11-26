"""System alerts on Telegram (specification section 6.5): an exchange disconnected for
more than ``disconnect_alert_after_s``, a book unusable for more than
``book_invalid_alert_after_s`` while its exchange is connected, and the recoveries.

``check`` runs every second. Changes are grouped: the first one opens a window of
``group_s`` seconds, and every change found until it closes goes into the same message. A
network outage, which the six exchanges notice a few seconds apart, then sends one message
for the disconnections and one for the reconnections instead of twelve. ``flush`` sends a
pending group at once (at shutdown). A book is not reported while its exchange is
disconnected: the exchange alert covers it. A market that the exchange does not list is not
monitored there and never reported (docs/DECISIONS.md D21).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from arbitrage.alerts import messages
from arbitrage.alerts.sender import TelegramSender
from arbitrage.clock import NS_PER_S, Clock
from arbitrage.connectors.base import MarketDataConnector
from arbitrage.logs import get_logger
from arbitrage.models import ConnectorState
from arbitrage.orderbook.store import BookStore, Freshness

_log = get_logger(__name__)

CHECK_INTERVAL_S = 1.0


@dataclass(slots=True)
class _Outage:
    since_mono_ns: int
    alerted: bool = False


class SystemAlerts:
    def __init__(
        self,
        sender: TelegramSender,
        *,
        connectors: Sequence[MarketDataConnector],
        store: BookStore,
        clock: Clock,
        disconnect_after_s: float,
        book_invalid_after_s: float,
        group_s: float = 0.0,
    ) -> None:
        self._sender = sender
        self._connectors = connectors
        self._store = store
        self._clock = clock
        self._disconnect_ns = int(disconnect_after_s * NS_PER_S)
        self._book_ns = int(book_invalid_after_s * NS_PER_S)
        self._exchanges: dict[str, _Outage] = {}
        self._books: dict[tuple[str, str], _Outage] = {}
        self._group_ns = int(group_s * NS_PER_S)
        self._pending: list[messages.SystemChange] = []
        self._pending_since_ns = 0

    def check(self) -> list[messages.SystemChange]:
        """Detect changes, queue them in the current group, and return them. The group is
        sent once ``group_s`` has passed since its first change."""
        now = self._clock.monotonic_ns()
        changes: list[messages.SystemChange] = []
        connected: set[str] = set()
        for connector in self._connectors:
            health = connector.health()
            exchange = health.exchange
            outage = self._exchanges.get(exchange)
            if health.state is ConnectorState.CONNECTED:
                connected.add(exchange)
                if outage is not None:
                    del self._exchanges[exchange]
                    if outage.alerted:
                        changes.append(
                            messages.ExchangeUp(exchange, (now - outage.since_mono_ns) / NS_PER_S)
                        )
                continue
            if outage is None:
                outage = self._exchanges[exchange] = _Outage(now)
            if not outage.alerted and now - outage.since_mono_ns >= self._disconnect_ns:
                outage.alerted = True
                changes.append(
                    messages.ExchangeDown(
                        exchange, (now - outage.since_mono_ns) / NS_PER_S, health.last_error
                    )
                )
        for entry in self._store:
            key = (entry.exchange, entry.symbol)
            outage = self._books.get(key)
            if self._store.is_valid(entry, now):
                if outage is not None:
                    del self._books[key]
                    if outage.alerted:
                        changes.append(
                            messages.BookUsable(
                                entry.exchange,
                                entry.symbol,
                                (now - outage.since_mono_ns) / NS_PER_S,
                            )
                        )
                continue
            if entry.exchange not in connected or entry.not_listed:
                if outage is not None and not outage.alerted:
                    del self._books[key]  # covered by the exchange alert, or not monitored
                continue
            if outage is None:
                outage = self._books[key] = _Outage(now)
            if not outage.alerted and now - outage.since_mono_ns >= self._book_ns:
                outage.alerted = True
                freshness = self._store.freshness(entry, now)
                if entry.invalid_reason is not None:
                    reason = entry.invalid_reason.value
                elif freshness is Freshness.STALE:
                    reason = "stale"
                elif freshness is Freshness.LAGGING:
                    reason = "stream late"
                else:
                    reason = "crossed or empty"
                changes.append(
                    messages.BookUnusable(
                        entry.exchange,
                        entry.symbol,
                        (now - outage.since_mono_ns) / NS_PER_S,
                        reason,
                    )
                )
        if changes:
            _log.warning("system_alert", changes=[type(c).__name__ for c in changes])
            if not self._pending:
                self._pending_since_ns = now
            self._pending.extend(changes)
        if self._pending and now - self._pending_since_ns >= self._group_ns:
            self.flush()
        return changes

    def flush(self) -> None:
        """Send the pending group now."""
        if self._pending:
            self._sender.submit(messages.system_changes(self._pending), "system")
            self._pending = []

    async def run(self, interval_s: float = CHECK_INTERVAL_S) -> None:
        while True:
            await asyncio.sleep(interval_s)
            try:
                self.check()
            except Exception:
                _log.exception("system_alert_check_failed")
