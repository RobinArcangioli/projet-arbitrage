"""Recording of the raw market data (``scripts/record.py``, specification section 6.8).

The recorder runs the production connectors (same ccxt classes, fixes and sequence guards)
for a given duration and writes everything a replay needs to rebuild the same books
without network: the WebSocket frames as ccxt received them, the markets and the REST
snapshots ccxt loaded, the session boundaries, and a fingerprint of every book the
connector produced (``recording.py`` describes the format). It sends no alert and writes
nothing to the database.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ccxt

from arbitrage import revision
from arbitrage.clock import NS_PER_S, Clock, SystemClock
from arbitrage.config import AppConfig
from arbitrage.connectors.base import MarketDataSink
from arbitrage.connectors.ccxt_connector import ExchangeFactory, RawMessageCallback
from arbitrage.connectors.factory import build_connectors
from arbitrage.logs import get_logger
from arbitrage.models import (
    ConnectorEvent,
    ConnectorEventKind,
    InvalidationReason,
    MarketSpec,
    OrderBookUpdate,
)
from arbitrage.replay.recording import (
    FORMAT_VERSION,
    Header,
    RecordingWriter,
    book_digest,
    encode_frame,
)

_log = get_logger(__name__)


class SessionRecorder:
    """Records the frames and REST results of one ccxt instance (one session)."""

    def __init__(
        self, writer: RecordingWriter, exchange: str, session: int, symbols: Sequence[str]
    ) -> None:
        self._writer = writer
        self.exchange = exchange
        self.session = session
        self._symbols = tuple(symbols)

    def frame(self, connection: str, message: object) -> None:
        self._writer.write(
            "ws", x=self.exchange, n=self.session, c=connection, **encode_frame(message)
        )

    def markets(self, markets: Mapping[str, Any]) -> None:
        watched = [markets[symbol] for symbol in self._symbols if symbol in markets]
        self._writer.write("markets", x=self.exchange, n=self.session, markets=watched)

    def rest(
        self, symbol: str, limit: int | None, result: Any = None, error: str | None = None
    ) -> None:
        fields: dict[str, Any] = {"x": self.exchange, "n": self.session, "s": symbol}
        fields["limit"] = limit
        if error is not None:
            fields["err"] = error
        else:
            fields["r"] = result
        self._writer.write("rest", **fields)

    def token(self, result: Any = None, error: str | None = None) -> None:
        fields: dict[str, Any] = {"x": self.exchange, "n": self.session}
        if error is not None:
            fields["err"] = error
        else:
            fields["r"] = result
        self._writer.write("token", **fields)


class RecordingMixin:
    """First class of the recorded ccxt instances: records what ccxt loads over REST.

    ``load_markets`` and ``fetch_order_book`` are the REST calls the connectors rely on
    (``ccxt/async_support/base/exchange.py``: the order book snapshots of Binance and
    MEXC go through ``fetch_rest_order_book_safe`` -> ``fetch_order_book``), plus
    KuCoin's token request ``public_post_bullet_public``.

    ccxt calls some of them by their camelCase alias (``publicPostBulletPublic``). Its
    ``Exchange.__init__`` (``ccxt/base/exchange.py``) points every camelCase alias of the
    instance's class at the snake_case method found there, so overriding the snake_case
    name covers both.
    """

    _arb_recorder: SessionRecorder | None = None

    async def load_markets(self, reload: bool = False, params: Any = None) -> Any:
        markets = await super().load_markets(reload, params or {})  # type: ignore[misc]
        if self._arb_recorder is not None:
            self._arb_recorder.markets(markets)
        return markets

    async def fetch_order_book(
        self, symbol: str, limit: int | None = None, params: Any = None
    ) -> Any:
        recorder = self._arb_recorder
        try:
            result = await super().fetch_order_book(symbol, limit, params or {})  # type: ignore[misc]
        except Exception as exc:
            if recorder is not None:
                recorder.rest(symbol, limit, error=f"{type(exc).__name__}: {exc}")
            raise
        if recorder is not None:
            recorder.rest(symbol, limit, result=result)
        return result

    async def public_post_bullet_public(self, params: Any = None) -> Any:
        """KuCoin's public token request (POST /api/v1/bullet-public).

        ccxt 4.5.93 calls it in ``negotiate_helper`` (``ccxt/pro/kucoin.py``) and builds
        the WebSocket address from its result: ``<endpoint>?token=...&connectId=public``
        (https://www.kucoin.com/docs-new/websocket-api/base-info/get-public-token-spot-margin).
        The frames are recorded with that address, so the replay needs the same result.
        """
        recorder = self._arb_recorder
        try:
            result = await super().public_post_bullet_public(params or {})  # type: ignore[misc]
        except Exception as exc:
            if recorder is not None:
                recorder.token(error=f"{type(exc).__name__}: {exc}")
            raise
        if recorder is not None:
            recorder.token(result=result)
        return result


class RecordingSink:
    """Connector sink of the recorder: book fingerprints, events and session ends."""

    def __init__(self, writer: RecordingWriter, sessions: Mapping[str, int]) -> None:
        self._writer = writer
        self._sessions = sessions  # current session number per exchange
        self.books = 0

    def on_markets(self, exchange: str, specs: Sequence[MarketSpec]) -> None:
        pass

    def on_book_update(self, update: OrderBookUpdate) -> None:
        book = update.book
        self.books += 1
        self._writer.write("book", x=book.exchange, s=book.symbol, d=book_digest(book))

    def on_book_invalidated(
        self, exchange: str, symbol: str, reason: InvalidationReason, detail: str | None
    ) -> None:
        pass

    def on_connector_event(self, event: ConnectorEvent) -> None:
        self._writer.write(
            "event",
            x=event.exchange,
            kind=event.kind.value,
            s=event.symbol,
            reason=event.reason.value if event.reason else None,
            detail=event.detail,
        )
        if event.kind is ConnectorEventKind.DISCONNECTED:
            self._writer.write(
                "session",
                x=event.exchange,
                n=self._sessions.get(event.exchange, 0),
                e="end",
                reason=event.reason.value if event.reason else None,
                detail=event.detail,
            )

    def on_raw_message(
        self, exchange: str, message: object, connections_alive_mono_ns: int
    ) -> None:
        pass


def recording_factory(
    writer: RecordingWriter, sessions: dict[str, int], symbols: Sequence[str]
) -> Any:
    """``build_connectors`` factory wrapper: one ``SessionRecorder`` per ccxt instance."""

    def wrap(exchange: str, factory: ExchangeFactory) -> ExchangeFactory:
        def create(on_raw_message: RawMessageCallback) -> Any:
            sessions[exchange] = sessions.get(exchange, 0) + 1
            recorder = SessionRecorder(writer, exchange, sessions[exchange], symbols)
            writer.write("session", x=exchange, n=recorder.session, e="start")

            def tap(message: object, connection: str) -> None:
                recorder.frame(connection, message)  # before ccxt parses (and mutates) it
                on_raw_message(message, connection)

            instance: Any = factory(tap)
            instance._arb_recorder = recorder
            return instance

        return create

    return wrap


@dataclass(frozen=True, slots=True)
class RecordingSummary:
    path: Path
    duration_s: float
    counts: dict[str, int]
    size_bytes: int
    sessions: int  # ccxt instances created, all exchanges together (one per connection)


async def record(
    config: AppConfig,
    path: Path,
    *,
    duration_s: float,
    stop: asyncio.Event | None = None,
    clock: Clock | None = None,
) -> RecordingSummary:
    """Record the exchanges and symbols of ``config`` for ``duration_s`` (or until
    ``stop`` is set)."""
    clock = clock or SystemClock()
    writer = RecordingWriter(path, clock)
    started_mono_ns = clock.monotonic_ns()
    header = Header(
        format=FORMAT_VERSION,
        start_mono_ns=started_mono_ns,
        start_utc_ns=clock.time_ns(),
        exchanges=tuple(exchange.value for exchange in config.enabled_exchanges),
        symbols=tuple(config.symbols),
        depth=config.detection.order_book_depth,
        revision=revision(),
        ccxt_version=str(getattr(ccxt, "__version__", "unknown")),
    )
    writer.write_record(header.to_record())
    sessions: dict[str, int] = {}
    sink: MarketDataSink = RecordingSink(writer, sessions)
    connectors = build_connectors(
        config,
        sink,
        clock,
        extra_mixins=(RecordingMixin,),
        wrap_factory=recording_factory(writer, sessions, config.symbols),
    )
    _log.info(
        "recording_started",
        path=str(path),
        duration_s=duration_s,
        exchanges=list(header.exchanges),
        symbols=list(header.symbols),
    )
    stop = stop or asyncio.Event()
    try:
        for connector in connectors:
            await connector.start()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=duration_s)
    finally:
        await asyncio.gather(*(c.stop() for c in connectors), return_exceptions=True)
        writer.write("footer", counts=dict(writer.counts))
        writer.close()
    summary = RecordingSummary(
        path=path,
        duration_s=(clock.monotonic_ns() - started_mono_ns) / NS_PER_S,
        counts=dict(writer.counts),
        size_bytes=path.stat().st_size,  # noqa: ASYNC240 - once, after the end
        sessions=sum(sessions.values()),
    )
    _log.info(
        "recording_finished",
        path=str(path),
        duration_s=round(summary.duration_s, 1),
        frames=summary.counts.get("ws", 0),
        books=summary.counts.get("book", 0),
        size_bytes=summary.size_bytes,
    )
    return summary
