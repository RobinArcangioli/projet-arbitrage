"""CcxtConnector behaviour against a scripted fake ccxt exchange (no network)."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import ccxt
import pytest
from ccxt.base.decimal_to_precision import TICK_SIZE

from arbitrage.clock import ManualClock, SystemClock
from arbitrage.connectors import ccxt_connector
from arbitrage.connectors.ccxt_connector import CcxtConnector, CcxtExchange, RawMessageCallback
from arbitrage.connectors.exchanges import GapRecovery
from arbitrage.connectors.guards import GuardFactory
from arbitrage.models import ConnectorEventKind, ConnectorState, InvalidationReason, PrecisionMode
from tests.helpers import (
    FAST_CONNECTOR_SETTINGS,
    RecordingSink,
    ccxt_book,
    ccxt_market,
    wait_until,
)

SYMBOLS = ("BTC/USDC", "ETH/USDC")
MS = 1_000_000
WS0 = "wss://stream.example.invalid/ws/0"
WS1 = "wss://stream.example.invalid/ws/1"
MARKETS = {s: ccxt_market(s) for s in SYMBOLS}
GOOD_BOOK = ccxt_book([(100.0, 1.0)], [(101.0, 1.0)], timestamp=1_700_000_000_000, nonce=1)


class FakeExchange:
    """Each ``watch_order_book`` call pops the next scripted item for that symbol:
    a book dict is returned, an exception is raised; an empty queue blocks (silence)."""

    precisionMode = TICK_SIZE  # noqa: N815 - ccxt attribute name

    def __init__(self, markets: Mapping[str, Any], on_raw: RawMessageCallback) -> None:
        self.markets = dict(markets)
        self.on_raw = on_raw
        self.queues: dict[str, asyncio.Queue[Any]] = {}
        self.watch_calls: Counter[str] = Counter()
        self.load_error: BaseException | None = None
        self.closed = False

    def queue(self, symbol: str) -> asyncio.Queue[Any]:
        return self.queues.setdefault(symbol, asyncio.Queue())

    def frame(self, message: object, connection: str = WS0) -> None:
        """A WebSocket frame received by ccxt on ``connection``."""
        self.on_raw(message, connection)

    def push(self, symbol: str, *items: Any) -> None:
        for item in items:
            self.queue(symbol).put_nowait(item)

    async def load_markets(self) -> Mapping[str, Any]:
        if self.load_error is not None:
            raise self.load_error
        return self.markets

    async def watch_order_book(self, symbol: str, limit: int | None = None) -> Any:
        self.watch_calls[symbol] += 1
        item = await self.queue(symbol).get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


@dataclass
class Harness:
    markets: Mapping[str, Any] = field(default_factory=lambda: MARKETS)
    exchanges: list[FakeExchange] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)
    sink: RecordingSink = field(default_factory=RecordingSink)
    load_errors: list[BaseException] = field(default_factory=list)

    def factory(self, on_raw: RawMessageCallback) -> CcxtExchange:
        exchange = FakeExchange(self.markets, on_raw)
        if self.load_errors:
            exchange.load_error = self.load_errors.pop(0)
        self.exchanges.append(exchange)
        return exchange

    async def fake_sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        await asyncio.sleep(0)

    @property
    def current(self) -> FakeExchange:
        return self.exchanges[-1]

    async def wait_sessions(self, count: int) -> None:
        await wait_until(lambda: len(self.exchanges) >= count)

    def connector(
        self,
        clock: Any = None,
        gap_recovery: GapRecovery = GapRecovery.BOOK,
        guard: GuardFactory | None = None,
        crossed_book_self_corrects: bool = False,
        skipped_symbols: tuple[str, ...] = (),
        **settings: Any,
    ) -> CcxtConnector:
        return CcxtConnector(
            exchange="binance",
            symbols=SYMBOLS,
            depth=20,
            settings=FAST_CONNECTOR_SETTINGS.model_copy(update=settings),
            factory=self.factory,
            sink=self.sink,
            clock=clock or SystemClock(),
            gap_recovery=gap_recovery,
            guard=guard,
            crossed_book_self_corrects=crossed_book_self_corrects,
            skipped_symbols=skipped_symbols,
            sleep=self.fake_sleep,
        )


@pytest.fixture
def harness() -> Harness:
    return Harness()


async def _started(h: Harness, **settings: Any) -> CcxtConnector:
    connector = h.connector(**settings)  # gap_recovery / guard may be passed too
    await connector.start()
    await h.wait_sessions(1)
    return connector


async def test_streams_updates_and_reports_connected(harness: Harness) -> None:
    connector = await _started(harness)
    harness.current.push("BTC/USDC", GOOD_BOOK, GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 2)

    first, second = harness.sink.updates
    assert first.first_after_sync
    assert not second.first_after_sync
    assert first.book.symbol == "BTC/USDC"
    assert first.book.exchange_ts_ms == 1_700_000_000_000
    assert len(harness.sink.events_of(ConnectorEventKind.CONNECTED)) == 1
    assert connector.health().state is ConnectorState.CONNECTED
    await connector.stop()


async def test_sequence_gap_resyncs_only_that_book(harness: Harness) -> None:
    connector = await _started(harness)
    harness.current.push("BTC/USDC", GOOD_BOOK, ccxt.ChecksumError("gap"), GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 2)

    gaps = harness.sink.invalidations_of(InvalidationReason.SEQUENCE_GAP)
    assert [(g.symbol, g.reason) for g in gaps] == [("BTC/USDC", InvalidationReason.SEQUENCE_GAP)]
    resyncs = harness.sink.events_of(ConnectorEventKind.RESYNC)
    assert [e.symbol for e in resyncs] == ["BTC/USDC"]
    assert harness.sink.updates[1].first_after_sync  # fresh snapshot after the resync
    assert len(harness.exchanges) == 1  # same session: no reconnection
    assert harness.current.watch_calls["BTC/USDC"] == 4
    await connector.stop()


async def test_invalid_nonce_is_treated_as_sequence_gap(harness: Harness) -> None:
    connector = await _started(harness)
    harness.current.push("ETH/USDC", ccxt.InvalidNonce("nonce"), GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)
    assert harness.sink.invalidations_of(InvalidationReason.SEQUENCE_GAP)[0].symbol == "ETH/USDC"
    await connector.stop()


async def test_repeated_gaps_restart_the_session(harness: Harness) -> None:
    connector = await _started(harness)  # max_resyncs_per_minute = 2
    harness.current.push("BTC/USDC", *(ccxt.ChecksumError("gap") for _ in range(3)))
    await harness.wait_sessions(2)

    assert harness.exchanges[0].closed
    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)
    assert disconnected[0].reason is InvalidationReason.SEQUENCE_GAP
    assert "more than 2 resyncs" in (disconnected[0].detail or "")
    await connector.stop()


async def test_gap_with_session_recovery_restarts_the_session(harness: Harness) -> None:
    connector = await _started(harness, gap_recovery=GapRecovery.SESSION)
    harness.current.push("BTC/USDC", GOOD_BOOK, ccxt.ChecksumError("checksum mismatch"))
    await harness.wait_sessions(2)

    assert harness.exchanges[0].closed
    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.reason is InvalidationReason.SEQUENCE_GAP
    assert disconnected.detail == "BTC/USDC: ChecksumError: checksum mismatch"
    assert harness.sink.events_of(ConnectorEventKind.RESYNC) == []
    await connector.stop()


class _FlagGuard:
    """Reports a gap on BTCUSDC for the frame "gap"; raises on the frame "boom"."""

    def __init__(self, exchange: Any) -> None:
        self.exchange = exchange

    def check(self, message: object) -> tuple[str, str] | None:
        if message == "boom":
            raise RuntimeError("cannot decode")
        return ("BTCUSDC", "version gap") if message == "gap" else None


async def test_guard_gap_invalidates_at_once_and_restarts(harness: Harness) -> None:
    connector = await _started(harness, guard=_FlagGuard)
    harness.current.push("BTC/USDC", GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)

    harness.current.frame("gap")
    # Invalidated synchronously, inside the frame handler, before ccxt applies the frame.
    gaps = harness.sink.invalidations_of(InvalidationReason.SEQUENCE_GAP)
    assert [(g.symbol, g.detail) for g in gaps] == [("BTC/USDC", "BTC/USDC: version gap")]
    harness.current.push("BTC/USDC", GOOD_BOOK)  # the book ccxt built from that frame
    await harness.wait_sessions(2)

    assert len(harness.sink.updates) == 1  # the book after the gap was never forwarded
    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.reason is InvalidationReason.SEQUENCE_GAP
    assert isinstance(harness.exchanges[0], FakeExchange)
    await connector.stop()


async def test_guard_failure_restarts_the_session(harness: Harness) -> None:
    connector = await _started(harness, guard=_FlagGuard)
    harness.current.frame("boom")
    await harness.wait_sessions(2)
    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.detail == "binance: sequence check failed: RuntimeError: cannot decode"
    # Without a market id every book of the exchange is invalidated.
    gaps = harness.sink.invalidations_of(InvalidationReason.SEQUENCE_GAP)
    assert {g.symbol for g in gaps} == set(SYMBOLS)
    await connector.stop()


async def test_network_error_restarts_session_with_growing_backoff(harness: Harness) -> None:
    connector = await _started(harness)
    harness.current.push("BTC/USDC", GOOD_BOOK, ccxt.NetworkError("connection reset"))
    await harness.wait_sessions(2)
    harness.current.push("BTC/USDC", ccxt.NetworkError("connection reset again"))
    await harness.wait_sessions(3)

    assert harness.exchanges[0].closed
    assert harness.exchanges[1].closed
    # Every book of the exchange is invalidated when a session ends.
    ended = harness.sink.invalidations_of(InvalidationReason.DISCONNECTED)
    assert {i.symbol for i in ended[:2]} == set(SYMBOLS)
    # Equal-jitter exponential backoff: attempt 1 in [0.5, 1], attempt 2 in [1, 2].
    assert 0.5 <= harness.sleeps[0] <= 1.0
    assert 1.0 <= harness.sleeps[1] <= 2.0
    assert connector.health().reconnects == 2
    assert "NetworkError: connection reset again" in (connector.health().last_error or "")
    await connector.stop()


async def test_silent_book_triggers_reconnection(harness: Harness) -> None:
    connector = await _started(harness, silence_timeout_s=0.05, book_silence_timeout_s=0.05)
    harness.current.push("BTC/USDC", GOOD_BOOK)  # then nothing: the book goes silent
    await harness.wait_sessions(2)

    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.reason is InvalidationReason.STALE_STREAM
    assert "no BTC/USDC order book update within 0.05 s" in (disconnected.detail or "")
    await connector.stop()


async def test_silent_exchange_triggers_reconnection(harness: Harness) -> None:
    # Books may stay unchanged for a while, but the exchange itself must keep talking
    # (data, heartbeats, pongs): total silence ends the session.
    connector = await _started(harness, silence_timeout_s=0.05, book_silence_timeout_s=30)
    harness.current.push("BTC/USDC", GOOD_BOOK)
    harness.current.frame({"e": "depthUpdate"})
    await harness.wait_sessions(2)

    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.reason is InvalidationReason.STALE_STREAM
    assert disconnected.detail == "no message from binance within 0.05 s"
    await connector.stop()


async def test_quiet_book_with_live_exchange_is_kept(harness: Harness) -> None:
    connector = await _started(harness, silence_timeout_s=0.1, book_silence_timeout_s=30)
    harness.current.push("BTC/USDC", GOOD_BOOK)
    for _ in range(4):  # heartbeats keep the session alive although no book changes
        harness.current.frame([42, "hb"])
        await asyncio.sleep(0.05)
    assert len(harness.exchanges) == 1
    await connector.stop()


async def test_no_first_snapshot_within_initial_timeout(harness: Harness) -> None:
    connector = await _started(harness, initial_sync_timeout_s=0.05)
    await harness.wait_sessions(2)
    reason = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0].reason
    assert reason is InvalidationReason.STALE_STREAM
    await connector.stop()


async def test_crossed_book_is_never_forwarded(harness: Harness) -> None:
    connector = await _started(harness)
    crossed = ccxt_book([(101.0, 1.0)], [(100.0, 1.0)])
    harness.current.push("BTC/USDC", crossed)
    await harness.wait_sessions(2)

    assert harness.sink.updates == []
    crossed_inv = harness.sink.invalidations_of(InvalidationReason.CROSSED_BOOK)
    assert crossed_inv[0].symbol == "BTC/USDC"
    assert "best bid 101.0 >= best ask 100.0" in (crossed_inv[0].detail or "")
    assert harness.sink.events_of(ConnectorEventKind.RESYNC)[0].reason is (
        InvalidationReason.CROSSED_BOOK
    )
    await connector.stop()


async def test_transient_crossed_book_waits_for_the_next_message(harness: Harness) -> None:
    # Bitstamp documents crossed snapshots that "self-correct within the next message".
    connector = await _started(harness, crossed_book_self_corrects=True)
    crossed = ccxt_book([(101.0, 1.0)], [(100.0, 1.0)])
    harness.current.push("BTC/USDC", GOOD_BOOK, crossed, GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 2)

    assert not any(update.book.is_crossed for update in harness.sink.updates)
    assert not harness.sink.updates[1].first_after_sync  # same synchronisation
    crossed_inv = harness.sink.invalidations_of(InvalidationReason.CROSSED_BOOK)
    assert [i.symbol for i in crossed_inv] == ["BTC/USDC"]
    assert len(harness.exchanges) == 1  # no session restart
    await connector.stop()


async def test_repeated_transient_crossed_books_restart_the_session(harness: Harness) -> None:
    connector = await _started(harness, crossed_book_self_corrects=True)  # max 2 resyncs
    crossed = ccxt_book([(101.0, 1.0)], [(100.0, 1.0)])
    harness.current.push("BTC/USDC", crossed, crossed, crossed)
    await harness.wait_sessions(2)

    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.reason is InvalidationReason.CROSSED_BOOK
    await connector.stop()


async def test_malformed_book_restarts_session(harness: Harness) -> None:
    connector = await _started(harness)
    harness.current.push("BTC/USDC", {"bids": None, "asks": []})
    await harness.wait_sessions(2)
    assert harness.sink.updates == []
    assert harness.sink.invalidations_of(InvalidationReason.MALFORMED)[0].symbol == "BTC/USDC"
    await connector.stop()


async def test_markets_are_discovered_and_reported(harness: Harness) -> None:
    connector = await _started(harness)
    await wait_until(lambda: len(harness.sink.markets) == 2)
    btc = harness.sink.markets[0]
    assert (btc.exchange, btc.symbol, btc.market_id) == ("binance", "BTC/USDC", "BTCUSDC")
    assert btc.precision_mode is PrecisionMode.TICK_SIZE
    assert str(btc.price_precision) == "0.01"
    assert str(btc.min_cost_usdc) == "5.0"
    await connector.stop()


async def test_market_with_another_quote_is_rejected(harness: Harness) -> None:
    # A unified symbol must resolve to exactly that base/quote (no silent alias).
    harness.markets = {
        "BTC/USDC": MARKETS["BTC/USDC"],
        "ETH/USDC": ccxt_market("ETH/USDC", quote="USD", id="ETHUSD"),
    }
    connector = await _started(harness)
    await wait_until(
        lambda: len(harness.sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)) == 1
    )
    event = harness.sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)[0]
    assert event.symbol == "ETH/USDC"
    assert "resolves to ETH/USD (id ETHUSD)" in (event.detail or "")
    assert [m.symbol for m in harness.sink.markets] == ["BTC/USDC"]
    await connector.stop()


async def test_unavailable_symbol_is_skipped(harness: Harness) -> None:
    harness.markets = {
        "BTC/USDC": MARKETS["BTC/USDC"],
        "ETH/USDC": ccxt_market("ETH/USDC", active=False),
    }
    connector = await _started(harness)
    harness.current.push("BTC/USDC", GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)

    unavailable = harness.sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)
    assert [(e.symbol, e.reason) for e in unavailable] == [
        ("ETH/USDC", InvalidationReason.UNAVAILABLE)  # listed but inactive: unusable
    ]
    assert harness.current.watch_calls["ETH/USDC"] == 0
    await connector.stop()


async def test_unlisted_symbol_stays_not_listed_across_sessions(harness: Harness) -> None:
    harness.markets = {"BTC/USDC": MARKETS["BTC/USDC"]}
    connector = await _started(harness)
    harness.current.push("BTC/USDC", GOOD_BOOK, ccxt.NetworkError("connection reset"))
    await harness.wait_sessions(2)
    await wait_until(
        lambda: len(harness.sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)) == 2
    )
    unavailable = harness.sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)
    assert {(e.symbol, e.reason) for e in unavailable} == {
        ("ETH/USDC", InvalidationReason.NOT_LISTED)
    }
    assert "ETH/USDC is not listed on binance" in (unavailable[0].detail or "")
    # The end of a session invalidates the listed books only: the unlisted one keeps its
    # reason, so it is never reported as disconnected.
    assert [i.symbol for i in harness.sink.invalidations_of(InvalidationReason.DISCONNECTED)] == [
        "BTC/USDC"
    ]
    assert harness.exchanges[0].watch_calls["ETH/USDC"] == 0

    harness.markets = MARKETS  # listed later: watched from the next session on
    harness.current.push("BTC/USDC", ccxt.NetworkError("connection reset again"))
    await harness.wait_sessions(3)
    harness.current.push("ETH/USDC", GOOD_BOOK)
    await wait_until(lambda: harness.current.watch_calls["ETH/USDC"] >= 1)
    await connector.stop()
    stopped = harness.sink.invalidations_of(InvalidationReason.STOPPED)
    assert {i.symbol for i in stopped} == set(SYMBOLS)


async def test_skipped_symbol_is_handled_as_not_listed(harness: Harness) -> None:
    # exchanges.<id>.skip_assets (D31): listed by the exchange, not monitored there.
    connector = await _started(harness, skipped_symbols=("ETH/USDC",))
    harness.current.push("BTC/USDC", GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)

    [event] = harness.sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)
    assert (event.symbol, event.reason) == ("ETH/USDC", InvalidationReason.NOT_LISTED)
    assert "ETH/USDC is not monitored on binance (exchanges.binance.skip_assets)" in (
        event.detail or ""
    )
    assert [m.symbol for m in harness.sink.markets] == ["BTC/USDC"]
    assert harness.current.watch_calls["ETH/USDC"] == 0
    await connector.stop()


async def test_no_available_symbol_backs_off(harness: Harness) -> None:
    harness.markets = {}
    connector = await _started(harness)
    await harness.wait_sessions(2)
    disconnected = harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[0]
    assert disconnected.reason is InvalidationReason.UNAVAILABLE
    await connector.stop()


async def test_market_loading_failure_backs_off(harness: Harness) -> None:
    harness.load_errors = [ccxt.ExchangeNotAvailable("503"), ccxt.RequestTimeout("timeout")]
    connector = await _started(harness)
    await harness.wait_sessions(3)
    harness.current.push("BTC/USDC", GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)
    assert len(harness.sleeps) == 2
    assert connector.health().state is ConnectorState.CONNECTED
    await connector.stop()


async def test_healthy_session_resets_backoff(harness: Harness) -> None:
    clock = ManualClock(start_monotonic_ns=1, start_time_ns=1)
    connector = harness.connector(clock=clock)
    await connector.start()
    await harness.wait_sessions(1)
    # Two quick failures: backoff grows to attempt 2.
    harness.current.push("BTC/USDC", ccxt.NetworkError("1"))
    await harness.wait_sessions(2)
    harness.current.push("BTC/USDC", ccxt.NetworkError("2"))
    await harness.wait_sessions(3)
    # A session that delivered data for longer than healthy_session_s resets it.
    harness.current.push("BTC/USDC", GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)
    clock.advance_ms(61_000)
    harness.current.push("BTC/USDC", ccxt.NetworkError("3"))
    await harness.wait_sessions(4)

    assert 1.0 <= harness.sleeps[1] <= 2.0  # attempt 2
    assert 0.5 <= harness.sleeps[2] <= 1.0  # back to attempt 1
    await connector.stop()


async def test_raw_messages_are_forwarded_and_tracked(harness: Harness) -> None:
    clock = ManualClock(start_monotonic_ns=1_000 * MS)
    connector = harness.connector(clock=clock)
    await connector.start()
    await harness.wait_sessions(1)
    harness.current.frame({"e": "depthUpdate"})
    assert harness.sink.raw == [("binance", {"e": "depthUpdate"}, 1_000 * MS)]
    assert connector.health().last_message_mono_ns == 1_000 * MS
    await connector.stop()


async def test_frames_report_the_oldest_activity_among_connections(harness: Harness) -> None:
    # binance in ccxt opens one connection per subscription: a book may be considered
    # unchanged (rather than stale) only if every connection is still delivering frames.
    t0 = 1_000 * MS
    clock = ManualClock(start_monotonic_ns=t0)
    connector = harness.connector(clock=clock)
    await connector.start()
    await harness.wait_sessions(1)

    harness.current.frame({"e": "depthUpdate"}, connection=WS0)
    clock.advance_ms(30)
    harness.current.frame({"e": "depthUpdate"}, connection=WS1)
    clock.advance_ms(30)
    harness.current.frame({"e": "depthUpdate"}, connection=WS1)
    assert [alive for *_, alive in harness.sink.raw] == [t0, t0, t0]  # WS0 quiet since t0
    clock.advance_ms(30)
    harness.current.frame("pong", connection=WS0)
    assert harness.sink.raw[-1] == ("binance", "pong", t0 + 60 * MS)  # now WS1 is the oldest

    # A new session starts afresh: the previous session's connections no longer count.
    harness.current.push("BTC/USDC", ccxt.NetworkError("connection reset"))
    await harness.wait_sessions(2)
    clock.advance_ms(30)
    harness.current.frame("pong", connection=WS1)
    assert harness.sink.raw[-1][2] == t0 + 120 * MS
    await connector.stop()


async def test_stop_closes_session_and_invalidates_books(harness: Harness) -> None:
    connector = await _started(harness)
    harness.current.push("BTC/USDC", GOOD_BOOK)
    await wait_until(lambda: len(harness.sink.updates) == 1)
    await connector.stop()

    assert harness.current.closed
    stopped = harness.sink.invalidations_of(InvalidationReason.STOPPED)
    assert {i.symbol for i in stopped} == set(SYMBOLS)
    assert harness.sink.events_of(ConnectorEventKind.DISCONNECTED)[-1].reason is (
        InvalidationReason.STOPPED
    )
    assert connector.health().state is ConnectorState.STOPPED
    assert connector.health().last_error is None
    await connector.stop()  # idempotent


async def test_stop_during_backoff(harness: Harness) -> None:
    blocker = asyncio.Event()

    async def blocking_sleep(delay: float) -> None:
        harness.sleeps.append(delay)
        await blocker.wait()

    connector = harness.connector()
    connector._sleep = blocking_sleep
    await connector.start()
    await harness.wait_sessions(1)
    harness.current.push("BTC/USDC", ccxt.NetworkError("down"))
    await wait_until(lambda: connector.health().state is ConnectorState.BACKOFF)
    await connector.stop()
    assert connector.health().state is ConnectorState.STOPPED
    assert len(harness.exchanges) == 1


def test_connector_requires_symbols(harness: Harness) -> None:
    with pytest.raises(ValueError, match="at least one symbol"):
        CcxtConnector(
            exchange="binance",
            symbols=[],
            depth=20,
            settings=FAST_CONNECTOR_SETTINGS,
            factory=harness.factory,
            sink=harness.sink,
            clock=SystemClock(),
        )


class FakeSession:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


async def test_session_is_released_when_close_hangs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a dead network ccxt's close() waits for WebSocket closing handshakes forever: the
    HTTP session (which carries the WebSockets) is then closed directly."""
    monkeypatch.setattr(ccxt_connector, "_CLOSE_TIMEOUT_S", 0.01)
    connector = await _started(harness)
    exchange = harness.current
    session = FakeSession()
    exchange.session = session  # type: ignore[attr-defined]

    async def hang() -> None:
        await asyncio.Event().wait()

    exchange.close = hang  # type: ignore[method-assign]
    exchange.push("BTC/USDC", ccxt.NetworkError("connection reset"))
    await harness.wait_sessions(2)
    assert session.closed
    await connector.stop()
