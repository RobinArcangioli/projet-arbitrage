"""Execution engine without a database (milestone 2.3, D39): nothing is traded before a
successful start. The full flow runs against PostgreSQL in
``tests/integration/test_execution_db.py``."""

from __future__ import annotations

import asyncio
import contextlib

from arbitrage.execution.engine import ExecutionEngine
from arbitrage.market_registry import MarketRegistry
from arbitrage.orderbook.store import BookStore
from tests.helpers import (
    EXECUTION,
    TEST_FRESHNESS,
    CollectedAlerts,
    FakeGateway,
    FakeTime,
    make_fees,
    unreachable_database,
    wait_until,
)


async def test_a_failed_start_is_announced_once_and_retried() -> None:
    time = FakeTime()
    alerts = CollectedAlerts()
    gateways = {"bullish": FakeGateway("bullish", "100"), "gateeu": FakeGateway("gateeu", "101")}
    engine = ExecutionEngine(
        EXECUTION,
        store=BookStore(time.clock, TEST_FRESHNESS),
        markets=MarketRegistry(),
        fees=make_fees(),
        clock=time.clock,
        alerts=alerts,
        gateways=gateways,
        readers={},
        connect=unreachable_database,
        sleep=time.sleep,
    )
    task = asyncio.create_task(engine.run())
    try:
        await wait_until(lambda: len(time.sleeps) >= 3)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert time.sleeps[:3] == [60.0, 60.0, 60.0]  # reconcile_interval_s
    assert engine.state() == "starting (OSError: connection refused)"
    assert alerts.texts == [
        "LIVE start of SOL/USDC Bullish <-> Gate EU failed: OSError: connection refused\n"
        "No order is sent; the engine tries again every minute."
    ]
    engine.on_book_changed("bullish", "SOL/USDC")
    assert engine._task is None
    assert (await engine.command("/resume")).startswith("Not started yet")
    await engine.close()
    assert gateways["bullish"].closed
