from __future__ import annotations

from collections.abc import Sequence

from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import CONTENT_TYPE_LATEST

from arbitrage.clock import ManualClock
from arbitrage.connectors.base import MarketDataConnector
from arbitrage.health import HealthReporter, HttpServer
from arbitrage.metrics import Metrics
from arbitrage.models import ConnectorHealth, ConnectorState, InvalidationReason
from arbitrage.orderbook.store import BookStore
from tests.helpers import make_book


class StaticConnector(MarketDataConnector):
    def __init__(self, exchange: str, symbols: Sequence[str]) -> None:
        self._exchange = exchange
        self._symbols = tuple(symbols)

    @property
    def exchange(self) -> str:
        return self._exchange

    @property
    def symbols(self) -> Sequence[str]:
        return self._symbols

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def health(self) -> ConnectorHealth:
        return ConnectorHealth(
            exchange=self._exchange,
            state=ConnectorState.CONNECTED,
            symbols=self._symbols,
            reconnects=0,
            session_started_utc_ns=None,
            last_message_mono_ns=None,
            last_error=None,
        )


def _setup() -> tuple[ManualClock, BookStore, HealthReporter]:
    clock = ManualClock(start_monotonic_ns=1)
    store = BookStore(clock)
    reporter = HealthReporter(
        connectors=[StaticConnector("binance", ["BTC/USDT", "ETH/USDT"])],
        store=store,
        clock=clock,
        max_book_age_ms=1500,
        startup_grace_s=60,
    )
    return clock, store, reporter


def _feed(clock: ManualClock, store: BookStore, symbol: str) -> None:
    store.apply(
        make_book(
            [("100", "1")], [("101", "2")], symbol=symbol, received_mono_ns=clock.monotonic_ns()
        )
    )


def test_status_progression() -> None:
    clock, store, reporter = _setup()
    assert reporter.report()["status"] == "starting"

    _feed(clock, store, "BTC/USDT")
    assert reporter.report()["status"] == "starting"  # within grace, not all valid
    _feed(clock, store, "ETH/USDT")
    report = reporter.report()
    assert report["status"] == "ok"
    assert report["books_valid"] == report["books_total"] == 2

    clock.advance_ms(61_000)  # past grace; books are now stale
    assert reporter.report()["status"] == "down"
    _feed(clock, store, "BTC/USDT")
    assert reporter.report()["status"] == "degraded"


def test_outage_within_grace_is_not_masked() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "BTC/USDT")
    _feed(clock, store, "ETH/USDT")
    assert reporter.report()["status"] == "ok"
    store.invalidate("binance", "ETH/USDT", InvalidationReason.DISCONNECTED)
    assert reporter.report()["status"] == "degraded"
    store.invalidate("binance", "BTC/USDT", InvalidationReason.DISCONNECTED)
    clock.advance_ms(1_000)  # still within the startup grace period
    assert reporter.report()["status"] == "down"


def test_report_details() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "BTC/USDT")
    store.invalidate("binance", "ETH/USDT", InvalidationReason.SEQUENCE_GAP)
    clock.advance_ms(12.5)
    books = reporter.report()["exchanges"]["binance"]["books"]
    assert books["BTC/USDT"] == {
        "valid": True,
        "status": "live",
        "reason": None,
        "age_ms": 12.5,
        "best_bid": "100",
        "best_ask": "101",
        "levels": [1, 1],
    }
    assert books["ETH/USDT"]["status"] == "syncing"
    assert books["ETH/USDT"]["reason"] == "sequence_gap"


async def test_http_endpoints() -> None:
    clock, _store, reporter = _setup()
    server = HttpServer(host="127.0.0.1", port=1, reporter=reporter, metrics=Metrics())
    async with TestClient(TestServer(server.build_app())) as client:
        response = await client.get("/health")
        assert response.status == 200
        assert (await response.json())["status"] == "starting"

        clock.advance_ms(61_000)
        response = await client.get("/health")
        assert response.status == 503
        assert (await response.json())["status"] == "down"

        response = await client.get("/metrics")
        assert response.status == 200
        assert response.headers["Content-Type"] == CONTENT_TYPE_LATEST
        assert "arb_build_info" in await response.text()
