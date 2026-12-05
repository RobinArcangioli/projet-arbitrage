"""Embedded HTTP server: ``GET /health`` (JSON status) and ``GET /metrics`` (Prometheus).

``/health`` answers HTTP 200 while the service runs, with ``status``:

* ``starting`` — within the startup grace period, until every book has been reported
  valid once (an outage after that is reported as ``degraded`` or ``down`` at once);
* ``ok`` — every monitored book is valid;
* ``degraded`` — some books are valid, others are not;
* ``down`` — no valid book at all after the grace period (HTTP 503).

A market that an exchange does not list is not monitored there (docs/DECISIONS.md D21): it
appears in that exchange's ``not_listed`` list, not in ``books`` nor in the counts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import orjson
from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST

from arbitrage import revision
from arbitrage.clock import NS_PER_MS, NS_PER_S, Clock
from arbitrage.connectors.base import MarketDataConnector
from arbitrage.logs import get_logger
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.models import OrderBook
from arbitrage.orderbook.store import BookStore

_log = get_logger(__name__)


class HealthReporter:
    def __init__(
        self,
        *,
        connectors: Sequence[MarketDataConnector],
        store: BookStore,
        clock: Clock,
        startup_grace_s: float = 60.0,
        mode: str = "alert_only",
        markets: MarketRegistry | None = None,
        extras: Mapping[str, Callable[[], dict[str, Any]]] | None = None,
    ) -> None:
        self._connectors = connectors
        self._extras = dict(extras or {})
        self._store = store
        self._clock = clock
        self._grace_s = startup_grace_s
        self._mode = mode
        self._markets = markets if markets is not None else MarketRegistry()
        self._started_mono_ns = clock.monotonic_ns()
        self._all_valid_seen = False

    def report(self) -> dict[str, Any]:
        now = self._clock.monotonic_ns()
        uptime_s = (now - self._started_mono_ns) / NS_PER_S
        exchanges: dict[str, Any] = {}
        total = valid_count = 0
        for connector in self._connectors:
            health = connector.health()
            books: dict[str, Any] = {}
            not_listed: list[str] = []
            for symbol in health.symbols:
                entry = self._store.get(health.exchange, symbol)
                if entry is not None and entry.not_listed:
                    not_listed.append(symbol)
                    continue
                total += 1
                if entry is None:
                    books[symbol] = {"valid": False, "status": "syncing", "reason": None}
                    continue
                is_valid = self._store.is_valid(entry, now)
                valid_count += is_valid
                book = entry.book
                books[symbol] = {
                    "valid": is_valid,
                    "status": entry.status.value,
                    "reason": entry.invalid_reason.value if entry.invalid_reason else None,
                    "freshness": self._store.freshness(entry, now).value,
                    "age_ms": round(book.age_ms(now), 1) if book else None,
                    "lag_ms": _lag_ms(book),
                    "best_bid": str(book.best_bid.price) if book and book.best_bid else None,
                    "best_ask": str(book.best_ask.price) if book and book.best_ask else None,
                    "levels": [len(book.bids), len(book.asks)] if book else None,
                }
                spec = self._markets.get(health.exchange, symbol)
                if spec is not None:
                    books[symbol]["market"] = {
                        "id": spec.market_id,
                        "precision_mode": spec.precision_mode.value,
                        "amount_precision_mode": spec.amount_mode.value,
                        "price_precision": _text(spec.price_precision),
                        "amount_precision": _text(spec.amount_precision),
                        "min_amount": _text(spec.min_amount),
                        "min_cost_usdc": _text(spec.min_cost_usdc),
                    }
            last_msg = health.last_message_mono_ns
            exchanges[health.exchange] = {
                "state": health.state.value,
                "lagging": self._store.exchange_lagging(health.exchange, now),
                "reconnects": health.reconnects,
                "last_error": health.last_error,
                "last_message_age_ms": (
                    round((now - last_msg) / NS_PER_MS, 1) if last_msg is not None else None
                ),
                "books": books,
                "not_listed": not_listed,
            }
        if total and valid_count == total:
            status = "ok"
            self._all_valid_seen = True
        elif uptime_s < self._grace_s and not self._all_valid_seen:
            status = "starting"
        elif valid_count:
            status = "degraded"
        else:
            status = "down"
        return {
            "status": status,
            "mode": self._mode,
            "revision": revision(),
            "uptime_s": round(uptime_s, 1),
            "books_valid": valid_count,
            "books_total": total,
            "exchanges": exchanges,
            **{name: provide() for name, provide in self._extras.items()},
        }


class HttpServer:
    def __init__(self, *, host: str, port: int, reporter: HealthReporter, metrics: Metrics) -> None:
        self._host = host
        self._port = port
        self._reporter = reporter
        self._metrics = metrics
        self._runner: web.AppRunner | None = None

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/metrics", self._metrics_handler)
        return app

    async def start(self) -> None:
        runner = web.AppRunner(self.build_app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, self._host, self._port).start()
        self._runner = runner
        _log.info("http_server_started", host=self._host, port=self._port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _health(self, _request: web.Request) -> web.Response:
        report = self._reporter.report()
        return web.Response(
            body=orjson.dumps(report),
            status=503 if report["status"] == "down" else 200,
            content_type="application/json",
        )

    async def _metrics_handler(self, _request: web.Request) -> web.Response:
        return web.Response(
            body=self._metrics.render(), headers={"Content-Type": CONTENT_TYPE_LATEST}
        )


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _lag_ms(book: OrderBook | None) -> float | None:
    """Exchange timestamp to local receive time of the last update, if measurable."""
    latency_ms = book.exchange_latency_ms if book is not None else None
    return None if latency_ms is None else round(latency_ms, 1)
