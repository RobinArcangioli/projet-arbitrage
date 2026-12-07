from __future__ import annotations

import asyncio
import socket
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

import aiohttp
import pytest

from arbitrage import __main__ as entrypoint
from arbitrage.app import Application
from arbitrage.clock import Clock, SystemClock
from arbitrage.config import EXCLUDED_EXCHANGES, AppConfig, ConfigError, ExchangeId, Settings
from arbitrage.connectors import factory as factory_module
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.factory import build_connectors
from arbitrage.engine.types import CloseReason, OpportunityKey
from arbitrage.execution.credentials import CredentialsError
from arbitrage.models import OrderBookUpdate
from tests.helpers import (
    SHIPPED_FEES,
    TEST_FEES,
    TEST_SECRETS,
    FakeTelegram,
    OpportunityRecorder,
    RecordingSink,
    config_dict,
    make_book,
    make_config,
    market_spec,
    unreachable_database,
    wait_until,
    write_yaml,
)
from tests.unit.test_health import StaticConnector


class TrackingConnector(StaticConnector):
    def __init__(self, exchange: str, symbols: Sequence[str]) -> None:
        super().__init__(exchange, symbols)
        self.started = self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _settings(config: AppConfig) -> Settings:
    return Settings(
        config=config, secrets=TEST_SECRETS, config_path=Path("test.yaml"), fees=TEST_FEES
    )


async def test_server_label_heads_every_telegram_message() -> None:
    # Each server alerts on its own exchanges, its name first (docs/DECISIONS.md D29).
    config = make_config(
        servers={"ovh": "Strasbourg"},
        exchanges={"binance": {"enabled": True, "server": "ovh"}},
        server="ovh",
    )
    telegram = FakeTelegram()
    app = Application(_settings(config), telegram_api=telegram, database=unreachable_database)
    await app.telegram_api.send_message("▶️ SYSTEM | started")
    assert telegram.sent == ["[Strasbourg] ▶️ SYSTEM | started"]


async def test_no_label_without_a_server() -> None:
    telegram = FakeTelegram()
    app = Application(
        _settings(make_config()), telegram_api=telegram, database=unreachable_database
    )
    assert app.telegram_api is telegram


async def test_application_lifecycle() -> None:
    port = _free_port()
    config = make_config(http={"host": "127.0.0.1", "port": port})
    created: list[TrackingConnector] = []

    def builder(cfg: AppConfig, sink: MarketDataSink, clock: Clock) -> list[MarketDataConnector]:
        connector = TrackingConnector("binance", cfg.symbols)
        created.append(connector)
        return [connector]

    telegram = FakeTelegram()
    app = Application(
        _settings(config),
        connector_builder=builder,
        telegram_api=telegram,
        database=unreachable_database,
    )
    stop = asyncio.Event()
    run = asyncio.create_task(app.run(stop))
    async with aiohttp.ClientSession() as session:
        for _ in range(200):
            try:
                async with session.get(f"http://127.0.0.1:{port}/health") as response:
                    body = await response.json()
                    break
            except aiohttp.ClientConnectionError:
                await asyncio.sleep(0.01)
    assert body["exchanges"]["binance"]["books"].keys() == {"BTC/USDC", "ETH/USDC", "SOL/USDC"}
    assert body["telegram"]["queued"] <= 1
    assert body["storage"]["connected"] is False
    assert created[0].started

    stop.set()
    await asyncio.wait_for(run, 10)
    assert created[0].stopped
    # The queued messages are sent before the process exits (at most 1 per second).
    assert [text.split(" | ")[0] for text in telegram.sent] == ["▶️ SYSTEM", "⏹ SYSTEM"]
    assert telegram.closed


class QuotingConnector(TrackingConnector):
    """Publishes its markets and one book per symbol when started."""

    def __init__(
        self, exchange: str, symbols: Sequence[str], sink: MarketDataSink, clock: Clock, ask: str
    ) -> None:
        super().__init__(exchange, symbols)
        self.sink, self.clock, self.ask = sink, clock, ask

    async def start(self) -> None:
        await super().start()
        self.sink.on_markets(self.exchange, [market_spec(self.exchange, s) for s in self.symbols])
        bid = str(Decimal(self.ask) - Decimal("0.1"))
        for symbol in self.symbols:
            book = make_book(
                [(bid, "1000")],
                [(self.ask, "1000")],
                exchange=self.exchange,
                symbol=symbol,
                received_mono_ns=self.clock.monotonic_ns(),
                received_utc_ns=self.clock.time_ns(),
            )
            self.sink.on_book_update(OrderBookUpdate(book=book, first_after_sync=True))


