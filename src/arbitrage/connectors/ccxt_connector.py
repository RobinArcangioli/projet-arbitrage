"""Generic connector built on ccxt's WebSocket order books (``watch_order_book``).

ccxt maintains each local order book (REST snapshot + WebSocket deltas) and validates the
update sequence / checksum where the exchange provides one. This class adds:

* conversion to immutable top-N ``OrderBook`` snapshots in ``Decimal``;
* resynchronisation of a single book after a sequence gap or checksum error (ccxt drops the
  book and re-subscribes with a fresh snapshot on the next ``watch_order_book`` call);
* detection of crossed or malformed books and of silent streams;
* session restarts with exponential backoff and jitter on connection-level failures.

A *session* is one ccxt exchange instance with all its WebSocket connections. Any
connection-level failure ends the session: every book of the exchange is invalidated, the
instance is closed, and a fresh one is created after the backoff delay. This trades a few
extra REST snapshots for a guaranteed clean state.
"""

from __future__ import annotations

import asyncio
import copy
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import ccxt
import ccxt.pro

from arbitrage.clock import NS_PER_S, Clock
from arbitrage.config import ConnectorSection
from arbitrage.connectors.backoff import ExponentialBackoff
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.logs import get_logger
from arbitrage.models import (
    BookLevel,
    ConnectorEvent,
    ConnectorEventKind,
    ConnectorHealth,
    ConnectorState,
    InvalidationReason,
    OrderBook,
    OrderBookUpdate,
)

_CLOSE_TIMEOUT_S = 5.0
# Pause at the end of ccxt's ``close()`` (``Exchange.timeout_on_exit``, 250 ms by default) so
# that TLS connections finish closing before the event loop moves on; 250 ms is too short
# for distant servers (about 230 ms round trip from the VPS to Binance in Tokyo).
_CCXT_CLOSE_PAUSE_MS = 1000
_RESYNC_WINDOW_NS = 60 * NS_PER_S


class CcxtExchange(Protocol):
    """The subset of a ``ccxt.pro`` exchange instance used by the connector."""

    async def load_markets(self) -> Mapping[str, Any]: ...

    def watch_order_book(self, symbol: str, limit: int | None = None) -> Awaitable[Any]: ...

    async def close(self) -> None: ...


RawMessageCallback = Callable[[object], None]
ExchangeFactory = Callable[[RawMessageCallback], CcxtExchange]


class MalformedBookError(ValueError):
    pass


