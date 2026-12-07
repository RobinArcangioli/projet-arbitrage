"""PostgreSQL storage against a real server: migrations, rows, daily partitions, retention,
rejected rows, a lost connection, the summary views, and the end-to-end scenario (one
opportunity: exactly one row and two Telegram messages), also replayed from a real
recording.

Needs ``ARB_TEST_DATABASE_URL`` (a role allowed to create databases); ``make vps-test``
starts a throwaway PostgreSQL for it. Every test gets a fresh database.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import pytest

from arbitrage.clock import NS_PER_S
from arbitrage.engine.types import OpportunityKey
from arbitrage.metrics import Metrics
from arbitrage.models import ConnectorEvent, ConnectorEventKind, InvalidationReason
from arbitrage.storage import ledger
from arbitrage.storage.migrate import apply_migrations, available_migrations
from arbitrage.storage.records import utc_datetime
from arbitrage.storage.writer import ConnectFn, StorageWriter
from tests.helpers import FakeTime, wait_until
from tests.integration.test_replay import run_scenario
from tests.unit.test_dashboards import sql_queries
from tests.unit.test_detector import KEY, REVERSE
from tests.unit.test_storage import Pipeline, check_alerts

D = Decimal
DATABASE_URL = os.environ.get("ARB_TEST_DATABASE_URL", "")
APP_NAME = "arbitrage-test-writer"
DAY_NS = 86_400 * NS_PER_S

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not DATABASE_URL, reason="ARB_TEST_DATABASE_URL is not set"),
]


@pytest.fixture
async def dsn() -> AsyncIterator[str]:
    """A fresh, empty database; dropped afterwards."""
    name = f"arb_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(DATABASE_URL)
    try:
        await admin.execute(f"CREATE DATABASE {name}")
        try:
            yield urlsplit(DATABASE_URL)._replace(path=f"/{name}").geturl()
        finally:
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    finally:
        await admin.close()


def connector(dsn: str) -> ConnectFn:
    async def connect() -> asyncpg.Connection:
        return await asyncpg.connect(
            dsn, server_settings={"application_name": APP_NAME, "timezone": "UTC"}
        )

    return connect


@contextlib.asynccontextmanager
async def running(writer: StorageWriter) -> AsyncIterator[StorageWriter]:
    task = asyncio.create_task(writer.run())
    try:
        await wait_until(lambda: writer.connected, within_s=10)
        yield writer
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await writer.close()


async def written(writer: StorageWriter, **counts: int) -> None:
    """Wait until ``counts`` rows per table are written, then for the end of that pass."""
    await wait_until(
        lambda: all(writer.state()["written"][table] >= n for table, n in counts.items()),
        within_s=15,
    )
    assert await writer.flush(5)


async def fetch(dsn: str, query: str, *args: Any) -> list[tuple[Any, ...]]:
    conn = await asyncpg.connect(dsn, server_settings={"timezone": "UTC"})
    try:
        return [tuple(row) for row in await conn.fetch(query, *args)]
    finally:
        await conn.close()


async def partitions(dsn: str) -> set[str]:
    rows = await fetch(
        dsn,
        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
        " JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'spread_samples'",
    )
    return {name for (name,) in rows}


def writer_at(dsn: str, utc: datetime, metrics: Metrics | None = None) -> StorageWriter:
    time = FakeTime(start_utc_ms=int(utc.timestamp() * 1000))
    return StorageWriter(
        connector(dsn), clock=time.clock, retention_days=30, metrics=metrics, flush_interval_s=0.05
    )


async def test_migrations_are_applied_once(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        assert await apply_migrations(conn) == ["0001", "0002", "0003"]
        assert await apply_migrations(conn) == []
        rows = await conn.fetch("SELECT version, name FROM schema_migrations ORDER BY version")
        assert [tuple(row) for row in rows] == [
            ("0001", "initial"),
            ("0002", "usdc_reference"),
            ("0003", "execution_ledger"),
        ]
        for relation in (
            "opportunities",
            "spread_pairs",
            "spread_samples",
            "spread_samples_view",
            "connector_events",
            "opportunity_summary",
            "opportunity_summary_by_asset",
            "opportunity_max_net_bps_distribution",
            "exec_balances",
            "exec_positions",
            "exec_orders",
            "exec_fills",
        ):
            assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", relation), relation
    finally:
        await conn.close()


async def test_usdc_migration_keeps_earlier_rows(dsn: str) -> None:
    # A database created before D28: amounts in USDT columns, one row recorded.
    initial = next(m for m in available_migrations() if m.version == "0001")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "CREATE TABLE schema_migrations (version text PRIMARY KEY, name text NOT NULL,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        await conn.execute(initial.sql)
        await conn.execute(
            "INSERT INTO schema_migrations (version, name) VALUES ('0001', 'initial')"
        )
        await conn.execute(
            "INSERT INTO opportunities (asset, symbol, buy_exchange, sell_exchange,"
            " threshold_bps, max_net_bps, started_at, ended_at, duration_ms, close_reason,"
            " min_net_profit_usdt, reference_size_usdt, max_at, gross_bps_at_max,"
            " fees_bps_at_max, rebalancing_bps_at_max, net_profit_usdt_at_max, amount_at_max,"
            " buy_vwap_at_max, sell_vwap_at_max, buy_fee_rate, sell_fee_rate,"
            " buy_book_age_ms_at_max, sell_book_age_ms_at_max, max_profitable_size,"
            " max_profit_usdt, max_size_limited_by)"
            " VALUES ('BTC', 'BTC/USDT', 'binance', 'okx', 10, 12, now(), now(), 400,"
            " 'below_threshold', 5, 5000, now(), 32, 20, 2, 6, 0.05, 100000, 100320, 0.001,"
            " 0.001, 10, 10, 0.1, 12, 'profitability')"
        )
        assert await apply_migrations(conn) == ["0002", "0003"]
        row = await conn.fetchrow(
            "SELECT symbol, min_net_profit_usdc, reference_size_usdc, net_profit_usdc_at_max,"
            " max_profit_usdc FROM opportunities"
        )
        assert row is not None
        assert tuple(row) == ("BTC/USDT", D(5), D(5000), D(6), D(12))
    finally:
        await conn.close()


async def test_replayed_scenario_gives_exactly_one_row_and_two_messages(
    dsn: str, tmp_path: Path
) -> None:
    """The known scenario of ``test_replay.py`` (Binance BTC prices lowered by 2 % in a real
    recording), with the database: its two Telegram messages are checked there."""
    result = await run_scenario(tmp_path, database=connector(dsn))
    (closed,) = result.runs[0].collector.closed
    rows = await fetch(
        dsn,
        "SELECT symbol, buy_exchange, sell_exchange, close_reason, lower(net_bps_range),"
        " upper(net_bps_range), started_at, ended_at FROM opportunities",
    )
    assert rows == [
        (
            "BTC/USDC",
            "binance",
            "mexc",
            "shutdown",
            result.config.detection.min_net_profit_bps,  # threshold of config/config.yaml
            closed.max_net_bps,
            utc_datetime(closed.started_utc_ns),
            utc_datetime(closed.ended_utc_ns),
        )
    ]
    events = await fetch(
        dsn, "SELECT exchange, kind, coalesce(reason, '') FROM connector_events ORDER BY id"
    )
    assert sorted(events) == [
        ("binance", "connected", ""),
        ("binance", "disconnected", "stopped"),
        ("mexc", "connected", ""),
        ("mexc", "disconnected", "stopped"),
    ]


async def test_one_opportunity_gives_exactly_one_row_and_two_messages(dsn: str) -> None:
    pipeline = Pipeline(connector(dsn))
    async with running(pipeline.writer):
        closed = pipeline.open_and_close()
        await pipeline.send_alerts()
        await written(pipeline.writer, opportunities=1)
    check_alerts(pipeline.api)
    rows = await fetch(
        dsn,
        "SELECT symbol, buy_exchange, sell_exchange, lower(net_bps_range),"
        " upper(net_bps_range), started_at, ended_at, duration_ms, close_reason"
        " FROM opportunities",
    )
    assert rows == [
        (
            "BTC/USDC",
            "binance",
            "okx",
            D(10),
            closed.max_net_bps,
            utc_datetime(closed.started_utc_ns),
            utc_datetime(closed.ended_utc_ns),
            D(500),
            "below_threshold",
        )
    ]


async def test_events_and_samples_go_to_daily_partitions(dsn: str) -> None:
    now = datetime(2026, 11, 23, 23, 59, 59, tzinfo=UTC)
    writer = writer_at(dsn, now)
    now_ns = int(now.timestamp()) * NS_PER_S
    writer.on_connector_event(
        ConnectorEvent(
            ConnectorEventKind.DISCONNECTED,
            "okx",
            at_utc_ns=now_ns,
            symbol="BTC/USDC",
            reason=InvalidationReason.DISCONNECTED,
            detail="NetworkError: connection reset",
        )
    )
    writer.add_spread_samples(now_ns, [(KEY, D("12.346")), (REVERSE, None)])
    writer.add_spread_samples(now_ns + NS_PER_S, [(KEY, D("-3.5")), (REVERSE, D(1))])
    async with running(writer):
        await written(writer, connector_events=1, spread_samples=4)

    assert await fetch(
        dsn, "SELECT occurred_at, exchange, symbol, kind, reason, detail FROM connector_events"
    ) == [
        (
            now,
            "okx",
            "BTC/USDC",
            "disconnected",
            "disconnected",
            "NetworkError: connection reset",
        )
    ]
    tomorrow = datetime(2026, 11, 24, tzinfo=UTC)
    assert await fetch(
        dsn,
        "SELECT sampled_at, asset, symbol, buy_exchange, sell_exchange, net_bps"
        " FROM spread_samples_view ORDER BY sampled_at, buy_exchange",
    ) == [
        (now, "BTC", "BTC/USDC", "binance", "okx", D("12.35")),
        (now, "BTC", "BTC/USDC", "okx", "binance", None),
        (tomorrow, "BTC", "BTC/USDC", "binance", "okx", D("-3.50")),
        (tomorrow, "BTC", "BTC/USDC", "okx", "binance", D("1.00")),
    ]
    assert await partitions(dsn) == {"spread_samples_20261123", "spread_samples_20261124"}
    assert len(await fetch(dsn, "SELECT id FROM spread_pairs")) == 2


async def test_retention_drops_whole_days_past_it(dsn: str) -> None:
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    writer = writer_at(dsn, now)  # 30 days of retention
    now_ns = int(now.timestamp()) * NS_PER_S
    writer.add_spread_samples(now_ns - 31 * DAY_NS, [(KEY, D(1))])  # 2026-10-23: all too old
    writer.add_spread_samples(now_ns - 30 * DAY_NS, [(KEY, D(2))])  # 2026-10-24: partly recent
    writer.add_spread_samples(now_ns, [(KEY, D(3))])
    async with running(writer):
        await written(writer, spread_samples=3)
    assert await partitions(dsn) == {
        "spread_samples_20261024",
        "spread_samples_20261123",
        "spread_samples_20261124",  # created ahead
    }
    assert await fetch(dsn, "SELECT net_bps FROM spread_samples ORDER BY sampled_at") == [
        (D("2.00"),),
        (D("3.00"),),
    ]


async def test_a_rejected_row_is_dropped_alone(dsn: str) -> None:
    metrics = Metrics()
    pipeline = Pipeline(connector(dsn), metrics)
    closed = pipeline.open_and_close()
    # Breaks the opportunities_range_order constraint (threshold above the maximum).
    pipeline.writer.on_opportunity_closed(
        dataclasses.replace(closed, threshold_bps=closed.max_net_bps + 1)
    )
    async with running(pipeline.writer):
        await written(pipeline.writer, opportunities=1)
    assert await fetch(dsn, "SELECT threshold_bps FROM opportunities") == [(D(10),)]
    assert pipeline.writer.pending()["opportunities"] == 0
    assert (
        metrics.registry.get_sample_value(
            "arb_storage_rows_dropped_total", {"table": "opportunities", "reason": "rejected"}
        )
        == 1
    )


async def test_rows_survive_a_lost_connection(dsn: str) -> None:
    writer = writer_at(dsn, datetime(2026, 11, 23, tzinfo=UTC))
    async with running(writer):
        terminated = await fetch(
            dsn,
            "SELECT count(*) FILTER (WHERE pg_terminate_backend(pid))"
            " FROM pg_stat_activity WHERE application_name = $1",
            APP_NAME,
        )
        assert terminated == [(1,)]
        await asyncio.sleep(0.2)
        writer.on_connector_event(ConnectorEvent(ConnectorEventKind.CONNECTED, "okx", 0))
        await written(writer, connector_events=1)  # after a reconnection (1 s backoff)
        assert writer.state()["last_error"] is None
    assert await fetch(dsn, "SELECT kind FROM connector_events") == [("connected",)]


async def test_summary_views(dsn: str) -> None:
    pipeline = Pipeline(connector(dsn))
    btc = pipeline.open_and_close()  # 500 ms, max 127.72 bps
    later = dataclasses.replace(
        btc,
        started_utc_ns=btc.started_utc_ns + 60 * NS_PER_S,
        ended_utc_ns=btc.started_utc_ns + 61_500_000_000,
        duration_ms=1500.0,
    )
    eth = dataclasses.replace(
        btc, key=OpportunityKey("ETH/USDC", "binance", "okx"), duration_ms=100.0
    )
    pipeline.writer.on_opportunity_closed(later)
    pipeline.writer.on_opportunity_closed(eth)
    async with running(pipeline.writer):
        await written(pipeline.writer, opportunities=3)

    assert await fetch(
        dsn,
        "SELECT asset, buy_exchange, sell_exchange, opportunities, median_duration_ms,"
        " max_duration_ms, round(max_max_net_bps, 2), last_started_at"
        " FROM opportunity_summary ORDER BY asset",
    ) == [
        (
            "BTC",
            "binance",
            "okx",
            2,
            1000.0,
            D(1500),
            D("127.72"),
            utc_datetime(later.started_utc_ns),
        ),
        ("ETH", "binance", "okx", 1, 100.0, D(100), D("127.72"), utc_datetime(eth.started_utc_ns)),
    ]
    assert await fetch(
        dsn, "SELECT asset, opportunities FROM opportunity_summary_by_asset ORDER BY asset"
    ) == [("BTC", 2), ("ETH", 1)]
    assert await fetch(
        dsn,
        "SELECT asset, bucket_from_bps, opportunities"
        " FROM opportunity_max_net_bps_distribution ORDER BY asset",
    ) == [("BTC", D(125), 2), ("ETH", D(125), 1)]


def expand_grafana_macros(raw_sql: str) -> str:
    """The Grafana PostgreSQL macros used by the dashboards, expanded for the last 24 hours
    (https://grafana.com/docs/grafana/latest/datasources/postgres/query-editor/#macros),
    and the dashboard variables at sample values."""
    text = re.sub(
        r"\$__timeFilter\((\w+)\)", r"\1 BETWEEN now() - interval '24 hours' AND now()", raw_sql
    )
    text = re.sub(
        r"\$__timeGroupAlias\((\w+), *(?:'[^']+'|\$__interval)\)",
        r"date_trunc('minute', \1) AS time",
        text,
    )
    text = text.replace("$symbol", "'BTC/USDC', 'ETH/USDC'").replace("$threshold_bps", "10")
    assert "$" not in text, text
    return text


async def test_dashboard_queries_run_on_the_schema(dsn: str) -> None:
    pipeline = Pipeline(connector(dsn))
    now_ns = int(datetime.now(UTC).timestamp()) * NS_PER_S
    pipeline.writer.add_spread_samples(now_ns, [(KEY, D("12.5")), (REVERSE, None)])
    pipeline.writer.on_connector_event(
        ConnectorEvent(ConnectorEventKind.DISCONNECTED, "okx", at_utc_ns=now_ns)
    )
    closed = pipeline.open_and_close()
    # Recent, so that the 24-hour filters keep it.
    offset = now_ns - closed.started_utc_ns
    pipeline.writer.on_opportunity_closed(
        dataclasses.replace(
            closed,
            started_utc_ns=closed.started_utc_ns + offset,
            ended_utc_ns=closed.ended_utc_ns + offset,
        )
    )
    async with running(pipeline.writer):
        await written(pipeline.writer, opportunities=2, spread_samples=2, connector_events=1)
    conn = await asyncpg.connect(dsn)
    try:
        for title, raw_sql in sql_queries():
            async with conn.transaction(readonly=True):
                rows = await conn.fetch(expand_grafana_macros(raw_sql))
            assert rows, title
    finally:
        await conn.close()


async def test_execution_ledger_records_a_position(dsn: str) -> None:
    """Milestone 2.2 ledger (migration 0003): balances, one position, its two legs (one
    Gate EU market buy given in USDC, D37), fills recorded once, the position closed."""
    at = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)

    @dataclasses.dataclass(frozen=True)
    class Bal:
        asset: str
        free: Decimal
        locked: Decimal

    conn = await asyncpg.connect(dsn, server_settings={"timezone": "UTC"})
    try:
        await apply_migrations(conn)
        assert (
            await ledger.record_balances(
                conn,
                "gateeu",
                [Bal("USDC", D("108.46515"), D(0)), Bal("SOL", D("1.765233"), D(0))],
                read_at=at,
                source="check",
            )
            == 2
        )
        position_id = await ledger.open_position(
            conn,
            ledger.PositionOpened(
                symbol="SOL/USDC",
                buy_exchange="gateeu",
                sell_exchange="bullish",
                quantity=D("0.819"),
                decided_at=at,
                detected_net_bps=D("18.4"),
                detected_buy_vwap=D("60.95"),
                detected_sell_vwap=D("61.12"),
            ),
        )
        buy_id = await ledger.record_order(
            conn,
            ledger.OrderSent(
                position_id,
                "leg",
                "gateeu",
                "SOL/USDC",
                "buy",
                "t-1",
                at,
                requested_quote=D("49.92"),
            ),
        )
        sell_id = await ledger.record_order(
            conn,
            ledger.OrderSent(
                position_id,
                "leg",
                "bullish",
                "SOL/USDC",
                "sell",
                "2",
                at,
                requested_quantity=D("0.819"),
            ),
        )
        with pytest.raises(ValueError, match="either a quantity or a quote amount"):
            await ledger.record_order(
                conn, ledger.OrderSent(position_id, "leg", "gateeu", "SOL/USDC", "buy", "t-2", at)
            )
        with pytest.raises(asyncpg.UniqueViolationError):  # same client order id
            await ledger.record_order(
                conn,
                ledger.OrderSent(
                    position_id,
                    "leg",
                    "gateeu",
                    "SOL/USDC",
                    "buy",
                    "t-1",
                    at,
                    requested_quote=D(1),
                ),
            )
        fill = ledger.Fill("9001", at, D("60.95"), D("0.819"), D("0.000819"), "SOL", True)
        assert await ledger.record_fill(conn, buy_id, fill) is True
        assert await ledger.record_fill(conn, buy_id, fill) is False  # recorded once
        await ledger.update_order(
            conn,
            buy_id,
            ledger.OrderState(
                "filled",
                exchange_order_id="g-1",
                finished_at=at,
                filled_quantity=D("0.819"),
                fee=D("0.000819"),
                fee_currency="SOL",
            ),
        )
        await ledger.update_order(conn, buy_id, ledger.OrderState("filled", error=None))
        await ledger.update_order(conn, sell_id, ledger.OrderState("rejected", error="halted"))
        await ledger.close_position(
            conn, position_id, status="undone", closed_at=at, note="sell leg rejected"
        )
        order = await conn.fetchrow(
            "SELECT status, exchange_order_id, filled_quantity, fee_currency"
            " FROM exec_orders WHERE id = $1",
            buy_id,
        )
        assert order is not None
        assert tuple(order) == ("filled", "g-1", D("0.819"), "SOL")  # kept by COALESCE
        position = await conn.fetchrow(
            "SELECT status, closed_at, note FROM exec_positions WHERE id = $1", position_id
        )
        assert position is not None
        assert tuple(position) == ("undone", at, "sell leg rejected")
        with pytest.raises(ValueError, match="cannot close a position as 'open'"):
            await ledger.close_position(conn, position_id, status="open", closed_at=at)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE exec_orders SET side = 'short' WHERE id = $1", buy_id)
    finally:
        await conn.close()
