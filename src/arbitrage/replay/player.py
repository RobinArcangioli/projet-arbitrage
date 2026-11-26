"""Replay driver: the recorded events, in order, on a replay clock.

For each record the player moves the ``ReplayClock`` to the record's time, hands the record
to its exchange feed (frame to a ccxt client, markets, REST snapshot or connection token to
the instance waiting for it, session boundary) and then lets every task that became ready
run before the next record (``settle``). The detection engines are ticked on the same clock every
``TICK_INTERVAL_S`` of replayed time, like the production timer.

Sessions follow the recording. A connector's backoff sleep ends when the recording starts
the exchange's next session, so frames of session ``n`` reach the ccxt instance created
for it; a session that ended in the recording is ended in the replay too (its clients are
dropped as on a lost connection) unless the replay already ended it by itself. If the
replay restarts a session that went on in the recording (it found a gap the live run did
not, for example in a modified recording), the new instance reads the rest of that same
recorded session.

Speed: 0 replays as fast as possible; otherwise recorded time runs ``speed`` times faster
than real time (1 = real time).
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import ccxt

from arbitrage.clock import NS_PER_S
from arbitrage.connectors.base import MarketDataSink
from arbitrage.connectors.ccxt_connector import ExchangeFactory, RawMessageCallback
from arbitrage.engine.detector import TICK_INTERVAL_S
from arbitrage.logs import get_logger
from arbitrage.models import (
    ConnectorEvent,
    InvalidationReason,
    MarketSpec,
    OrderBookUpdate,
)
from arbitrage.replay.ccxt_replay import ReplayClient
from arbitrage.replay.recording import Header, Record, book_digest, decode_frame

_log = get_logger(__name__)

TICK_NS = int(TICK_INTERVAL_S * NS_PER_S)
# Bound of the loop iterations of ``settle`` (a frame needs a handful).
_SETTLE_MAX_ROUNDS = 10_000
_SETTLE_FALLBACK_ROUNDS = 50


async def settle() -> None:
    """Run every callback that is ready (ccxt futures, connector loops) until none is left.

    CPython's event loop keeps the callbacks to run in ``_ready``; without it (another
    loop implementation) a fixed number of iterations is used.
    """
    ready = getattr(asyncio.get_running_loop(), "_ready", None)
    rounds = _SETTLE_MAX_ROUNDS if ready is not None else _SETTLE_FALLBACK_ROUNDS
    for _ in range(rounds):
        await asyncio.sleep(0)
        if ready is not None and not ready:
            return


class ReplayClock:
    """``Clock`` driven by the player: the recorder's times, replayed."""

    def __init__(self, start_mono_ns: int, start_utc_ns: int) -> None:
        self._origin_mono_ns = start_mono_ns
        self._origin_utc_ns = start_utc_ns
        self._now_ns = start_mono_ns

    def monotonic_ns(self) -> int:
        return self._now_ns

    def time_ns(self) -> int:
        return self._origin_utc_ns + (self._now_ns - self._origin_mono_ns)

    def advance_to(self, mono_ns: int) -> None:
        self._now_ns = max(self._now_ns, mono_ns)


@dataclass(slots=True)
class FeedStats:
    frames: int = 0
    dropped_between_sessions: int = 0  # the replayed connector was in its backoff
    dropped_no_connection: int = 0  # ccxt had not opened that connection in the replay
    handler_errors: int = 0  # ccxt raised while handling a frame
    forced_session_ends: int = 0


@dataclass(slots=True)
class BookCheck:
    live: int = 0  # books the live connector produced (fingerprints in the recording)
    replayed: int = 0  # books the replayed connector produced
    matched: int = 0  # live books found, in order, among the replayed ones

    @property
    def identical(self) -> bool:
        return self.matched == self.live


