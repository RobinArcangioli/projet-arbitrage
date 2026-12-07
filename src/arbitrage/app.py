"""Application wiring and lifecycle.

Data flow (specification section 5.3): connectors -> dispatcher -> book store -> detection
engine -> sinks (logs, Telegram alerts, PostgreSQL). Telegram and PostgreSQL sit behind
their own queues: neither can slow down the reception of market data.

In ``live`` mode (phase 2, D39) the execution engine also follows the book changes of its
link and sends real orders; the owner's Telegram commands are read. In ``alert_only``
mode no exchange key is read and no execution object exists.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from arbitrage import __version__, revision
from arbitrage.alerts import messages
from arbitrage.alerts.opportunities import OpportunityAlerts
from arbitrage.alerts.sender import TelegramSender
from arbitrage.alerts.system import SystemAlerts
from arbitrage.alerts.telegram import (
    PrefixedTelegram,
    TelegramApi,
    TelegramClient,
    server_prefix,
)
from arbitrage.clock import NS_PER_S, Clock, SystemClock
from arbitrage.config import AppConfig, Settings
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.factory import build_connectors
from arbitrage.dispatcher import BookListener, MarketDataDispatcher
from arbitrage.engine.detector import DetectionEngine
from arbitrage.engine.sink import FanOutSink, LoggingSink, OpportunitySink
from arbitrage.execution.commands import TelegramCommands, UpdatesApi
from arbitrage.execution.engine import ExecutionEngine
from arbitrage.execution.factory import build_execution
from arbitrage.health import HealthReporter, HttpServer
from arbitrage.logs import get_logger
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.orderbook.store import BookStore, FreshnessPolicy
from arbitrage.storage.sampler import SpreadSampler
from arbitrage.storage.writer import ConnectFn, StorageWriter, postgres_connector

_log = get_logger(__name__)

ConnectorBuilder = Callable[[AppConfig, MarketDataSink, Clock], list[MarketDataConnector]]

# Time allowed at shutdown to send the queued alerts and write the buffered rows (the
# container's stop grace period is 30 s, see docker-compose.yml).
FLUSH_TIMEOUT_S = 10.0


class BookListeners:
    """Forwards every book change to several listeners; one failing does not stop the
    others."""

    def __init__(self, listeners: list[BookListener]) -> None:
        self._listeners = listeners

    def on_book_changed(self, exchange: str, symbol: str) -> None:
        for listener in self._listeners:
            try:
                listener.on_book_changed(exchange, symbol)
            except Exception:
                _log.exception("book_listener_failed", listener=type(listener).__name__)


class Application:
    def __init__(
        self,
        settings: Settings,
        *,
        clock: Clock | None = None,
        connector_builder: ConnectorBuilder = build_connectors,
        opportunity_sink: OpportunitySink | None = None,
        telegram_api: TelegramApi | None = None,
        database: ConnectFn | None = None,
    ) -> None:
        config, secrets = settings.config, settings.secrets
        self.settings = settings
        self.clock = clock or SystemClock()
        self.store = BookStore(
            self.clock,
            FreshnessPolicy(
                max_age_ms=config.detection.max_book_age_ms,
                max_quiet_age_ms=config.connectors.book_silence_timeout_s * 1000,
                max_lag_ms=config.detection.max_exchange_lag_ms,
            ),
        )
        self.metrics = Metrics()
        self.metrics.register_book_state(self.store, self.clock)
        self.metrics.detection_threshold.set(float(config.detection.min_net_profit_bps))
        self.markets = MarketRegistry()

        telegram = config.alerts.telegram
        api = telegram_api or TelegramClient(
            secrets.telegram_bot_token.get_secret_value(),
            secrets.telegram_chat_id.get_secret_value(),
        )
        # Every message names the server it comes from (D29): each server alerts on its
        # own exchanges, with the same bot and chat.
        prefix = server_prefix(config.server_label)
        self.telegram_api = PrefixedTelegram(api, prefix) if prefix else api
        self.sender = TelegramSender(
            self.telegram_api,
            clock=self.clock,
            max_per_minute=telegram.max_messages_per_minute,
            queue_max_size=telegram.queue_max_size,
            max_message_age_s=telegram.max_message_age_s,
            metrics=self.metrics,
        )
        self.alerts = OpportunityAlerts(self.sender, telegram, self.clock, self.metrics)

        storage = config.storage
        self.storage = StorageWriter(
            database
            or postgres_connector(storage.postgres, secrets.postgres_password.get_secret_value()),
            clock=self.clock,
            retention_days=storage.spread_samples_retention_days,
            max_buffered_samples=storage.max_buffered_spread_samples,
            max_buffered_records=storage.max_buffered_records,
            metrics=self.metrics,
        )

        sinks: list[OpportunitySink] = [LoggingSink(), self.alerts, self.storage]
        if opportunity_sink is not None:
            sinks.append(opportunity_sink)
        self.engine = DetectionEngine(
            store=self.store,
            markets=self.markets,
            fees=settings.fees,
            settings=config.detection,
            exchanges=[exchange.value for exchange in config.enabled_exchanges],
            symbols=config.symbols,
            clock=self.clock,
            sink=FanOutSink(sinks),
            metrics=self.metrics,
        )
        self.execution: ExecutionEngine | None = None
        self.commands: TelegramCommands | None = None
        listeners: list[BookListener] = [self.engine]
        if config.executes:
            self.execution = build_execution(
                settings,
                store=self.store,
                markets=self.markets,
                clock=self.clock,
                alerts=self.sender,
                connect=database
                or postgres_connector(
                    config.storage.postgres, secrets.postgres_password.get_secret_value()
                ),
            )
            listeners.append(self.execution)
            if isinstance(api, UpdatesApi):
                self.commands = TelegramCommands(
                    api,  # unprefixed: reads updates only
                    secrets.telegram_chat_id.get_secret_value(),
                    self.execution.command,
                    self.sender,
                )
        self.dispatcher = MarketDataDispatcher(
            self.store,
            self.metrics,
            self.markets,
            listener=BookListeners(listeners),
            events=self.storage,
        )
        self.connectors = connector_builder(config, self.dispatcher, self.clock)
        for connector in self.connectors:
            for symbol in connector.symbols:
                self.store.register(connector.exchange, symbol)
        self.system_alerts = SystemAlerts(
            self.sender,
            connectors=self.connectors,
            store=self.store,
            clock=self.clock,
            disconnect_after_s=telegram.disconnect_alert_after_s,
            book_invalid_after_s=telegram.book_invalid_alert_after_s,
            group_s=telegram.system_alert_group_s,
        )
        self.sampler = SpreadSampler(
            self.engine, self.storage, self.clock, storage.spread_sample_hz
        )
        self.reporter = HealthReporter(
            connectors=self.connectors,
            store=self.store,
            clock=self.clock,
            markets=self.markets,
            mode=config.app.mode.value,
            extras={
                "telegram": self.sender.state,
                "storage": self.storage.state,
                **({"execution": self.execution.health} if self.execution else {}),
            },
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
        started_mono_ns = self.clock.monotonic_ns()
        await self.http.start()
        queues = [
            asyncio.create_task(self.sender.run(), name="telegram-sender"),
            asyncio.create_task(self.storage.run(), name="storage-writer"),
        ]
        timers = [
            *self._execution_tasks(),
            asyncio.create_task(self.engine.run(), name="engine-ticks"),
            asyncio.create_task(self.sampler.run(), name="spread-sampler"),
            asyncio.create_task(self.system_alerts.run(), name="system-alerts"),
            asyncio.create_task(self.metrics.watch_event_loop(), name="event-loop-delay"),
        ]
        try:
            # Queued first, so that it precedes any opportunity alert.
            self.sender.submit(self._started_message(unverified_fees), "system")
            for connector in self.connectors:
                await connector.start()
            _log.info("service_started")
            await stop.wait()
        finally:
            _log.info("service_stopping")
            # 1. Close the opportunities in progress first, while the books are still
            #    valid: their closing alerts and rows are queued. A position in progress
            #    is finished first (no new one is started).
            if self.execution is not None:
                await self.execution.close()
            for task in timers:
                task.cancel()
            await asyncio.gather(*timers, return_exceptions=True)
            self.engine.shutdown()
            self.system_alerts.flush()
            self.sender.submit(
                messages.service_stopping(
                    uptime_s=(self.clock.monotonic_ns() - started_mono_ns) / NS_PER_S,
                    closed_at_shutdown=self.alerts.closed_at_shutdown,
                ),
                "system",
            )
            # 2. Close the exchange connections.
            await asyncio.gather(*(c.stop() for c in self.connectors), return_exceptions=True)
            # 3. Send the queued alerts and write the buffered rows, within a bounded time.
            await asyncio.gather(
                self.sender.flush(FLUSH_TIMEOUT_S), self.storage.flush(FLUSH_TIMEOUT_S)
            )
            self.sender.abandon()
            for task in queues:
                task.cancel()
            await asyncio.gather(*queues, return_exceptions=True)
            await self.storage.close()
            await self.telegram_api.aclose()
            await self.http.stop()
            _log.info("service_stopped")

    def _execution_tasks(self) -> list[asyncio.Task[None]]:
        tasks = []
        if self.execution is not None:
            tasks.append(asyncio.create_task(self.execution.run(), name="execution"))
        if self.commands is not None:
            tasks.append(asyncio.create_task(self.commands.run(), name="telegram-commands"))
        return tasks

    def _started_message(self, fees_to_verify: list[str]) -> str:
        config = self.settings.config
        detection = config.detection
        return messages.service_started(
            revision=revision(),
            exchanges=[c.exchange for c in self.connectors],
            assets=config.assets,
            threshold_bps=detection.min_net_profit_bps,
            min_net_profit_usdc=detection.min_net_profit_usdc,
            reference_size_usdc=detection.reference_trade_size_usdc,
            min_persistence_ms=detection.min_persistence_ms,
            cooldown_s=config.alerts.telegram.cooldown_s,
            fees_to_verify=fees_to_verify,
        )