class _SessionRestart(Exception):  # noqa: N818 - control-flow signal, not an error type
    def __init__(self, reason: InvalidationReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def make_ccxt_factory(
    ccxt_id: str, options: Mapping[str, Any], *, rest_timeout_s: float
) -> ExchangeFactory:
    """Build a factory of ccxt.pro exchange instances whose raw frames are tapped.

    ccxt hands every decoded WebSocket frame to ``Exchange.route_message`` (see
    ``ccxt/async_support/base/exchange.py``, ``client()``); a subclass overrides it to
    report the frame before normal processing.
    """
    base_cls: Any = getattr(ccxt.pro, ccxt_id)

    def route_message(self: Any, client: Any, message: Any) -> Any:
        callback = self._arb_on_raw_message
        if callback is not None:
            callback(message)
        return base_cls.route_message(self, client, message)

    tapped_cls: Any = type(
        f"Tapped{base_cls.__name__}",
        (base_cls,),
        {"route_message": route_message, "_arb_on_raw_message": None},
    )

    def factory(on_raw_message: RawMessageCallback) -> CcxtExchange:
        # Public market data only: no apiKey / secret is ever configured.
        exchange = tapped_cls(
            {
                "enableRateLimit": True,  # ccxt throttles REST calls to the exchange limits
                "timeout": int(rest_timeout_s * 1000),
                "options": copy.deepcopy(dict(options)),
            }
        )
        exchange._arb_on_raw_message = on_raw_message
        exchange.timeout_on_exit = _CCXT_CLOSE_PAUSE_MS
        result: CcxtExchange = exchange
        return result

    return factory


def to_decimal(value: object) -> Decimal:
    """Convert a ccxt numeric value to ``Decimal`` without float rounding artefacts.

    ccxt parses the exchange's decimal strings into floats. ``repr`` of a float is the
    shortest string that round-trips to the same float, which is the original decimal
    string for any value with at most 15 significant digits (prices and amounts here
    have far fewer). See docs/DECISIONS.md, D3.
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise MalformedBookError(f"non-finite number {value!r}")
        return Decimal(repr(value))
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, str):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise MalformedBookError(f"invalid number {value!r}") from exc
        if not result.is_finite():
            raise MalformedBookError(f"non-finite number {value!r}")
        return result
    raise MalformedBookError(f"unsupported number type {type(value).__name__}")


def _parse_side(levels: object, depth: int, *, descending: bool) -> tuple[BookLevel, ...]:
    if not isinstance(levels, list):
        raise MalformedBookError("order book side missing")
    parsed: list[BookLevel] = []
    previous: Decimal | None = None
    for entry in levels[:depth]:
        try:
            price, amount = to_decimal(entry[0]), to_decimal(entry[1])
        except (TypeError, IndexError) as exc:
            raise MalformedBookError(f"invalid level {entry!r}") from exc
        if price <= 0 or amount <= 0:
            raise MalformedBookError(f"non-positive level {entry!r}")
        if previous is not None and (price >= previous if descending else price <= previous):
            raise MalformedBookError("levels are not strictly sorted")
        previous = price
        parsed.append(BookLevel(price, amount))
    return tuple(parsed)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


def book_from_ccxt(
    raw: Mapping[str, Any],
    *,
    exchange: str,
    symbol: str,
    depth: int,
    received_mono_ns: int,
    received_utc_ns: int,
) -> OrderBook:
    """Normalise a ccxt order book structure (https://docs.ccxt.com/#/?id=order-book-structure)."""
    return OrderBook(
        exchange=exchange,
        symbol=symbol,
        bids=_parse_side(raw.get("bids"), depth, descending=True),
        asks=_parse_side(raw.get("asks"), depth, descending=False),
        received_mono_ns=received_mono_ns,
        received_utc_ns=received_utc_ns,
        exchange_ts_ms=_optional_int(raw.get("timestamp")),
        sequence=_optional_int(raw.get("nonce")),
    )


class CcxtConnector(MarketDataConnector):
    def __init__(
        self,
        *,
        exchange: str,
        symbols: Sequence[str],
        depth: int,
        settings: ConnectorSection,
        factory: ExchangeFactory,
        sink: MarketDataSink,
        clock: Clock,
        watch_limit: int | None = None,
        backoff: ExponentialBackoff | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not symbols:
            raise ValueError("a connector needs at least one symbol")
        self._exchange = exchange
        self._symbols = tuple(symbols)
        self._depth = depth
        self._settings = settings
        self._factory = factory
        self._sink = sink
        self._clock = clock
        self._watch_limit = watch_limit
        self._backoff = backoff or ExponentialBackoff(
            settings.reconnect_initial_delay_s, settings.reconnect_max_delay_s
        )
        self._sleep = sleep
        self._log = get_logger(__name__).bind(exchange=exchange)

        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._state = ConnectorState.STOPPED
        self._sessions = 0
        self._reconnects = 0
        self._session_has_data = False
        self._session_started_utc_ns: int | None = None
        self._last_message_mono_ns: int | None = None
        self._last_error: str | None = None
        self._resyncs: dict[str, deque[int]] = {s: deque() for s in self._symbols}

    # -- MarketDataConnector -------------------------------------------------------------

    @property
    def exchange(self) -> str:
        return self._exchange

    @property
    def symbols(self) -> Sequence[str]:
        return self._symbols

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._supervise(), name=f"connector:{self._exchange}")

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._set_state(ConnectorState.STOPPED)

    def health(self) -> ConnectorHealth:
        return ConnectorHealth(
            exchange=self._exchange,
            state=self._state,
            symbols=self._symbols,
            reconnects=self._reconnects,
            session_started_utc_ns=self._session_started_utc_ns,
            last_message_mono_ns=self._last_message_mono_ns,
            last_error=self._last_error,
        )

    # -- session supervision -------------------------------------------------------------

    async def _supervise(self) -> None:
        attempt = 0
        while not self._stopping:
            exchange = self._factory(self._on_raw_message)
            self._sessions += 1
            if self._sessions > 1:
                self._reconnects += 1
            self._session_has_data = False
            started_mono_ns = self._clock.monotonic_ns()
            self._session_started_utc_ns = self._clock.time_ns()
            self._set_state(ConnectorState.CONNECTING)
            reason, detail = InvalidationReason.DISCONNECTED, "session ended"
            try:
                await self._run_session(exchange)
            except asyncio.CancelledError:
                reason, detail = InvalidationReason.STOPPED, "connector stopped"
                raise
            except _SessionRestart as exc:
                reason, detail = exc.reason, exc.detail
            except Exception as exc:  # ccxt NetworkError/ExchangeError or unexpected failure
                reason, detail = InvalidationReason.DISCONNECTED, f"{type(exc).__name__}: {exc}"
            finally:
                await self._end_session(exchange, reason, detail)

            lasted_s = (self._clock.monotonic_ns() - started_mono_ns) / NS_PER_S
            healthy = self._session_has_data and lasted_s >= self._settings.healthy_session_s
            attempt = 1 if healthy else attempt + 1
            delay = self._backoff.delay(attempt)
            self._set_state(ConnectorState.BACKOFF)
            self._log.warning(
                "reconnect_scheduled",
                reason=reason.value,
                detail=detail,
                attempt=attempt,
                delay_s=round(delay, 3),
            )
            await self._sleep(delay)

    async def _run_session(self, exchange: CcxtExchange) -> None:
        markets = await asyncio.wait_for(
            exchange.load_markets(), timeout=self._settings.initial_sync_timeout_s
        )
        symbols = self._available_symbols(markets)
        if not symbols:
            raise _SessionRestart(
                InvalidationReason.UNAVAILABLE, "none of the requested symbols is available"
            )
        tasks = [
            asyncio.create_task(self._watch_symbol(exchange, symbol), name=f"watch:{symbol}")
            for symbol in symbols
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            if not task.cancelled() and (exc := task.exception()) is not None:
                raise exc
        raise _SessionRestart(InvalidationReason.DISCONNECTED, "watch tasks ended unexpectedly")

    async def _end_session(
        self, exchange: CcxtExchange, reason: InvalidationReason, detail: str
    ) -> None:
        # Invalidate first, before any await, so no consumer can use a dead book.
        for symbol in self._symbols:
            self._sink.on_book_invalidated(self._exchange, symbol, reason, detail)
        if reason is not InvalidationReason.STOPPED:
            self._last_error = detail
        self._emit(ConnectorEventKind.DISCONNECTED, reason=reason, detail=detail)
        try:
            await asyncio.wait_for(exchange.close(), timeout=_CLOSE_TIMEOUT_S)
        except Exception as exc:
            self._log.warning("exchange_close_failed", error=f"{type(exc).__name__}: {exc}")

    def _available_symbols(self, markets: Mapping[str, Any]) -> list[str]:
        available: list[str] = []
        for symbol in self._symbols:
            market = markets.get(symbol)
            if market is None or not market.get("spot") or market.get("active") is False:
                detail = f"{symbol} is not an active spot market on {self._exchange}"
                self._sink.on_book_invalidated(
                    self._exchange, symbol, InvalidationReason.UNAVAILABLE, detail
                )
                self._emit(
                    ConnectorEventKind.SYMBOL_UNAVAILABLE,
                    symbol=symbol,
                    reason=InvalidationReason.UNAVAILABLE,
                    detail=detail,
                )
                continue
            available.append(symbol)
        return available

    # -- per-symbol stream ---------------------------------------------------------------

    async def _watch_symbol(self, exchange: CcxtExchange, symbol: str) -> None:
        first = True  # waiting for the first book of a (re)synchronisation
        while True:
            timeout = (
                self._settings.initial_sync_timeout_s if first else self._settings.silence_timeout_s
            )
            try:
                raw = await asyncio.wait_for(
                    exchange.watch_order_book(symbol, self._watch_limit), timeout=timeout
                )
            except TimeoutError as exc:
                detail = f"no {symbol} order book update within {timeout:g} s"
                raise _SessionRestart(InvalidationReason.STALE_STREAM, detail) from exc
            except ccxt.InvalidNonce as exc:  # includes ccxt.ChecksumError
                # ccxt has already dropped its local book and subscription for this symbol;
                # the next watch_order_book call re-subscribes and fetches a fresh snapshot.
                detail = f"{type(exc).__name__}: {exc}"
                self._resync(symbol, InvalidationReason.SEQUENCE_GAP, detail)
                if self._too_many_resyncs(symbol):
                    raise _SessionRestart(
                        InvalidationReason.SEQUENCE_GAP,
                        f"more than {self._settings.max_resyncs_per_minute} resyncs of {symbol}"
                        " within 60 s",
                    ) from exc
                first = True
                continue

            try:
                book = book_from_ccxt(
                    raw,
                    exchange=self._exchange,
                    symbol=symbol,
                    depth=self._depth,
                    received_mono_ns=self._clock.monotonic_ns(),
                    received_utc_ns=self._clock.time_ns(),
                )
            except MalformedBookError as exc:
                self._resync(symbol, InvalidationReason.MALFORMED, str(exc))
                raise _SessionRestart(InvalidationReason.MALFORMED, str(exc)) from exc
            if book.is_crossed:
                detail = f"{symbol} crossed: best bid {book.bids[0].price} >= best ask " + str(
                    book.asks[0].price
                )
                self._resync(symbol, InvalidationReason.CROSSED_BOOK, detail)
                raise _SessionRestart(InvalidationReason.CROSSED_BOOK, detail)

            if not self._session_has_data:
                self._session_has_data = True
                self._set_state(ConnectorState.CONNECTED)
                self._emit(ConnectorEventKind.CONNECTED)
            self._sink.on_book_update(OrderBookUpdate(book=book, first_after_sync=first))
            first = False

    # -- helpers -------------------------------------------------------------------------

    def _on_raw_message(self, message: object) -> None:
        self._last_message_mono_ns = self._clock.monotonic_ns()
        self._sink.on_raw_message(self._exchange, message)

    def _resync(self, symbol: str, reason: InvalidationReason, detail: str) -> None:
        self._sink.on_book_invalidated(self._exchange, symbol, reason, detail)
        self._emit(ConnectorEventKind.RESYNC, symbol=symbol, reason=reason, detail=detail)

    def _too_many_resyncs(self, symbol: str) -> bool:
        now = self._clock.monotonic_ns()
        history = self._resyncs[symbol]
        history.append(now)
        while history and now - history[0] > _RESYNC_WINDOW_NS:
            history.popleft()
        return len(history) > self._settings.max_resyncs_per_minute

    def _emit(
        self,
        kind: ConnectorEventKind,
        *,
        symbol: str | None = None,
        reason: InvalidationReason | None = None,
        detail: str | None = None,
    ) -> None:
        self._sink.on_connector_event(
            ConnectorEvent(
                kind=kind,
                exchange=self._exchange,
                at_utc_ns=self._clock.time_ns(),
                symbol=symbol,
                reason=reason,
                detail=detail,
            )
        )

    def _set_state(self, state: ConnectorState) -> None:
        if state is not self._state:
            self._log.info("connector_state", state=state.value, previous=self._state.value)
            self._state = state
