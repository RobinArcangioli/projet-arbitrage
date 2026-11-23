"""Prometheus metrics (exposed on /metrics).

All metrics live in a dedicated registry (not the process-global one) so that tests can
create independent instances.
"""

from __future__ import annotations

from collections.abc import Iterator

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from arbitrage import __version__, revision
from arbitrage.clock import NS_PER_MS, Clock
from arbitrage.models import InvalidationReason, OrderBook
from arbitrage.orderbook.store import BookStore

# Exchange event time -> local receive time. Includes network transit, exchange-side
# batching (e.g. 100 ms diff streams) and any clock offset between the two machines.
_LATENCY_BUCKETS_S = (0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0)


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
        build_info = Gauge(
            "arb_build_info", "Build information.", ["version", "revision", "mode"], registry=r
        )
        build_info.labels(version=__version__, revision=revision(), mode="alert_only").set(1)
        self._ws_children: dict[str, Counter] = {}

    def observe_raw_message(self, exchange: str) -> None:
        child = self._ws_children.get(exchange)
        if child is None:
            child = self._ws_children[exchange] = self.ws_messages.labels(exchange=exchange)
        child.inc()

    def observe_book(self, book: OrderBook) -> None:
        self.book_updates.labels(exchange=book.exchange, symbol=book.symbol).inc()
        latency_ms = book.exchange_latency_ms
        if latency_ms is None:
            return
        if latency_ms < 0:
            self.negative_latency.labels(exchange=book.exchange).inc()
            latency_ms = 0.0
        self.exchange_latency.labels(exchange=book.exchange).observe(latency_ms / 1000)

    def observe_invalidation(self, exchange: str, symbol: str, reason: InvalidationReason) -> None:
        if reason not in (InvalidationReason.STOPPED, InvalidationReason.UNAVAILABLE):
            self.book_resyncs.labels(exchange=exchange, symbol=symbol, reason=reason.value).inc()

    def register_book_state(self, store: BookStore, clock: Clock, max_age_ms: float) -> None:
        self.registry.register(_BookStateCollector(store, clock, max_age_ms))

    def render(self) -> bytes:
        return generate_latest(self.registry)


class _BookStateCollector(Collector):
    """Book age and validity, computed at scrape time (they change continuously)."""

    def __init__(self, store: BookStore, clock: Clock, max_age_ms: float) -> None:
        self._store = store
        self._clock = clock
        self._max_age_ms = max_age_ms

    def collect(self) -> Iterator[Metric]:
        labels = ["exchange", "symbol"]
        age = GaugeMetricFamily(
            "arb_book_age_seconds", "Time since the last book update was received.", labels=labels
        )
        valid = GaugeMetricFamily(
            "arb_book_valid", "1 if the book is usable for detection (live, fresh).", labels=labels
        )
        now = self._clock.monotonic_ns()
        for entry in self._store:
            key = [entry.exchange, entry.symbol]
            if entry.book is not None:
                age.add_metric(key, (now - entry.book.received_mono_ns) / NS_PER_MS / 1000)
            valid.add_metric(key, 1.0 if entry.is_valid(now, self._max_age_ms) else 0.0)
        yield age
        yield valid