async def test_books_flow_to_the_engine_and_opportunities_close_at_shutdown() -> None:
    config = make_config(
        http={"host": "127.0.0.1", "port": _free_port()},
        exchanges={"binance": {"enabled": True}, "okx": {"enabled": True}},
        assets=["BTC"],
        detection={"min_persistence_ms": 0},
    )
    connectors: list[QuotingConnector] = []

    def builder(cfg: AppConfig, sink: MarketDataSink, clock: Clock) -> list[MarketDataConnector]:
        # Binance asks 100, OKX bids 101: buy on Binance, sell on OKX.
        connectors.extend(
            QuotingConnector(exchange, cfg.symbols, sink, clock, ask)
            for exchange, ask in (("binance", "100"), ("okx", "101.1"))
        )
        return list(connectors)

    recorder = OpportunityRecorder()
    telegram = FakeTelegram()
    app = Application(
        _settings(config),
        connector_builder=builder,
        opportunity_sink=recorder,
        telegram_api=telegram,
        database=unreachable_database,
    )
    stop = asyncio.Event()
    run = asyncio.create_task(app.run(stop))
    await wait_until(lambda: len(recorder.opened) == 1)
    key = OpportunityKey(symbol="BTC/USDC", buy_exchange="binance", sell_exchange="okx")
    assert recorder.opened[0].key == key

    stop.set()
    await asyncio.wait_for(run, 15)
    [closed] = recorder.closed
    assert (closed.key, closed.reason) == (key, CloseReason.SHUTDOWN)
    assert all(c.stopped for c in connectors)
    # Graceful stop: the opportunity is closed first, then every queued alert is sent.
    started, opened, closing, stopping = telegram.sent
    assert started.startswith("▶️ SYSTEM | Arbitrage monitor started")
    assert opened.startswith("🟢 ARB OPEN BTC")
    assert closing.startswith("⚪ ARB CLOSED BTC | Binance → OKX")
    assert closing.endswith("Closed because the monitor is stopping.")
    assert stopping.endswith("opportunities closed by the shutdown: 1")
    # PostgreSQL unreachable: the row stays buffered (and is reported), nothing blocks.
    assert app.storage.pending()["opportunities"] == 1


def test_enabled_exchange_without_connector_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(factory_module, "PROFILES", {})
    config = make_config(exchanges={"okx": {"enabled": True}})
    with pytest.raises(ConfigError, match="'binance' is enabled but has no connector yet"):
        build_connectors(config, sink=None, clock=None)  # type: ignore[arg-type]


def test_every_enabled_exchange_gets_a_connector() -> None:
    allowed = [e.value for e in ExchangeId if e not in EXCLUDED_EXCHANGES]
    config = make_config(exchanges={exchange: {"enabled": True} for exchange in allowed})
    connectors = build_connectors(config, sink=RecordingSink(), clock=SystemClock())
    assert [c.exchange for c in connectors] == allowed
    assert all(c.symbols == ("BTC/USDC", "ETH/USDC", "SOL/USDC") for c in connectors)


def test_main_exits_with_code_2_on_invalid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_yaml(tmp_path / "config.yaml", config_dict(app={"mode": "live"}))
    monkeypatch.setenv("ARB_CONFIG_PATH", str(path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-password")
    monkeypatch.chdir(tmp_path)  # no stray .env file
    assert entrypoint.main() == entrypoint.EXIT_CONFIG_ERROR
    captured = capsys.readouterr()
    assert "Configuration error" in captured.err
    assert "app.mode" in captured.err
    assert '"event":"config_invalid"' in captured.out


def test_main_exits_with_code_2_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_yaml(tmp_path / "config.yaml", config_dict())
    (tmp_path / "fees.yaml").write_text(SHIPPED_FEES.read_text(encoding="utf-8"), "utf-8")
    monkeypatch.setenv("ARB_CONFIG_PATH", str(path))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)
    assert entrypoint.main() == entrypoint.EXIT_CONFIG_ERROR
    error = capsys.readouterr().err
    assert "TELEGRAM_BOT_TOKEN (environment variable)" in error
    assert "POSTGRES_PASSWORD (environment variable)" in error


# -- live mode (phase 2, D39) ----------------------------------------------------------------

KEY_VARIABLES = (
    "GATEEU_API_KEY",
    "GATEEU_API_SECRET",
    "BULLISH_HMAC_PUBLIC_KEY",
    "BULLISH_HMAC_SECRET",
)


def _live_config(server: str | None, mode: str = "live") -> AppConfig:
    return make_config(
        app={"mode": mode},
        servers={"ovh": "Strasbourg", "sg": "Singapore"},
        exchanges={
            "binance": {"enabled": True, "server": "sg"},
            "okx": {"enabled": True, "server": "ovh"},
            "bullish": {"enabled": True, "server": "ovh"},
            "gateeu": {"enabled": True, "server": "ovh"},
        },
        execution={
            "symbol": "SOL/USDC",
            "exchanges": ["bullish", "gateeu"],
            "allocation_usdc": 200,
            "position_usdc": 50,
            "min_net_profit_bps": 15,
            "daily_loss_limit_usdc": 5,
            "blocked_alert_after_h": 24,
            "price_coherence": {"reference_exchanges": ["okx"]},
        },
        server=server,
    )


def _app(config: AppConfig) -> Application:
    return Application(
        _settings(config),
        connector_builder=lambda *_: [],
        telegram_api=FakeTelegram(),
        database=unreachable_database,
    )


def test_alert_only_mode_reads_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for config in (_live_config("ovh", mode="alert_only"), _live_config("sg")):
        app = _app(config)  # Singapore only alerts, even in live mode
        assert app.execution is None
        assert app.commands is None


def test_live_mode_needs_the_keys_on_the_links_server(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(CredentialsError, match="missing environment variable"):
        _app(_live_config("ovh"))


async def test_live_mode_builds_the_execution_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in KEY_VARIABLES:
        monkeypatch.setenv(name, "test-value")
    app = _app(_live_config("ovh"))
    assert app.execution is not None
    assert app.commands is None  # this Telegram double reads no updates
    assert app.execution.health()["state"] == "starting"
    await app.execution.close()