class BookVerifier:
    """Checks that every book of the live run is rebuilt, in the same order.

    Live connectors may skip intermediate states (several frames handled before the
    connector reads the book); the replay handles frames one by one. The live sequence of
    fingerprints must therefore be a subsequence of the replayed one.
    """

    def __init__(self) -> None:
        self._pending: dict[tuple[str, str], deque[str]] = {}
        self.books: dict[tuple[str, str], BookCheck] = {}

    def register(self, exchange: str, symbol: str) -> None:
        self._pending.setdefault((exchange, symbol), deque())
        self.books.setdefault((exchange, symbol), BookCheck())

    def replayed(self, exchange: str, symbol: str, digest: str) -> None:
        pending = self._pending.get((exchange, symbol))
        if pending is not None:
            pending.append(digest)
            self.books[(exchange, symbol)].replayed += 1

    def live(self, exchange: str, symbol: str, digest: str) -> None:
        pending = self._pending.get((exchange, symbol))
        if pending is None:
            return
        check = self.books[(exchange, symbol)]
        check.live += 1
        while pending:
            if pending.popleft() == digest:
                check.matched += 1
                return


class VerifyingSink:
    """Connector sink of the replay: forwards to the dispatcher, fingerprints every book
    and counts connector events."""

    def __init__(self, inner: MarketDataSink, verifier: BookVerifier) -> None:
        self._inner = inner
        self._verifier = verifier
        self.events: Counter[tuple[str, str, str]] = Counter()  # (exchange, kind, reason)

    def on_markets(self, exchange: str, specs: Sequence[MarketSpec]) -> None:
        self._inner.on_markets(exchange, specs)

    def on_book_update(self, update: OrderBookUpdate) -> None:
        book = update.book
        self._verifier.replayed(book.exchange, book.symbol, book_digest(book))
        self._inner.on_book_update(update)

    def on_book_invalidated(
        self, exchange: str, symbol: str, reason: InvalidationReason, detail: str | None
    ) -> None:
        self._inner.on_book_invalidated(exchange, symbol, reason, detail)

    def on_connector_event(self, event: ConnectorEvent) -> None:
        reason = event.reason.value if event.reason else ""
        self.events[(event.exchange, event.kind.value, reason)] += 1
        self._inner.on_connector_event(event)

    def on_raw_message(
        self, exchange: str, message: object, connections_alive_mono_ns: int
    ) -> None:
        self._inner.on_raw_message(exchange, message, connections_alive_mono_ns)


class ReplayInstance:
    """The replay side of one ccxt instance (``ReplaySource`` of ``ReplayMixin``)."""

    def __init__(self, feed: ExchangeFeed, session: int) -> None:
        self.feed = feed
        self.session = session
        self.clients: dict[str, ReplayClient] = {}
        self._token_index: int | None = None  # last token record of the session taken

    async def markets(self) -> list[dict[str, Any]]:
        return await self.feed.markets(self.session)

    async def order_book(self, symbol: str) -> Any:
        return await self.feed.order_book(self.session, symbol)

    async def token(self) -> Any:
        self._token_index, record = await self.feed.token(self.session, self._token_index)
        if "err" in record:
            raise ccxt.NetworkError(f"recorded error: {record['err']}")
        return record["r"]

    def on_client(self, client: ReplayClient) -> None:
        self.clients[client.url] = client

    def drop(self, error: Exception) -> None:
        for client in list(self.clients.values()):
            client.drop(error)

    def frame(self, connection: str, message: object) -> bool:
        client = self.clients.get(connection)
        if client is None or client.closed():
            return False
        client.inject(message)
        return True


