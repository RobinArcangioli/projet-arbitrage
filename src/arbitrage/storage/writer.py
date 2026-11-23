"""Background writer to PostgreSQL (specification sections 5.3 and 6.6).

Producers (engine sinks, dispatcher, sampler) only append rows to in-memory buffers: they
never wait for the database. One task writes the buffers about every second with ``COPY``.

* Database unreachable or lost: the rows stay buffered and the writer reconnects with
  backoff (1 s to 30 s). Buffers are bounded; beyond the bound the oldest rows are dropped
  and counted, so an outage never exhausts memory or stops the engine.
* A batch rejected by PostgreSQL (invalid data) is retried row by row: only the rejected
  rows are dropped (logged and counted).
* ``spread_samples`` has one partition per UTC day. Partitions are created before use, and
  those older than ``spread_samples_retention_days`` are dropped hourly.
* Every statement has a timeout (``WRITE_TIMEOUT_S``): a connection that hangs (network
  cut without a reset) is detected, dropped and reopened, the rows staying buffered.
* Migrations are applied at each connection (``migrate``).
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg

from arbitrage.clock import NS_PER_S, Clock
from arbitrage.config import PostgresSection
from arbitrage.engine.types import OpportunityClosed, OpportunityKey, OpportunityOpened
from arbitrage.logs import get_logger, redact, register_secret
from arbitrage.metrics import Metrics
from arbitrage.models import ConnectorEvent
from arbitrage.storage.migrate import apply_migrations
from arbitrage.storage.records import (
    CONNECTOR_EVENT_COLUMNS,
    OPPORTUNITY_COLUMNS,
    SPREAD_SAMPLE_COLUMNS,
    connector_event_row,
    opportunity_row,
    sample_bps,
    utc_datetime,
)

_log = get_logger(__name__)

ConnectFn = Callable[[], Awaitable[asyncpg.Connection]]

# Errors after which the connection is dropped and the rows kept for a later attempt.
CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    TimeoutError,
    asyncpg.exceptions.InterfaceError,
    asyncpg.exceptions.PostgresConnectionError,
    asyncpg.exceptions.OperatorInterventionError,  # server shutting down or starting
    asyncpg.exceptions.InsufficientResourcesError,  # disk full, too many connections
    asyncpg.exceptions.InvalidAuthorizationSpecificationError,  # wrong password
)
# Errors during a write after which the batch is put back in the buffer.
_KEEP_BATCH_ERRORS: tuple[type[BaseException], ...] = (*CONNECTION_ERRORS, asyncio.CancelledError)
_PARTITION = re.compile(r"^spread_samples_(\d{8})$")
MAINTENANCE_INTERVAL_NS = 3600 * NS_PER_S
RETRY_INITIAL_S = 1.0
RETRY_MAX_S = 30.0
WRITE_TIMEOUT_S = 30.0


def postgres_connector(settings: PostgresSection, password: str) -> ConnectFn:
    register_secret(password)

    async def connect() -> asyncpg.Connection:
        return await asyncpg.connect(
            host=settings.host,
            port=settings.port,
            user=settings.user,
            password=password,
            database=settings.database,
            timeout=settings.connect_timeout_s,
            server_settings={"application_name": "arbitrage-engine", "timezone": "UTC"},
        )

    return connect


@dataclass(slots=True)
class _Buffer:
    table: str
    columns: tuple[str, ...]
    max_rows: int
    rows: deque[tuple[Any, ...]] = field(default_factory=deque)


SampleRow = tuple[datetime, OpportunityKey, Decimal | None]


class StorageWriter:
    def __init__(
        self,
        connect: ConnectFn,
        *,
        clock: Clock,
        retention_days: int,
        max_buffered_samples: int = 100_000,
        max_buffered_records: int = 10_000,
        metrics: Metrics | None = None,
        flush_interval_s: float = 1.0,
    ) -> None:
        self._connect = connect
        self._clock = clock
        self._retention_days = retention_days
        self._metrics = metrics
        self._flush_interval_s = flush_interval_s
        self._opportunities = _Buffer("opportunities", OPPORTUNITY_COLUMNS, max_buffered_records)
        self._events = _Buffer("connector_events", CONNECTOR_EVENT_COLUMNS, max_buffered_records)
        self._samples: deque[SampleRow] = deque()
        self._max_samples = max_buffered_samples
        self._lock = asyncio.Lock()
        self._conn: asyncpg.Connection | None = None
        self._pair_ids: dict[OpportunityKey, int] = {}
        self._partitions: set[date] = set()
        self._next_maintenance_ns = 0
        self._written = {"opportunities": 0, "connector_events": 0, "spread_samples": 0}
        self._last_error: str | None = None

    # -- producers (synchronous, never block) ---------------------------------------------

    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        return None  # an opportunity is recorded once finished

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        self._push(self._opportunities, opportunity_row(event))

    def on_connector_event(self, event: ConnectorEvent) -> None:
        self._push(self._events, connector_event_row(event))

    def add_spread_samples(
        self, at_utc_ns: int, samples: Iterable[tuple[OpportunityKey, Decimal | None]]
    ) -> None:
        at = utc_datetime(at_utc_ns)
        self._samples.extend((at, key, sample_bps(net_bps)) for key, net_bps in samples)
        excess = len(self._samples) - self._max_samples
        for _ in range(excess):
            self._samples.popleft()
        if excess > 0:
            self._dropped("spread_samples", "buffer_full", excess)
        self._gauge("spread_samples", len(self._samples))

    # -- state ------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._conn is not None

    def pending(self) -> dict[str, int]:
        return {
            "opportunities": len(self._opportunities.rows),
            "connector_events": len(self._events.rows),
            "spread_samples": len(self._samples),
        }

    def state(self) -> dict[str, Any]:
        """For /health."""
        return {
            "connected": self.connected,
            "buffered": self.pending(),
            "written": dict(self._written),
            "last_error": self._last_error,
        }

    # -- writing ----------------------------------------------------------------------------

    async def run(self) -> None:
        """Connect, migrate, then write the buffers every ``flush_interval_s``."""
        backoff_s = RETRY_INITIAL_S
        while True:
            try:
                async with self._lock:
                    if self._conn is None:
                        await self._open()
                    await self._write_all()
                    if self._clock.monotonic_ns() >= self._next_maintenance_ns:
                        await self._maintain()
                        self._next_maintenance_ns = (
                            self._clock.monotonic_ns() + MAINTENANCE_INTERVAL_NS
                        )
            except CONNECTION_ERRORS as exc:
                await self._lost(exc)
                await asyncio.sleep(backoff_s)
                backoff_s = min(backoff_s * 2, RETRY_MAX_S)
                continue
            except Exception as exc:
                self._last_error = _describe(exc)
                _log.exception("storage_write_failed")
                await asyncio.sleep(backoff_s)
                backoff_s = min(backoff_s * 2, RETRY_MAX_S)
                continue
            backoff_s = RETRY_INITIAL_S
            await asyncio.sleep(self._flush_interval_s)

    async def flush(self, timeout_s: float) -> bool:
        """Write what is buffered now (at shutdown). False if it could not be done."""
        if self._conn is None:
            _log.warning("storage_flush_skipped", reason="not connected", pending=self.pending())
            return False
        try:
            async with asyncio.timeout(timeout_s), self._lock:
                if self._conn is None:
                    return False
                await self._write_all()
        except CONNECTION_ERRORS as exc:  # TimeoutError included
            _log.warning("storage_flush_incomplete", error=_describe(exc), pending=self.pending())
            return False
        return True

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close(timeout=5)
            except Exception:
                conn.terminate()
        self._set_connected(False)

    # -- internals ------------------------------------------------------------------------

    async def _open(self) -> None:
        conn = await self._connect()
        try:
            await apply_migrations(conn)
            self._pair_ids = await _load_pair_ids(conn)
        except BaseException:
            conn.terminate()
            raise
        self._conn = conn
        self._partitions.clear()
        self._next_maintenance_ns = 0
        self._last_error = None
        self._set_connected(True)
        _log.info("storage_connected", pending=self.pending())

    async def _lost(self, exc: BaseException) -> None:
        self._last_error = _describe(exc)
        if self._conn is not None:
            self._conn.terminate()
            self._conn = None
        self._set_connected(False)
        _log.warning("storage_unavailable", error=self._last_error, pending=self.pending())

    async def _write_all(self) -> None:
        conn = self._conn
        if conn is None:
            return
        await self._write_buffer(conn, self._opportunities)
        await self._write_buffer(conn, self._events)
        await self._write_samples(conn)

    async def _write_buffer(self, conn: asyncpg.Connection, buffer: _Buffer) -> None:
        if not buffer.rows:
            return
        batch = list(buffer.rows)
        buffer.rows.clear()
        try:
            await conn.copy_records_to_table(
                buffer.table, records=batch, columns=buffer.columns, timeout=WRITE_TIMEOUT_S
            )
        except _KEEP_BATCH_ERRORS:
            self._restore(buffer, batch)
            raise
        except asyncpg.PostgresError:
            # Invalid data somewhere in the batch: isolate the rejected rows.
            for index, row in enumerate(batch):
                try:
                    await conn.copy_records_to_table(
                        buffer.table,
                        records=[row],
                        columns=buffer.columns,
                        timeout=WRITE_TIMEOUT_S,
                    )
                except _KEEP_BATCH_ERRORS:
                    self._restore(buffer, batch[index:])
                    raise
                except asyncpg.PostgresError as exc:
                    self._dropped(buffer.table, "rejected", 1)
                    _log.error("storage_row_rejected", table=buffer.table, error=_describe(exc))
                else:
                    self._count_written(buffer.table, 1)
        else:
            self._count_written(buffer.table, len(batch))
        self._gauge(buffer.table, len(buffer.rows))

    async def _write_samples(self, conn: asyncpg.Connection) -> None:
        if not self._samples:
            return
        batch = list(self._samples)
        self._samples.clear()
        try:
            await self._ensure_pairs(conn, {key for _, key, _ in batch})
            await self._ensure_partitions(conn, {at.date() for at, _, _ in batch})
            rows = [(at, self._pair_ids[key], net_bps) for at, key, net_bps in batch]
            await conn.copy_records_to_table(
                "spread_samples",
                records=rows,
                columns=SPREAD_SAMPLE_COLUMNS,
                timeout=WRITE_TIMEOUT_S,
            )
        except _KEEP_BATCH_ERRORS:
            self._samples.extendleft(reversed(batch))
            excess = len(self._samples) - self._max_samples
            for _ in range(excess):
                self._samples.popleft()
            if excess > 0:
                self._dropped("spread_samples", "buffer_full", excess)
            raise
        except asyncpg.PostgresError as exc:
            self._dropped("spread_samples", "rejected", len(batch))
            _log.error("storage_samples_rejected", rows=len(batch), error=_describe(exc))
        else:
            self._count_written("spread_samples", len(batch))
        self._gauge("spread_samples", len(self._samples))

    async def _ensure_pairs(self, conn: asyncpg.Connection, keys: set[OpportunityKey]) -> None:
        missing = [key for key in keys if key not in self._pair_ids]
        if not missing:
            return
        await conn.execute(
            "INSERT INTO spread_pairs (symbol, buy_exchange, sell_exchange)"
            " SELECT * FROM unnest($1::text[], $2::text[], $3::text[])"
            " ON CONFLICT DO NOTHING",
            [k.symbol for k in missing],
            [k.buy_exchange for k in missing],
            [k.sell_exchange for k in missing],
            timeout=WRITE_TIMEOUT_S,
        )
        self._pair_ids = await _load_pair_ids(conn)

    async def _ensure_partitions(self, conn: asyncpg.Connection, days: set[date]) -> None:
        for day in sorted(days - self._partitions):
            await conn.execute(_create_partition_sql(day), timeout=WRITE_TIMEOUT_S)
            self._partitions.add(day)

    async def _maintain(self) -> None:
        """Create today's and tomorrow's partitions; drop those past the retention."""
        conn = self._conn
        if conn is None:
            return
        today = utc_datetime(self._clock.time_ns()).date()
        await self._ensure_partitions(conn, {today, today + timedelta(days=1)})
        cutoff = today - timedelta(days=self._retention_days)
        rows = await conn.fetch(
            "SELECT c.relname FROM pg_inherits i"
            " JOIN pg_class c ON c.oid = i.inhrelid"
            " JOIN pg_class p ON p.oid = i.inhparent"
            " WHERE p.relname = 'spread_samples'",
            timeout=WRITE_TIMEOUT_S,
        )
        for row in rows:
            match = _PARTITION.match(row["relname"])
            if match is None:
                continue
            day = datetime.strptime(match[1], "%Y%m%d").date()  # noqa: DTZ007 - a date only
            if day < cutoff:  # every sample in it is older than the retention
                await conn.execute(
                    f"DROP TABLE IF EXISTS {row['relname']}", timeout=WRITE_TIMEOUT_S
                )
                self._partitions.discard(day)
                _log.info("spread_samples_partition_dropped", day=day.isoformat())

    def _push(self, buffer: _Buffer, row: tuple[Any, ...]) -> None:
        buffer.rows.append(row)
        if len(buffer.rows) > buffer.max_rows:
            buffer.rows.popleft()
            self._dropped(buffer.table, "buffer_full", 1)
            _log.error("storage_buffer_full", table=buffer.table)
        self._gauge(buffer.table, len(buffer.rows))

    def _restore(self, buffer: _Buffer, rows: Sequence[tuple[Any, ...]]) -> None:
        buffer.rows.extendleft(reversed(rows))
        excess = len(buffer.rows) - buffer.max_rows
        for _ in range(excess):
            buffer.rows.popleft()
        if excess > 0:
            self._dropped(buffer.table, "buffer_full", excess)
        self._gauge(buffer.table, len(buffer.rows))

    def _count_written(self, table: str, count: int) -> None:
        self._written[table] += count
        if self._metrics is not None:
            self._metrics.storage_rows_written.labels(table=table).inc(count)

    def _dropped(self, table: str, reason: str, count: int) -> None:
        if self._metrics is not None:
            self._metrics.storage_rows_dropped.labels(table=table, reason=reason).inc(count)

    def _gauge(self, table: str, count: int) -> None:
        if self._metrics is not None:
            self._metrics.storage_buffered.labels(table=table).set(count)

    def _set_connected(self, connected: bool) -> None:
        if self._metrics is not None:
            self._metrics.storage_connected.set(1 if connected else 0)


def _create_partition_sql(day: date) -> str:
    # Identifier and bounds come from a date object, never from outside input.
    start, end = day.isoformat(), (day + timedelta(days=1)).isoformat()
    return (
        f"CREATE TABLE IF NOT EXISTS spread_samples_{day:%Y%m%d}"
        f" PARTITION OF spread_samples FOR VALUES FROM ('{start} 00:00:00+00')"
        f" TO ('{end} 00:00:00+00')"
    )


async def _load_pair_ids(conn: asyncpg.Connection) -> dict[OpportunityKey, int]:
    rows = await conn.fetch(
        "SELECT id, symbol, buy_exchange, sell_exchange FROM spread_pairs", timeout=WRITE_TIMEOUT_S
    )
    return {
        OpportunityKey(r["symbol"], r["buy_exchange"], r["sell_exchange"]): r["id"] for r in rows
    }


def _describe(exc: BaseException) -> str:
    return redact(f"{type(exc).__name__}: {exc}")[:300]
