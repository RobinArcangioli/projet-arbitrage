"""Storage without a database: rows, buffering while PostgreSQL is unreachable, sampling, and
the pipeline engine -> Telegram alerts + storage (one opportunity: two messages, one row).

The same pipeline runs against a real PostgreSQL in tests/integration/test_storage_db.py.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from arbitrage.alerts.opportunities import OpportunityAlerts
from arbitrage.alerts.sender import TelegramSender
from arbitrage.config import TelegramSection
from arbitrage.engine.types import OpportunityClosed
from arbitrage.metrics import Metrics
from arbitrage.models import ConnectorEvent, ConnectorEventKind, InvalidationReason
from arbitrage.storage.records import (
    CONNECTOR_EVENT_COLUMNS,
    OPPORTUNITY_COLUMNS,
    connector_event_row,
    opportunity_row,
    sample_bps,
    utc_datetime,
)
from arbitrage.storage.sampler import SpreadSampler
from arbitrage.storage.writer import ConnectFn, StorageWriter, _create_partition_sql
from tests.helpers import FakeTelegram, FakeTime, drain, wait_until
from tests.helpers import unreachable_database as refused
from tests.unit.test_detector import KEY, REVERSE, T0_UTC_NS, Env

D = Decimal
MS = 1_000_000
# T0_UTC_NS is 2023-11-14 22:13:20 UTC.
T0 = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


class Pipeline:
    """Detection engine -> Telegram alerts and storage writer, wired as in the application."""

    def __init__(self, connect: ConnectFn, metrics: Metrics | None = None) -> None:
        self.time = FakeTime()
        self.api = FakeTelegram()
        self.sender = TelegramSender(
            self.api, clock=self.time.clock, max_per_minute=20, sleep=self.time.sleep
        )
        self.alerts = OpportunityAlerts(self.sender, TelegramSection(), self.time.clock)
        self.writer = StorageWriter(
            connect,
            clock=self.time.clock,
            retention_days=30,
            metrics=metrics,
            flush_interval_s=0.05,
        )
        self.env = Env(sinks=[self.alerts, self.writer])

    def open_and_close(self) -> OpportunityClosed:
        """Opened at 300 ms (started at 0), peak at 400 ms, below the threshold at 500 ms,
        closed by the tick at 700 ms (200 ms grace): duration 500 ms."""
        env = self.env
        env.open_opportunity()
        env.at(400)
        env.book("okx", "101.5", "101.6")  # the peak
        env.at(500)
        env.book("okx", "100.2", "100.3")  # below the threshold
        env.tick_at(700)
        [closed] = env.sink.closed
        return closed

    async def send_alerts(self) -> None:
        await drain(self.sender)


def check_alerts(api: FakeTelegram) -> None:
    opened, closed = api.sent
    assert opened.startswith("🟢 ARB OPEN BTC | net +0.78% | +38.95 USDT on 5,000 USDT")
    assert closed.splitlines() == [
        "⚪ ARB CLOSED BTC | Binance → OKX",
        "Range: [0.10% : 1.28%] (threshold : max observed, net of fees)",
        "Duration: 500 ms | Peak at 22:13:20.400 UTC | Max profitable size at peak: 500 BTC",
    ]


async def test_one_opportunity_gives_two_messages_and_one_row() -> None:
    pipeline = Pipeline(refused)
    closed = pipeline.open_and_close()
    await pipeline.send_alerts()
    check_alerts(pipeline.api)
    assert pipeline.writer.pending() == {
        "opportunities": 1,
        "connector_events": 0,
        "spread_samples": 0,
    }
    # 63.924 USDT net at the peak (sell at 101.5) on 5005 USDT spent.
    assert closed.max_net_bps == D("63.924") / D(5005) * 10_000


def test_opportunity_row_is_the_range_the_duration_and_the_peak() -> None:
    closed = Pipeline(refused).open_and_close()
    row = dict(zip(OPPORTUNITY_COLUMNS, opportunity_row(closed), strict=True))
    assert row == {
        "asset": "BTC",
        "symbol": "BTC/USDT",
        "buy_exchange": "binance",
        "sell_exchange": "okx",
        "threshold_bps": D(10),
        "max_net_bps": closed.max_net_bps,
        "started_at": T0,
        "ended_at": T0 + timedelta(milliseconds=500),
        "duration_ms": D("500.000"),
        "close_reason": "below_threshold",
        "min_net_profit_usdt": D(5),
        "reference_size_usdt": D(5000),
        "max_at": T0 + timedelta(milliseconds=400),
        "gross_bps_at_max": closed.peak.reference.gross_bps,
        "fees_bps_at_max": closed.peak.reference.fees_bps,
        "rebalancing_bps_at_max": D(2),
        "net_profit_usdt_at_max": D("63.924"),
        "amount_at_max": D(50),
        "buy_vwap_at_max": D(100),
        "sell_vwap_at_max": D("101.5"),
        "buy_fee_rate": D("0.001"),
        "sell_fee_rate": D("0.001"),
        "buy_book_age_ms_at_max": D("400.000"),
        "sell_book_age_ms_at_max": D("0.000"),
        "max_profitable_size": D(500),
        "max_profit_usdt": closed.peak.max_size.economics.net_profit_usdt
        if closed.peak.max_size is not None
        else None,
        "max_size_limited_by": "max_trade_size",
    }


def test_connector_event_row() -> None:
    event = ConnectorEvent(
        kind=ConnectorEventKind.DISCONNECTED,
        exchange="okx",
        at_utc_ns=T0_UTC_NS + 1_500,
        symbol="BTC/USDT",
        reason=InvalidationReason.DISCONNECTED,
        detail="NetworkError: connection reset",
    )
    assert dict(zip(CONNECTOR_EVENT_COLUMNS, connector_event_row(event), strict=True)) == {
        "occurred_at": T0 + timedelta(microseconds=1),
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "kind": "disconnected",
        "reason": "disconnected",
        "detail": "NetworkError: connection reset",
    }


def test_timestamps_are_exact_to_the_microsecond() -> None:
    assert utc_datetime(T0_UTC_NS + 123_456_789) == T0 + timedelta(microseconds=123_456)


def test_samples_are_rounded_to_the_column_scale() -> None:
    assert sample_bps(D("12.346")) == D("12.35")
    assert sample_bps(D("-3.004")) == D("-3.00")
    assert sample_bps(None) is None


def test_one_partition_per_utc_day() -> None:
    assert _create_partition_sql(date(2026, 12, 31)) == (
        "CREATE TABLE IF NOT EXISTS spread_samples_20261231 PARTITION OF spread_samples"
        " FOR VALUES FROM ('2026-12-31 00:00:00+00') TO ('2027-01-01 00:00:00+00')"
    )


async def test_rows_wait_in_bounded_buffers_while_the_database_is_unreachable() -> None:
    metrics = Metrics()
    writer = StorageWriter(
        refused,
        clock=FakeTime().clock,
        retention_days=30,
        max_buffered_samples=5,
        max_buffered_records=2,
        metrics=metrics,
    )
    for i in range(3):
        writer.on_connector_event(
            ConnectorEvent(ConnectorEventKind.CONNECTED, "okx", at_utc_ns=T0_UTC_NS + i)
        )
    writer.add_spread_samples(T0_UTC_NS, [(KEY, D("1.5")), (REVERSE, None)] * 4)
    expected = {"opportunities": 0, "connector_events": 2, "spread_samples": 5}
    assert writer.pending() == expected

    def dropped(table: str) -> float | None:
        return metrics.registry.get_sample_value(
            "arb_storage_rows_dropped_total", {"table": table, "reason": "buffer_full"}
        )

    assert (dropped("connector_events"), dropped("spread_samples")) == (1, 3)

    task = asyncio.create_task(writer.run())
    try:
        await wait_until(lambda: writer.state()["last_error"] is not None)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert writer.state() == {
        "connected": False,
        "buffered": expected,
        "written": {"opportunities": 0, "connector_events": 0, "spread_samples": 0},
        "last_error": "OSError: connection refused",
    }
    assert metrics.registry.get_sample_value("arb_storage_connected") == 0
    assert not await writer.flush(1.0)  # nothing to write to: skipped, rows kept
    assert writer.pending() == expected


def test_sampler_records_every_pair_even_below_the_threshold() -> None:
    writer = StorageWriter(refused, clock=FakeTime().clock, retention_days=30)
    env = Env()
    sampler = SpreadSampler(env.engine, writer, env.clock, D(1))
    assert env.engine.net_spreads() == [(KEY, None), (REVERSE, None)]  # no books yet
    env.book("binance", "99.9", "100")
    env.book("okx", "101", "101.1")
    spreads = dict(env.engine.net_spreads())
    assert spreads[KEY] == D("38.949") / D(5005) * 10_000
    reverse = spreads[REVERSE]
    assert reverse is not None
    assert reverse < 0  # below the threshold, recorded all the same
    assert sampler.sample(T0_UTC_NS) == 2
    assert sampler.sample(T0_UTC_NS + 1_000 * MS) == 2
    assert writer.pending()["spread_samples"] == 4


def test_sampler_leaves_out_pairs_of_a_market_not_listed() -> None:
    writer = StorageWriter(refused, clock=FakeTime().clock, retention_days=30)
    env = Env(exchanges=("binance", "okx", "bybit"))
    sampler = SpreadSampler(env.engine, writer, env.clock, D(1))
    assert sampler.sample(T0_UTC_NS) == 6
    env.store.invalidate("bybit", "BTC/USDT", InvalidationReason.NOT_LISTED)
    assert [key for key, _ in env.engine.net_spreads()] == [KEY, REVERSE]
    assert sampler.sample(T0_UTC_NS + 1_000 * MS) == 2
    env.store.invalidate("bybit", "BTC/USDT", InvalidationReason.DISCONNECTED)
    assert sampler.sample(T0_UTC_NS + 2_000 * MS) == 6  # listed, merely unusable: NULLs


async def test_sampler_never_samples_an_instant_twice() -> None:
    """Event loop timers may fire slightly early: the sampler must not then sample the
    instant it just sampled again."""
    env = Env()
    writer = StorageWriter(refused, clock=env.clock, retention_days=30)
    instants: list[int] = []

    async def early_sleep(seconds: float) -> None:
        env.clock.advance_ms(seconds * 1000 - 2)  # wakes up 2 ms early
        if len(instants) == 5:
            raise asyncio.CancelledError

    class Recorder(SpreadSampler):
        def sample(self, at_utc_ns: int) -> int:
            instants.append(at_utc_ns)
            return super().sample(at_utc_ns)

    sampler = Recorder(env.engine, writer, env.clock, D(1), sleep=early_sleep)
    with contextlib.suppress(asyncio.CancelledError):
        await sampler.run()
    assert instants == [T0_UTC_NS + i * 1_000 * MS for i in range(1, 6)]
    assert writer.pending()["spread_samples"] == 5 * 2
