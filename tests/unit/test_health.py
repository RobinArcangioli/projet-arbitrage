from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import CONTENT_TYPE_LATEST

from arbitrage.clock import ManualClock
from arbitrage.connectors.base import MarketDataConnector
from arbitrage.health import HealthReporter, HttpServer
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.models import (
    ConnectorHealth,
    ConnectorState,
    InvalidationReason,
    MarketSpec,
    PrecisionMode,
)
from arbitrage.orderbook.store import BookStore
from tests.helpers import TEST_FRESHNESS, make_book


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
    store = BookStore(clock, TEST_FRESHNESS)
    reporter = HealthReporter(
        connectors=[StaticConnector("binance", ["BTC/USDC", "ETH/USDC"])],
        store=store,
        clock=clock,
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

    _feed(clock, store, "BTC/USDC")
    assert reporter.report()["status"] == "starting"  # within grace, not all valid
    _feed(clock, store, "ETH/USDC")
    report = reporter.report()
    assert report["status"] == "ok"
    assert report["books_valid"] == report["books_total"] == 2

    clock.advance_ms(61_000)  # past grace; books are now stale
    assert reporter.report()["status"] == "down"
    _feed(clock, store, "BTC/USDC")
    assert reporter.report()["status"] == "degraded"


def test_outage_within_grace_is_not_masked() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "BTC/USDC")
    _feed(clock, store, "ETH/USDC")
    assert reporter.report()["status"] == "ok"
    store.invalidate("binance", "ETH/USDC", InvalidationReason.DISCONNECTED)
    assert reporter.report()["status"] == "degraded"
    store.invalidate("binance", "BTC/USDC", InvalidationReason.DISCONNECTED)
    clock.advance_ms(1_000)  # still within the startup grace period
    assert reporter.report()["status"] == "down"


def test_quiet_books_stay_valid_while_the_connection_is_alive() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "BTC/USDC")
    _feed(clock, store, "ETH/USDC")
    clock.advance_ms(5_000)  # unchanged books, older than max_book_age_ms
    _feed(clock, store, "BTC/USDC")
    store.mark_alive("binance", clock.monotonic_ns())  # but the connection is delivering
    report = reporter.report()
    books = report["exchanges"]["binance"]["books"]
    assert report["status"] == "ok"
    assert (books["BTC/USDC"]["freshness"], books["ETH/USDC"]["freshness"]) == (
        "updated",
        "quiet",
    )

    clock.advance_ms(1_501)  # silence on the connection: quiet books are dropped
    report = reporter.report()
    assert report["exchanges"]["binance"]["books"]["ETH/USDC"]["freshness"] == "stale"
    assert report["books_valid"] == 0


def test_report_details() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "BTC/USDC")
    store.invalidate("binance", "ETH/USDC", InvalidationReason.SEQUENCE_GAP)
    clock.advance_ms(12.5)
    books = reporter.report()["exchanges"]["binance"]["books"]
    assert books["BTC/USDC"] == {
        "valid": True,
        "status": "live",
        "reason": None,
        "freshness": "updated",
        "age_ms": 12.5,
        "lag_ms": None,  # no exchange timestamp
        "best_bid": "100",
        "best_ask": "101",
        "levels": [1, 1],
    }
    assert books["ETH/USDC"]["status"] == "syncing"
    assert books["ETH/USDC"]["reason"] == "sequence_gap"


def test_markets_not_listed_are_reported_apart_and_not_counted() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "BTC/USDC")
    store.invalidate("binance", "ETH/USDC", InvalidationReason.NOT_LISTED)
    report = reporter.report()
    binance = report["exchanges"]["binance"]
    assert report["status"] == "ok"
    assert report["books_valid"] == report["books_total"] == 1
    assert list(binance["books"]) == ["BTC/USDC"]
    assert binance["not_listed"] == ["ETH/USDC"]

    _feed(clock, store, "ETH/USDC")  # listed later: monitored again
    report = reporter.report()
    assert report["books_valid"] == report["books_total"] == 2
    assert report["exchanges"]["binance"]["not_listed"] == []


def test_books_of_a_late_stream_are_reported_as_lagging() -> None:
    clock, store, reporter = _setup()
    _feed(clock, store, "ETH/USDC")
    received_utc_ns = 1_700_000_000_000_000_000
    store.apply(
        make_book(
            [("100", "1")],
            [("101", "2")],
            received_mono_ns=clock.monotonic_ns(),
            received_utc_ns=received_utc_ns,
            exchange_ts_ms=received_utc_ns // 1_000_000 - 3_812,
        )
    )
    report = reporter.report()
    binance = report["exchanges"]["binance"]
    assert binance["lagging"] is True
    assert binance["books"]["BTC/USDC"]["lag_ms"] == 3812.0
    assert [book["freshness"] for book in binance["books"].values()] == ["lagging"] * 2
    assert report["books_valid"] == 0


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


def test_report_shows_market_constraints() -> None:
    clock = ManualClock(start_monotonic_ns=1)
    store = BookStore(clock, TEST_FRESHNESS)
    registry = MarketRegistry()
    registry.update(
        [
            MarketSpec(
                exchange="binance",
                symbol="BTC/USDC",
                market_id="BTCUSDC",
                precision_mode=PrecisionMode.TICK_SIZE,
                price_precision=Decimal("0.01"),
                amount_precision=Decimal("0.00001"),
                min_amount=Decimal("0.00001"),
                min_cost_usdc=Decimal(5),
            )
        ]
    )
    reporter = HealthReporter(
        connectors=[StaticConnector("binance", ["BTC/USDC"])],
        store=store,
        clock=clock,
        markets=registry,
    )
    _feed(clock, store, "BTC/USDC")
    market = reporter.report()["exchanges"]["binance"]["books"]["BTC/USDC"]["market"]
    assert market == {
        "id": "BTCUSDC",
        "precision_mode": "tick_size",
        "amount_precision_mode": "tick_size",
        "price_precision": "0.01",
        "amount_precision": "0.00001",
        "min_amount": "0.00001",
        "min_cost_usdc": "5",
    }
