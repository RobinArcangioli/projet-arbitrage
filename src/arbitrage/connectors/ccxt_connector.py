"""Generic connector built on ccxt's WebSocket order books (``watch_order_book``).

ccxt maintains each local order book (REST snapshot + WebSocket deltas) and validates the
update sequence / checksum where it implements a check for the exchange. This class adds:

* market discovery: only symbols that resolve to the expected active spot market are
  watched, and their trading constraints are reported (``MarketSpec``);
* conversion to immutable top-N ``OrderBook`` snapshots in ``Decimal``;
* recovery from a sequence gap or checksum error reported by ccxt, either for that book
  only or by restarting the session (``GapRecovery``, per exchange);
* sequence checks ccxt lacks for some exchanges (``SequenceGuard``);
* detection of crossed or malformed books (a crossed book the exchange documents as
  transient only invalidates the book until its next message), of a silent exchange (no
  message at all within ``silence_timeout_s``) and of a silent book (no update within
  ``book_silence_timeout_s``);
* session restarts with exponential backoff and jitter on connection-level failures.

A *session* is one ccxt exchange instance with all its WebSocket connections. Any
connection-level failure ends the session: every book of the exchange is invalidated, the
instance is closed, and a fresh one is created after the backoff delay. This trades a few
extra REST snapshots for a guaranteed clean state.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

import ccxt
import ccxt.pro

from arbitrage.clock import NS_PER_S, Clock
from arbitrage.config import ConnectorSection
from arbitrage.connectors.backoff import ExponentialBackoff
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.convert import MalformedBookError, book_from_ccxt
from arbitrage.connectors.exchanges import GapRecovery
from arbitrage.connectors.guards import GuardFactory, SequenceGuard
from arbitrage.connectors.markets import (
    MarketMismatchError,
    MarketNotListedError,
    market_spec_from_ccxt,
)
from arbitrage.logs import get_logger
from arbitrage.models import (
    ConnectorEvent,
    ConnectorEventKind,
    ConnectorHealth,
    ConnectorState,
    InvalidationReason,
    MarketSpec,
    OrderBookUpdate,
)

_CLOSE_TIMEOUT_S = 5.0
# Bound on closing the HTTP session directly when ccxt's ``close()`` did not finish.
_RELEASE_TIMEOUT_S = 2.0
# Pause at the end of ccxt's ``close()`` (``Exchange.timeout_on_exit``, 250 ms by default) so
# that TLS connections finish closing before the event loop moves on; 250 ms is too short
# for distant servers (about 230 ms round trip from the VPS to Binance in Tokyo).
_CCXT_CLOSE_PAUSE_MS = 1000
_RESYNC_WINDOW_NS = 60 * NS_PER_S
_MONITOR_INTERVAL_S = 1.0


class CcxtExchange(Protocol):
    """The subset of a ``ccxt.pro`` exchange instance used by the connector."""

    precisionMode: Any  # noqa: N815 - ccxt attribute name

    async def load_markets(self) -> Mapping[str, Any]: ...

    def watch_order_book(self, symbol: str, limit: int | None = None) -> Awaitable[Any]: ...

    async def close(self) -> None: ...


# (frame, connection): the connection is the URL of the ccxt client that received it.
RawMessageCallback = Callable[[object, str], None]
ExchangeFactory = Callable[[RawMessageCallback], CcxtExchange]


class _SessionRestart(Exception):  # noqa: N818 - control-flow signal, not an error type
    def __init__(self, reason: InvalidationReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def make_ccxt_factory(
    ccxt_id: str,
    options: Mapping[str, Any],
    *,
    rest_timeout_s: float,
    mixins: Sequence[type] = (),
) -> ExchangeFactory:
    """Build a factory of ccxt.pro exchange instances whose raw frames are tapped.

    ccxt hands every decoded WebSocket frame (text, JSON, or raw bytes for binary
    protocols) to ``Exchange.route_message`` (``ccxt/async_support/base/exchange.py``); a
    subclass overrides it to report the frame, with the URL of the receiving client, before
    normal processing. ccxt keys its clients by URL, one WebSocket connection each; some
    exchanges spread subscriptions over several (binance: ``stream()`` in
    ``ccxt/pro/binance.py`` gives each subscription its own stream index). ``mixins`` are
    placed before the ccxt class to correct its behaviour (``connectors/fixes.py``).
    """
    base_cls: Any = getattr(ccxt.pro, ccxt_id)

    def route_message(self: Any, client: Any, message: Any) -> Any:
        callback = self._arb_on_raw_message
        if callback is not None:
            callback(message, str(getattr(client, "url", "")))
        return base_cls.route_message(self, client, message)

    tapped_cls: Any = type(
        f"Tapped{base_cls.__name__}",
        (*mixins, base_cls),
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
        gap_recovery: GapRecovery = GapRecovery.SESSION,
        guard: GuardFactory | None = None,
        crossed_book_self_corrects: bool = False,
        skipped_symbols: Sequence[str] = (),
        backoff: ExponentialBackoff | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not symbols:
            raise ValueError("a connector needs at least one symbol")
        self._exchange = exchange
        self._symbols = tuple(symbols)
        # Listed by the exchange but not monitored there (exchanges.<id>.skip_assets, D31):
        # treated as not listed (D21).
        self._skipped = frozenset(skipped_symbols)
        self._depth = depth
        self._settings = settings
        self._factory = factory
        self._sink = sink
        self._clock = clock
        self._watch_limit = watch_limit
        self._gap_recovery = gap_recovery
        self._guard_factory = guard
        self._crossed_book_self_corrects = crossed_book_self_corrects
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
        # Symbols the exchange did not list at the last market discovery: their books keep
        # the NOT_LISTED reason across sessions (docs/DECISIONS.md D21).
        self._not_listed: frozenset[str] = frozenset()
        # Per-session state, reset by _supervise for every new ccxt instance.
        self._guard: SequenceGuard | None = None
        self._market_ids: dict[str, str] = {}  # exchange market id -> unified symbol
        self._session_last_message_mono_ns: int | None = None
        self._connection_last_message_mono_ns: dict[str, int] = {}  # by connection URL
        self._restart: _SessionRestart | None = None
        self._restart_event = asyncio.Event()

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
            self._guard = self._guard_factory(exchange) if self._guard_factory else None
            self._market_ids = {}
            self._session_last_message_mono_ns = None
            self._connection_last_message_mono_ns = {}
            self._restart = None
            self._restart_event = asyncio.Event()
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
        symbols = self._discover_markets(markets, exchange.precisionMode)
        if not symbols:
            raise _SessionRestart(
                InvalidationReason.UNAVAILABLE, "none of the requested symbols is available"
            )
        tasks = [
            asyncio.create_task(self._watch_symbol(exchange, symbol), name=f"watch:{symbol}")
            for symbol in symbols
        ]
        tasks.append(asyncio.create_task(self._monitor_session(), name="monitor"))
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
        for symbol in self._listed_symbols():
            self._sink.on_book_invalidated(self._exchange, symbol, reason, detail)
        if reason is not InvalidationReason.STOPPED:
            self._last_error = detail
        self._emit(ConnectorEventKind.DISCONNECTED, reason=reason, detail=detail)
        try:
            await asyncio.wait_for(exchange.close(), timeout=_CLOSE_TIMEOUT_S)
        except Exception as exc:
            self._log.warning("exchange_close_failed", error=f"{type(exc).__name__}: {exc}")
            await self._release_http(exchange)

    async def _release_http(self, exchange: CcxtExchange) -> None:
        """Close the HTTP session of an instance whose ``close()`` did not finish.

        ccxt's ``Exchange.close()`` first waits for the closing handshake of every WebSocket
        (``close_ws_clients``), which never completes while the network is down, and only
        then closes its aiohttp session (ccxt/async_support/base/exchange.py). The
        WebSockets are opened from that same session (``selected_session = self.session``,
        then ``session.ws_connect`` in ccxt/async_support/base/ws/client.py), so closing the
        session and its connector drops them all without any network exchange, instead of
        leaking them ("Unclosed client session" errors from asyncio).
        """
        for name in ("session", "tcp_connector"):
            resource = getattr(exchange, name, None)
            if resource is None or getattr(resource, "closed", True):
                continue
            try:
                await asyncio.wait_for(resource.close(), timeout=_RELEASE_TIMEOUT_S)
            except Exception as exc:
                self._log.warning(
                    "exchange_release_failed", resource=name, error=f"{type(exc).__name__}: {exc}"
                )

    def _listed_symbols(self) -> list[str]:
        return [symbol for symbol in self._symbols if symbol not in self._not_listed]

    def _discover_markets(self, markets: Mapping[str, Any], precision_mode: object) -> list[str]:
        specs: list[MarketSpec] = []
        not_listed: set[str] = set()
        for symbol in self._symbols:
            try:
                if symbol in self._skipped:
                    raise MarketNotListedError(
                        f"{symbol} is not monitored on {self._exchange}"
                        f" (exchanges.{self._exchange}.skip_assets)"
                    )
                spec = market_spec_from_ccxt(
                    exchange=self._exchange,
                    symbol=symbol,
                    market=markets.get(symbol),
                    ccxt_precision_mode=precision_mode,
                )
            except MarketMismatchError as exc:
                # Not listed: a fact about the exchange, the market is not monitored there.
                # Otherwise (inactive, unexpected market): the book is unusable.
                if isinstance(exc, MarketNotListedError):
                    reason = InvalidationReason.NOT_LISTED
                    not_listed.add(symbol)
                else:
                    reason = InvalidationReason.UNAVAILABLE
                detail = str(exc)
                self._sink.on_book_invalidated(self._exchange, symbol, reason, detail)
                self._emit(
                    ConnectorEventKind.SYMBOL_UNAVAILABLE,
                    symbol=symbol,
                    reason=reason,
                    detail=detail,
                )
                continue
            specs.append(spec)
        self._not_listed = frozenset(not_listed)
        self._market_ids = {spec.market_id: spec.symbol for spec in specs}
        if specs:
            self._sink.on_markets(self._exchange, specs)
        return [spec.symbol for spec in specs]

    async def _monitor_session(self) -> None:
        """Ends the session on a restart request (sequence guard) or when the exchange
        has been completely silent for ``silence_timeout_s`` after its first message."""
        limit_s = self._settings.silence_timeout_s
        interval_s = min(_MONITOR_INTERVAL_S, limit_s / 4)
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._restart_event.wait(), timeout=interval_s)
            if self._restart is not None:
                raise self._restart
            last = self._session_last_message_mono_ns
            if last is not None and (self._clock.monotonic_ns() - last) / NS_PER_S > limit_s:
                raise _SessionRestart(
                    InvalidationReason.STALE_STREAM,
                    f"no message from {self._exchange} within {limit_s:g} s",
                )

    # -- per-symbol stream ---------------------------------------------------------------

    async def _watch_symbol(self, exchange: CcxtExchange, symbol: str) -> None:
        first = True  # waiting for the first book of a (re)synchronisation
        while True:
            timeout = (
                self._settings.initial_sync_timeout_s
                if first
                else self._settings.book_silence_timeout_s
            )
            try:
                raw = await asyncio.wait_for(
                    exchange.watch_order_book(symbol, self._watch_limit), timeout=timeout
                )
            except TimeoutError as exc:
                detail = f"no {symbol} order book update within {timeout:g} s"
                raise _SessionRestart(InvalidationReason.STALE_STREAM, detail) from exc
            except ccxt.InvalidNonce as exc:  # includes ccxt.ChecksumError
                detail = f"{symbol}: {type(exc).__name__}: {exc}"
                if self._gap_recovery is GapRecovery.SESSION:
                    raise _SessionRestart(InvalidationReason.SEQUENCE_GAP, detail) from exc
                # ccxt has already dropped its local book and subscription for this symbol;
                # the next watch_order_book call re-subscribes and fetches a fresh snapshot.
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
                if not self._crossed_book_self_corrects or self._too_many_resyncs(symbol):
                    raise _SessionRestart(InvalidationReason.CROSSED_BOOK, detail)
                # The exchange documents such a state as transient: the book stays
                # invalid until its next message replaces it (ExchangeProfile).
                continue

            if self._restart is not None:  # a gap was seen in a frame ccxt just applied
                raise self._restart
            if not self._session_has_data:
                self._session_has_data = True
                self._set_state(ConnectorState.CONNECTED)
                self._emit(ConnectorEventKind.CONNECTED)
            self._sink.on_book_update(OrderBookUpdate(book=book, first_after_sync=first))
            first = False

    # -- helpers -------------------------------------------------------------------------

    def _on_raw_message(self, message: object, connection: str) -> None:
        now = self._clock.monotonic_ns()
        self._last_message_mono_ns = self._session_last_message_mono_ns = now
        last_by_connection = self._connection_last_message_mono_ns
        last_by_connection[connection] = now
        # The oldest last frame among the session's connections: all of them are alive
        # since then, which keeps unchanged books usable (orderbook/store.py).
        self._sink.on_raw_message(self._exchange, message, min(last_by_connection.values()))
        guard = self._guard
        if guard is None or self._restart is not None:
            return
        # Runs inside ccxt's message handler, before ccxt applies the frame: it must not
        # raise. A gap invalidates the book at once and asks for a session restart.
        try:
            gap = guard.check(message)
        except Exception as exc:
            gap = ("", f"sequence check failed: {type(exc).__name__}: {exc}")
        if gap is None:
            return
        market_id, detail = gap
        symbol = self._market_ids.get(market_id)
        detail = f"{symbol or market_id or self._exchange}: {detail}"
        for affected in (symbol,) if symbol else self._listed_symbols():
            self._resync(affected, InvalidationReason.SEQUENCE_GAP, detail)
        self._restart = _SessionRestart(InvalidationReason.SEQUENCE_GAP, detail)
        self._restart_event.set()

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
