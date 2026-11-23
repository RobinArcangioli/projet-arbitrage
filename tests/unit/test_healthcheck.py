from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import pytest
from aiohttp import web

from arbitrage import healthcheck
from arbitrage.config import CONFIG_PATH_ENV
from tests.helpers import write_yaml


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def _probe(
    status: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> int:
    port = _free_port()
    monkeypatch.setenv(
        CONFIG_PATH_ENV, str(write_yaml(tmp_path / "c.yaml", {"http": {"port": port}}))
    )
    if status is None:  # nothing listening
        return await asyncio.to_thread(healthcheck.main, args)

    async def handler(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok" if status == 200 else "down"}, status=status)

    app = web.Application()
    app.router.add_get("/health", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        return await asyncio.to_thread(healthcheck.main, args)
    finally:
        await runner.cleanup()


async def test_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _probe(200, tmp_path, monkeypatch, []) == 0
    assert capsys.readouterr().out == ""


async def test_down_prints_body_with_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _probe(503, tmp_path, monkeypatch, ["--print"]) == 1
    assert '"status": "down"' in capsys.readouterr().out


async def test_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _probe(None, tmp_path, monkeypatch, ["--print"]) == 1
    assert "unreachable" in capsys.readouterr().err


def test_port_falls_back_to_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONFIG_PATH_ENV, str(tmp_path / "missing.yaml"))
    assert healthcheck._port() == healthcheck.DEFAULT_PORT
