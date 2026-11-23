"""Application wiring and lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from arbitrage import __version__, revision
from arbitrage.clock import Clock, SystemClock
from arbitrage.config import AppConfig, Settings
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.factory import build_connectors
from arbitrage.dispatcher import MarketDataDispatcher
from arbitrage.engine.detector import DetectionEngine
from arbitrage.engine.sink import LoggingSink, OpportunitySink
from arbitrage.health import HealthReporter, HttpServer
from arbitrage.logs import get_logger
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.orderbook.store import BookStore, FreshnessPolicy

_log = get_logger(__name__)

ConnectorBuilder = Callable[[AppConfig, MarketDataSink, Clock], list[MarketDataConnector]]


class Application:
    def __init__(
        self,
        settings: Settings,
        *,
        clock: Clock | None = None,
        connector_builder: ConnectorBuilder = build_connectors,
        opportunity_sink: OpportunitySink | None = None,
    ) -> None:
        config = settings.config
        self.settings = settings
        self.clock = clock or SystemClock()
        self.store = BookStore(
            self.clock,
            FreshnessPolicy(
                max_age_ms=config.detection.max_book_age_ms,
                max_quiet_age_ms=config.connectors.book_silence_timeout_s * 1000,
            ),
        )
        self.metrics = Metrics()
        self.metrics.register_book_state(self.store, self.clock)
        self.markets = MarketRegistry()
        self.engine = DetectionEngine(
            store=self.store,
            markets=self.markets,
            fees=settings.fees,
            settings=config.detection,
            exchanges=[exchange.value for exchange in config.enabled_exchanges],
            symbols=config.symbols,
            clock=self.clock,
            sink=opportunity_sink or LoggingSink(),
            metrics=self.metrics,
        )
        self.dispatcher = MarketDataDispatcher(
            self.store, self.metrics, self.markets, listener=self.engine
        )
        self.connectors = connector_builder(config, self.dispatcher, self.clock)
        for connector in self.connectors:
            for symbol in connector.symbols:
                self.store.register(connector.exchange, symbol)
        self.reporter = HealthReporter(
            connectors=self.connectors,
            store=self.store,
            clock=self.clock,
            markets=self.markets,
            mode=config.app.mode.value,
        )
        self.http = HttpServer(
            host=config.http.host,
            port=config.http.port,
            reporter=self.reporter,
            metrics=self.metrics,
        )

    async def run(self, stop: asyncio.Event) -> None:
        config = self.settings.config
        _log.info(
            "service_starting",
            version=__version__,
            revision=revision(),
            mode=config.app.mode.value,
            config_path=str(self.settings.config_path),
            exchanges=[c.exchange for c in self.connectors],
            symbols=config.symbols,
        )
        unverified_fees = self.settings.fees.to_verify()
        if unverified_fees:
            _log.warning("fees_to_verify", entries=unverified_fees, file=config.fees_file)
        await self.http.start()
        ticks = asyncio.create_task(self.engine.run(), name="engine-ticks")
        try:
            for connector in self.connectors:
                await connector.start()
            _log.info("service_started")
            await stop.wait()
        finally:
            _log.info("service_stopping")
            # Close the opportunities in progress first, while the books are still valid.
            ticks.cancel()
            await asyncio.gather(ticks, return_exceptions=True)
            self.engine.shutdown()
            await asyncio.gather(*(c.stop() for c in self.connectors), return_exceptions=True)
            await self.http.stop()
            _log.info("service_stopped")