class ExchangeFeed:
    """Recorded sessions of one exchange, handed to the replayed connector's instances."""

    def __init__(self, exchange: str, player: Player) -> None:
        self.exchange = exchange
        self._player = player
        self.session = 1  # recorded session read by the current (or next) instance
        self.session_ended = False
        self.instance: ReplayInstance | None = None
        self.stats = FeedStats()
        self._markets: dict[int, asyncio.Future[list[dict[str, Any]]]] = {}
        self._books: dict[tuple[int, str], asyncio.Queue[Record]] = {}
        self._tokens: dict[int, list[Record]] = {}
        self._token_released = asyncio.Event()
        self._next_session = asyncio.Event()
        self._waiter: asyncio.Future[None] | None = None

    # -- connector side ------------------------------------------------------------------

    def wrap_factory(self, factory: ExchangeFactory) -> ExchangeFactory:
        def create(on_raw_message: RawMessageCallback) -> Any:
            exchange: Any = factory(on_raw_message)
            instance = ReplayInstance(self, self.session)
            exchange._arb_replay = instance
            self.instance = instance
            return exchange

        return create

    async def sleep(self, delay_s: float) -> None:
        """The connector's backoff between two sessions, on the replay clock."""
        self.instance = None
        clock = self._player.clock
        deadline = clock.monotonic_ns() + int(delay_s * NS_PER_S)
        while not self.session_ended and clock.monotonic_ns() < deadline:
            self._waiter = self._player.timer(deadline)
            try:
                await self._waiter
            finally:
                self._waiter = None
        if self.session_ended:
            await self._next_session.wait()

    async def markets(self, session: int) -> list[dict[str, Any]]:
        return await asyncio.shield(self._markets_future(session))

    async def order_book(self, session: int, symbol: str) -> Any:
        record = await self._book_queue(session, symbol).get()
        if "err" in record:
            raise ccxt.NetworkError(f"recorded error: {record['err']}")
        return record["r"]

    async def token(self, session: int, after: int | None) -> tuple[int, Record]:
        """A token record of the session, with its index in the session.

        An instance's first request (``after`` None) gets the latest token released so far:
        an instance that the replay restarted on its own goes on with the address the
        recording uses. A later request of the same instance (ccxt asks again when the
        token has expired) waits for the next token of the session.
        """
        tokens = self._tokens.setdefault(session, [])
        wanted = 0 if after is None else after + 1
        while len(tokens) <= wanted:
            await self._token_released.wait()  # replaced by a new event at each release
        index = len(tokens) - 1 if after is None else wanted
        return index, tokens[index]

    # -- player side ---------------------------------------------------------------------

    def start_session(self, session: int) -> None:
        if session <= self.session:
            return  # the first session starts with the replay
        instance = self.instance
        if instance is not None and instance.session < session:
            self._force_end(instance, "next session started")
        self.session = session
        self.session_ended = False
        event, self._next_session = self._next_session, asyncio.Event()
        event.set()
        self._wake()

    def end_session(self, session: int, reason: str | None) -> None:
        if session != self.session or reason == InvalidationReason.STOPPED.value:
            # "stopped" is the recorder stopping its connectors at the end of the recording
            # (frames still in flight follow it); the replay stops its own connectors when
            # the records run out.
            return
        self.session_ended = True
        instance = self.instance
        if instance is not None and instance.session == session:
            self._force_end(instance, reason or "disconnected")
        self._wake()

    def release_markets(self, session: int, markets: list[dict[str, Any]]) -> None:
        future = self._markets_future(session)
        if not future.done():
            future.set_result(markets)

    def release_order_book(self, session: int, symbol: str, record: Record) -> None:
        self._book_queue(session, symbol).put_nowait(record)

    def release_token(self, session: int, record: Record) -> None:
        self._tokens.setdefault(session, []).append(record)
        released, self._token_released = self._token_released, asyncio.Event()
        released.set()

    def frame(self, record: Record) -> None:
        self.stats.frames += 1
        instance = self.instance
        if instance is None or instance.session != record["n"]:
            self.stats.dropped_between_sessions += 1
            return
        try:
            delivered = instance.frame(record["c"], decode_frame(record))
        except Exception as exc:
            # The network client would lose its receive loop; the replay goes on.
            self.stats.handler_errors += 1
            _log.warning(
                "replay_frame_failed",
                exchange=self.exchange,
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        if not delivered:
            self.stats.dropped_no_connection += 1

    # -- internals -----------------------------------------------------------------------

    def _force_end(self, instance: ReplayInstance, reason: str) -> None:
        self.stats.forced_session_ends += 1
        instance.drop(ccxt.NetworkError(f"replayed end of session: {reason}"))

    def _wake(self) -> None:
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(None)

    def _markets_future(self, session: int) -> asyncio.Future[list[dict[str, Any]]]:
        future = self._markets.get(session)
        if future is None:
            future = self._markets[session] = asyncio.get_running_loop().create_future()
        return future

    def _book_queue(self, session: int, symbol: str) -> asyncio.Queue[Record]:
        queue = self._books.get((session, symbol))
        if queue is None:
            queue = self._books[(session, symbol)] = asyncio.Queue()
        return queue


@dataclass(slots=True)
class ReplayStats:
    records: int = 0
    skipped: int = 0  # records of exchanges that are not replayed
    ticks: int = 0
    first_mono_ns: int | None = None
    last_mono_ns: int | None = None
    real_seconds: float = 0.0
    live_events: Counter[tuple[str, str, str]] = field(default_factory=Counter)

    @property
    def replayed_seconds(self) -> float:
        if self.first_mono_ns is None or self.last_mono_ns is None:
            return 0.0
        return (self.last_mono_ns - self.first_mono_ns) / NS_PER_S


class Player:
    def __init__(
        self,
        header: Header,
        clock: ReplayClock,
        *,
        exchanges: Iterable[str],
        verifier: BookVerifier | None = None,
        tick: Callable[[], None] | None = None,
        speed: float = 0.0,
    ) -> None:
        if speed < 0:
            raise ValueError("speed must be >= 0")
        self.header = header
        self.clock = clock
        self.feeds = {exchange: ExchangeFeed(exchange, self) for exchange in exchanges}
        self._verifier = verifier
        self._tick = tick
        self._speed = speed
        self._next_tick_ns = header.start_mono_ns + TICK_NS
        self._timers: list[tuple[int, int, asyncio.Future[None]]] = []
        self._sequence = itertools.count()
        self.stats = ReplayStats()
        self._real_start = time.monotonic()

    def feed(self, exchange: str) -> ExchangeFeed:
        return self.feeds[exchange]

    def timer(self, deadline_ns: int) -> asyncio.Future[None]:
        """Future resolved when the replay clock reaches ``deadline_ns``."""
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._timers, (deadline_ns, next(self._sequence), future))
        return future

    async def run(self, records: Iterable[Record]) -> ReplayStats:
        self._real_start = time.monotonic()
        stats = self.stats
        for record in records:
            kind = record.get("k")
            if kind in ("header", "footer"):
                continue
            stats.records += 1
            exchange = record.get("x")
            if exchange is not None and exchange not in self.feeds:
                stats.skipped += 1
                continue
            at_ns = record["m"]
            if stats.first_mono_ns is None:
                stats.first_mono_ns = self.header.start_mono_ns
            await self._advance(at_ns)
            self._dispatch(kind, exchange, record)
            if kind not in ("book", "event"):  # these only update the replay's counters
                await settle()
        stats.last_mono_ns = self.clock.monotonic_ns()
        stats.real_seconds = time.monotonic() - self._real_start
        return stats

    async def _advance(self, at_ns: int) -> None:
        while self._next_tick_ns <= at_ns:
            await self._move_to(self._next_tick_ns)
            if self._tick is not None:
                self._tick()
                self.stats.ticks += 1
                await settle()
            self._next_tick_ns += TICK_NS
        await self._move_to(at_ns)

    async def _move_to(self, at_ns: int) -> None:
        if self._speed > 0:
            elapsed_s = (at_ns - self.header.start_mono_ns) / NS_PER_S / self._speed
            delay = self._real_start + elapsed_s - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        self.clock.advance_to(at_ns)
        woken = False
        while self._timers and self._timers[0][0] <= at_ns:
            _, _, future = heapq.heappop(self._timers)
            if not future.done():
                future.set_result(None)
                woken = True
        if woken:
            await settle()

    def _dispatch(self, kind: str | None, exchange: str | None, record: Record) -> None:
        if kind == "book":
            if self._verifier is not None and exchange is not None:
                self._verifier.live(exchange, record["s"], record["d"])
            return
        if kind == "event":
            self.stats.live_events[
                (str(exchange), str(record.get("kind")), str(record.get("reason") or ""))
            ] += 1
            return
        if exchange is None:
            return
        feed = self.feeds[exchange]
        if kind == "ws":
            feed.frame(record)
        elif kind == "rest":
            feed.release_order_book(record["n"], record["s"], record)
        elif kind == "token":
            feed.release_token(record["n"], record)
        elif kind == "markets":
            feed.release_markets(record["n"], record["markets"])
        elif kind == "session":
            if record.get("e") == "start":
                feed.start_session(record["n"])
            else:
                feed.end_session(record["n"], record.get("reason"))
