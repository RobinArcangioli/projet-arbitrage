"""Live test of the whole detection chain on real books (network required): connectors,
store, engine and opportunity lifecycle. Excluded from ``make test``; run with ``make
test-live`` (or ``make vps-test-live`` from the test server).

Real net spreads stay negative after fees, so the thresholds are lowered below zero here:
ordinary spreads then cross them in both directions, which opens and closes
opportunities. Settings validation forbids negative thresholds in production. On the five
enabled exchanges, the closest pairs had median net spreads of -16.6 to -18.4 bps
(2026-11-26, 03:00 to 05:40 UTC).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from arbitrage.app import Application
from arbitrage.config import Settings, load_config
from arbitrage.engine.types import CloseReason
from arbitrage.fees import FeeSchedule
from tests.helpers import (
    SHIPPED_CONFIG,
    SHIPPED_FEES,
    TEST_SECRETS,
    FakeTelegram,
    OpportunityRecorder,
    unreachable_database,
)
from tests.unit.test_app import _free_port

pytestmark = pytest.mark.live

THRESHOLD_BPS = Decimal(-18)
RUN_S = 30


async def test_opportunities_open_and_close_on_live_books() -> None:
    config = load_config(SHIPPED_CONFIG)
    detection = config.detection.model_copy(
        update={"min_net_profit_bps": THRESHOLD_BPS, "min_net_profit_usdc": Decimal(-1000)}
    )
    config = config.model_copy(
        update={
            "detection": detection,
            "http": config.http.model_copy(update={"port": _free_port()}),
        }
    )
    settings = Settings(
        config=config,
        secrets=TEST_SECRETS,
        config_path=Path("live-test.yaml"),
        fees=FeeSchedule.load(SHIPPED_FEES),
    )
    recorder = OpportunityRecorder()
    app = Application(
        settings,
        opportunity_sink=recorder,
        telegram_api=FakeTelegram(),
        database=unreachable_database,
    )
    stop = asyncio.Event()
    run = asyncio.create_task(app.run(stop))
    await asyncio.sleep(RUN_S)
    stop.set()
    await asyncio.wait_for(run, 30)

    assert recorder.opened, f"no pair reached a threshold of {THRESHOLD_BPS} bps in {RUN_S} s"
    assert len(recorder.closed) == len(recorder.opened)  # all closed, at the latest by shutdown
    assert {e.key for e in recorder.closed} == {e.key for e in recorder.opened}
    persistence_ms = config.detection.min_persistence_ms
    for event in recorder.opened:
        assert event.evaluation.net_bps >= THRESHOLD_BPS
        assert event.opened_utc_ns - event.started_utc_ns >= persistence_ms * 1_000_000
    for closed in recorder.closed:
        assert closed.max_net_bps >= THRESHOLD_BPS
        assert closed.duration_ms >= persistence_ms
        assert closed.ended_utc_ns > closed.started_utc_ns
        assert closed.peak.reference.amount > 0
    reasons = {closed.reason for closed in recorder.closed}
    assert reasons <= {CloseReason.BELOW_THRESHOLD, CloseReason.SHUTDOWN}
    errors = app.metrics.registry.get_sample_value("arb_engine_errors_total")
    assert errors == 0
