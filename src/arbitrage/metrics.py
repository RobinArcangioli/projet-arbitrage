"""Prometheus metrics (exposed on /metrics).

All metrics live in a dedicated registry (not the process-global one) so that tests can
create independent instances.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from decimal import Decimal

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from arbitrage import __version__, revision
from arbitrage.clock import NS_PER_MS, NS_PER_S, Clock
from arbitrage.engine.types import (
    OpportunityClosed,
    OpportunityDiscarded,
    OpportunityEvent,
    OpportunityKey,
)
from arbitrage.models import InvalidationReason, OrderBook
from arbitrage.orderbook.store import BookStore

# Exchange event time -> local receive time. Includes network transit, exchange-side
# batching (e.g. 100 ms diff streams) and any clock offset between the two machines.
# Fine enough between 20 and 300 ms (typical exchange-to-VPS latencies) for percentiles.
_LATENCY_BUCKETS_S = (
    0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.1, 0.12, 0.14, 0.16, 0.18, 0.2,
    0.22, 0.24, 0.26, 0.28, 0.3, 0.35, 0.4, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0,
)  # fmt: skip
# Time between two consecutive updates of the same book: shows how often a book stays
# unchanged beyond ``detection.max_book_age_ms`` (usable only while its connection is
# alive) and how close it gets to ``connectors.book_silence_timeout_s``.
_UPDATE_INTERVAL_BUCKETS_S = (
    0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0, 30.0, 60.0, 90.0,
)  # fmt: skip

# Time the engine takes to process one book update (all pairs involving that book). The
# specification targets less than 1 ms on average (section 6.4).
_ENGINE_BUCKETS_S = (
    0.00005, 0.0001, 0.0002, 0.0003, 0.0004, 0.0005, 0.00075, 0.001, 0.0015, 0.002,
    0.003, 0.005, 0.01, 0.025,
)  # fmt: skip

# Delay of a timer wakeup of the event loop beyond its due time: how long a message that
# has arrived may wait before the engine reads it, because the process is busy. This delay
# is part of the measured exchange latency (``arb_exchange_latency_seconds``).
_LOOP_DELAY_BUCKETS_S = (
    0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0,
)  # fmt: skip
# Period of the event loop delay measurement.
LOOP_DELAY_INTERVAL_S = 0.25

# Invalidations that are not resynchronisations: shutdown, and markets the exchange does
# not offer (not listed, inactive).
_NOT_RESYNCS = frozenset(
    {InvalidationReason.STOPPED, InvalidationReason.UNAVAILABLE, InvalidationReason.NOT_LISTED}
)


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry(auto_describe=True)
        r = self.registry
        self.ws_messages = Counter(
            "arb_ws_messages", "WebSocket frames received.", ["exchange"], registry=r
        )
        self.book_updates = Counter(
            "arb_book_updates", "Order book updates applied.", ["exchange", "symbol"], registry=r
        )
        self.book_update_interval = Histogram(
            "arb_book_update_interval_seconds",
            "Local time between two consecutive updates of the same book.",
            ["exchange", "symbol"],
            buckets=_UPDATE_INTERVAL_BUCKETS_S,
            registry=r,
        )
        self.exchange_latency = Histogram(
            "arb_exchange_latency_seconds",
            "Exchange event timestamp to local receive time.",
            ["exchange"],
            buckets=_LATENCY_BUCKETS_S,
            registry=r,
        )
        self.negative_latency = Counter(
            "arb_exchange_negative_latency",
            "Updates whose exchange timestamp is ahead of the local clock (clock skew).",
            ["exchange"],
            registry=r,
        )
        self.book_resyncs = Counter(
            "arb_book_resyncs",
            "Order book invalidations followed by a resynchronisation.",
            ["exchange", "symbol", "reason"],
            registry=r,
        )
        self.connector_reconnects = Counter(
            "arb_connector_reconnects", "Exchange session restarts.", ["exchange"], registry=r
        )
        self.connector_connected = Gauge(
            "arb_connector_connected",
            "1 while the exchange session is receiving data.",
            ["exchange"],
            registry=r,
        )
        self.engine_update = Histogram(
            "arb_engine_update_seconds",
            "Detection engine time to process one book update.",
            buckets=_ENGINE_BUCKETS_S,
            registry=r,
        )
        self.event_loop_delay = Histogram(
            "arb_event_loop_delay_seconds",
            "Delay of an event loop timer beyond its due time (process too busy).",
            buckets=_LOOP_DELAY_BUCKETS_S,
            registry=r,
        )
        self.engine_errors = Counter(
            "arb_engine_errors", "Pair evaluations that failed unexpectedly.", registry=r
        )
        self.net_spread = Gauge(
            "arb_net_spread_bps",
            "Current net spread at the reference size, in bps (NaN when not evaluable).",
            ["symbol", "buy_exchange", "sell_exchange"],
            registry=r,
        )
        self.detection_threshold = Gauge(
            "arb_detection_min_net_profit_bps",
            "Net spread threshold in force (detection.min_net_profit_bps).",
            registry=r,
        )
        self.opportunities_open = Gauge(
            "arb_opportunities_open", "Opportunities currently open (persisted).", registry=r
        )
        self.opportunities = Counter(
            "arb_opportunities",
            "Finished opportunities: recorded, or too short to be recorded.",
            ["symbol", "buy_exchange", "sell_exchange", "outcome"],
            registry=r,
        )
        self.opportunity_alerts = Counter(
            "arb_opportunity_alerts",
            "Opened opportunities: alerted, or not alerted because of the cooldown.",
            ["outcome"],
            registry=r,
        )
        self.telegram_queue = Gauge(
            "arb_telegram_queue_size", "Telegram messages waiting to be sent.", registry=r
        )
        self.telegram_messages = Counter(
            "arb_telegram_messages",
            "Telegram messages by outcome: sent, rejected, expired, queue_full, shutdown.",
            ["kind", "outcome"],
            registry=r,
        )
        self.telegram_retries = Counter(
            "arb_telegram_retries",
            "Telegram send retries: rate_limited (HTTP 429) or transient (network, 5xx).",
            ["reason"],
            registry=r,
        )
        self.storage_connected = Gauge(
            "arb_storage_connected", "1 while the PostgreSQL connection is up.", registry=r
        )
        self.storage_buffered = Gauge(
            "arb_storage_buffered_rows", "Rows waiting to be written.", ["table"], registry=r
        )
        self.storage_rows_written = Counter(
            "arb_storage_rows_written", "Rows written to PostgreSQL.", ["table"], registry=r
        )
        self.storage_rows_dropped = Counter(
            "arb_storage_rows_dropped",
            "Rows lost: buffer_full (database unreachable too long) or rejected.",
            ["table", "reason"],
            registry=r,
        )
        build_info = Gauge(
            "arb_build_info", "Build information.", ["version", "revision", "mode"], registry=r
        )
        build_info.labels(version=__version__, revision=revision(), mode="alert_only").set(1)
        self._ws_children: dict[str, Counter] = {}
        self._spread_children: dict[OpportunityKey, Gauge] = {}

    def observe_engine_update(self, seconds: float) -> None:
        self.engine_update.observe(seconds)

    async def watch_event_loop(self, interval_s: float = LOOP_DELAY_INTERVAL_S) -> None:
        """Measure, until cancelled, how late the event loop wakes a timer.

        The engine reads every exchange connection on one event loop: while it is busy, a
        received frame waits. The wakeup delay of a periodic sleep measures that wait
        (``loop.time()`` is the clock of the loop's timers).
        """
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + interval_s
            await asyncio.sleep(interval_s)
            self.event_loop_delay.observe(max(0.0, loop.time() - due))

    def set_net_spread(self, key: OpportunityKey, net_bps: Decimal | None) -> None:
        child = self._spread_children.get(key)
        if child is None:
            child = self._spread_children[key] = self.net_spread.labels(
                symbol=key.symbol, buy_exchange=key.buy_exchange, sell_exchange=key.sell_exchange
            )
        child.set(float("nan") if net_bps is None else float(net_bps))  # display only

    def set_open_opportunities(self, count: int) -> None:
        self.opportunities_open.set(count)

    def observe_opportunity(self, event: OpportunityEvent) -> None:
        if isinstance(event, OpportunityClosed):
            outcome = "recorded"
        elif isinstance(event, OpportunityDiscarded):
            outcome = "too_short"
        else:
            return
        self.opportunities.labels(
            symbol=event.key.symbol,
            buy_exchange=event.key.buy_exchange,
            sell_exchange=event.key.sell_exchange,
            outcome=outcome,
        ).inc()

    def observe_raw_message(self, exchange: str) -> None:
        child = self._ws_children.get(exchange)
        if child is None:
            child = self._ws_children[exchange] = self.ws_messages.labels(exchange=exchange)
        child.inc()

    def observe_book(self, book: OrderBook, previous: OrderBook | None = None) -> None:
        self.book_updates.labels(exchange=book.exchange, symbol=book.symbol).inc()
        if previous is not None:
            interval_s = (book.received_mono_ns - previous.received_mono_ns) / NS_PER_S
            self.book_update_interval.labels(exchange=book.exchange, symbol=book.symbol).observe(
                max(interval_s, 0.0)
            )
        latency_ms = book.exchange_latency_ms
        if latency_ms is None:
            return
        if latency_ms < 0:
            self.negative_latency.labels(exchange=book.exchange).inc()
            latency_ms = 0.0
        self.exchange_latency.labels(exchange=book.exchange).observe(latency_ms / 1000)

    def observe_invalidation(self, exchange: str, symbol: str, reason: InvalidationReason) -> None:
        if reason not in _NOT_RESYNCS:
            self.book_resyncs.labels(exchange=exchange, symbol=symbol, reason=reason.value).inc()

    def register_book_state(self, store: BookStore, clock: Clock) -> None:
        self.registry.register(_BookStateCollector(store, clock))

    def render(self) -> bytes:
        return generate_latest(self.registry)


class _BookStateCollector(Collector):
    """Book age and validity, computed at scrape time (they change continuously)."""

    def __init__(self, store: BookStore, clock: Clock) -> None:
        self._store = store
        self._clock = clock

    def collect(self) -> Iterator[Metric]:
        labels = ["exchange", "symbol"]
        age = GaugeMetricFamily(
            "arb_book_age_seconds", "Time since the last book update was received.", labels=labels
        )
        valid = GaugeMetricFamily(
            "arb_book_valid",
            "1 if the book is usable for detection (live, not crossed, fresh, stream not late).",
            labels=labels,
        )
        now = self._clock.monotonic_ns()
        for entry in self._store:
            if entry.not_listed:
                continue  # not monitored on that exchange (docs/DECISIONS.md D21)
            key = [entry.exchange, entry.symbol]
            if entry.book is not None:
                age.add_metric(key, (now - entry.book.received_mono_ns) / NS_PER_MS / 1000)
            valid.add_metric(key, 1.0 if self._store.is_valid(entry, now) else 0.0)
        yield age
        yield valid
