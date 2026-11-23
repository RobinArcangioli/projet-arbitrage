"""Opening and closing alerts of opportunities, with the anti-spam cooldown (section 6.5).

Two messages per opportunity: at opening (once ``min_persistence_ms`` is reached) and at
closing (range ``[threshold : max]`` and duration). For one key ``(asset, buy, sell)``,
no opening alert is sent during ``cooldown_s`` after a close of that key, alerted or not:
a pair that keeps flickering stays quiet until it has been calm for ``cooldown_s``
(docs/DECISIONS.md D13). An opportunity not alerted at opening is not alerted at closing
either; every opportunity is still recorded in the database (``storage``). The next alert
of the key says how many were not alerted.
"""

from __future__ import annotations

from arbitrage.alerts import messages
from arbitrage.alerts.sender import TelegramSender
from arbitrage.clock import NS_PER_S, Clock
from arbitrage.config import TelegramSection
from arbitrage.engine.types import CloseReason, OpportunityClosed, OpportunityKey, OpportunityOpened
from arbitrage.metrics import Metrics


class OpportunityAlerts:
    """``OpportunitySink`` that turns opportunity events into Telegram messages."""

    def __init__(
        self,
        sender: TelegramSender,
        settings: TelegramSection,
        clock: Clock,
        metrics: Metrics | None = None,
    ) -> None:
        self._sender = sender
        self._settings = settings
        self._clock = clock
        self._metrics = metrics
        self._cooldown_ns = settings.cooldown_s * NS_PER_S
        self._last_close_mono_ns: dict[OpportunityKey, int] = {}
        self._alerted: set[OpportunityKey] = set()  # opened with an alert, not closed yet
        self._not_alerted: dict[OpportunityKey, int] = {}  # since the last alert, per key
        self.closed_at_shutdown = 0

    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        key = event.key
        last_close = self._last_close_mono_ns.get(key)
        now = self._clock.monotonic_ns()
        if last_close is not None and now - last_close < self._cooldown_ns:
            self._not_alerted[key] = self._not_alerted.get(key, 0) + 1
            self._count("cooldown")
            return
        self._alerted.add(key)
        self._count("alerted")
        if self._settings.send_on_open:
            text = messages.opportunity_opened(
                event, not_alerted_in_cooldown=self._not_alerted.pop(key, 0)
            )
            self._sender.submit(text, "opportunity_open")

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        key = event.key
        self._last_close_mono_ns[key] = self._clock.monotonic_ns()
        if event.reason is CloseReason.SHUTDOWN:
            self.closed_at_shutdown += 1
        if key not in self._alerted:
            return
        self._alerted.discard(key)
        if self._settings.send_on_close:
            self._sender.submit(messages.opportunity_closed(event), "opportunity_close")

    def _count(self, outcome: str) -> None:
        if self._metrics is not None:
            self._metrics.opportunity_alerts.labels(outcome=outcome).inc()
