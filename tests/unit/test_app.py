from __future__ import annotations

import asyncio
import socket
from collections.abc import Sequence
from pathlib import Path

import aiohttp
import pytest

from arbitrage import __main__ as entrypoint
from arbitrage.app import Application
from arbitrage.clock import Clock, SystemClock
from arbitrage.config import AppConfig, ConfigError, ExchangeId, Secrets, Settings
from arbitrage.connectors import factory as factory_module
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.factory import build_connectors
from tests.helpers import RecordingSink, config_dict, make_config, write_yaml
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
    secrets = Secrets(telegram_bot_token="1:x", telegram_chat_id="1", _env_file=None)  # type: ignore[arg-type]
    return Settings(config=config, secrets=secrets, config_path=Path("test.yaml"))


async def test_application_lifecycle() -> None:
    port = _free_port()
    config = make_config(http={"host": "127.0.0.1", "port": port})
    created: list[TrackingConnector] = []

    def builder(cfg: AppConfig, sink: MarketDataSink, clock: Clock) -> list[MarketDataConnector]:
        connector = TrackingConnector("binance", cfg.symbols)
        created.append(connector)
        return [connector]

    app = Application(_settings(config), connector_builder=builder)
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
    assert body["exchanges"]["binance"]["books"].keys() == {"BTC/USDT", "ETH/USDT", "SOL/USDT"}
    assert created[0].started

    stop.set()
    await asyncio.wait_for(run, 5)
    assert created[0].stopped


def test_enabled_exchange_without_connector_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(factory_module, "PROFILES", {})
    config = make_config(exchanges={"okx": {"enabled": True}})
    with pytest.raises(ConfigError, match="'binance' is enabled but has no connector yet"):
        build_connectors(config, sink=None, clock=None)  # type: ignore[arg-type]


def test_every_enabled_exchange_gets_a_connector() -> None:
    config = make_config(exchanges={e.value: {"enabled": True} for e in ExchangeId})
    connectors = build_connectors(config, sink=RecordingSink(), clock=SystemClock())
    assert [c.exchange for c in connectors] == [e.value for e in ExchangeId]
    assert all(c.symbols == ("BTC/USDT", "ETH/USDT", "SOL/USDT") for c in connectors)


def test_main_exits_with_code_2_on_invalid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_yaml(tmp_path / "config.yaml", config_dict(app={"mode": "live"}))
    monkeypatch.setenv("ARB_CONFIG_PATH", str(path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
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
    monkeypatch.setenv("ARB_CONFIG_PATH", str(path))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    assert entrypoint.main() == entrypoint.EXIT_CONFIG_ERROR
    assert "TELEGRAM_BOT_TOKEN (environment variable)" in capsys.readouterr().err
