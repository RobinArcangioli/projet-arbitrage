"""Recording format, replay driver and command line of the record/replay tools (section 6.8).

The replay of real recordings (books rebuilt, sequence gap, known scenario) is in
``tests/integration/test_replay.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ccxt
import pytest

from arbitrage.clock import ManualClock
from arbitrage.config import ConfigError, ExchangeId
from arbitrage.connectors.ccxt_connector import make_ccxt_factory
from arbitrage.connectors.exchanges import KUCOIN
from arbitrage.engine.evaluate import SizeSettings, evaluate_pair
from arbitrage.engine.types import OpportunityKey, PairEvaluation
from arbitrage.replay.backtest import SharedEvaluations, replay_config
from arbitrage.replay.ccxt_replay import ReplayClient, ReplayMixin
from arbitrage.replay.cli import duration_arg, restrict, threshold_arg
from arbitrage.replay.player import BookVerifier, Player, ReplayClock, settle
from arbitrage.replay.recorder import RecordingMixin, SessionRecorder
from arbitrage.replay.recording import (
    FORMAT_VERSION,
    Header,
    Record,
    RecordingError,
    RecordingWriter,
    book_digest,
    decode_frame,
    encode_frame,
    iter_records,
    read_header,
    write_records,
)
from arbitrage.replay.report import _speed
from tests.helpers import make_book, make_config, market_spec

D = Decimal
MS = 1_000_000
START_NS = 5_000 * MS
START_UTC_NS = 1_795_000_000_000 * MS
URL = "wss://ws.okx.com:443/ws/v5/public"


def header(**overrides: Any) -> Header:
    fields: dict[str, Any] = {
        "format": FORMAT_VERSION,
        "start_mono_ns": START_NS,
        "start_utc_ns": START_UTC_NS,
        "exchanges": ("binance", "okx"),
        "symbols": ("BTC/USDC", "ETH/USDC"),
        "depth": 20,
        "revision": "test",
        "ccxt_version": "4.5.93",
    }
    return Header(**{**fields, **overrides})


def at(ms: float) -> int:
    return START_NS + int(ms * MS)


# -- recording format -----------------------------------------------------------------


@pytest.mark.parametrize(
    "message", [{"arg": {"channel": "books"}, "data": [1]}, "pong", b"\x00\x01"]
)
def test_frames_are_recorded_as_ccxt_decoded_them(message: object) -> None:
    assert decode_frame(encode_frame(message)) == message


def test_book_digest_covers_the_levels_not_the_times() -> None:
    book = make_book([("100", "1")], [("101", "2")], received_mono_ns=1)
    assert book_digest(book) == book_digest(
        make_book([("100", "1")], [("101", "2")], received_mono_ns=2, exchange_ts_ms=7)
    )
    assert book_digest(book) != book_digest(make_book([("100", "1")], [("101", "2.1")]))
    # A level moved from one side to the other is a different book.
    assert book_digest(make_book([("100", "1"), ("99", "1")], [])) != book_digest(
        make_book([("100", "1")], [("99", "1")])
    )


def test_writer_records_kind_and_time_and_reader_returns_them_in_order(tmp_path: Path) -> None:
    clock = ManualClock(start_monotonic_ns=START_NS)
    path = tmp_path / "r.jsonl.gz"
    writer = RecordingWriter(path, clock)
    writer.write_record(header().to_record())
    writer.write("ws", x="okx", n=1, c=URL, **encode_frame({"a": 1}))
    clock.advance_ms(5)
    writer.write("book", x="okx", s="BTC/USDC", d="abc")
    writer.close()

    records = list(iter_records(path))
    assert [r["k"] for r in records] == ["header", "ws", "book"]
    assert [r["m"] for r in records[1:]] == [START_NS, START_NS + 5 * MS]
    assert writer.counts == {"header": 1, "ws": 1, "book": 1}
    assert read_header(path) == header()


def test_a_recording_cut_short_ends_at_its_last_complete_line(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl.gz"
    write_records(path, [header().to_record()] + [{"k": "ws", "m": at(i)} for i in range(50)])
    data = path.read_bytes()
    path.write_bytes(data[: len(data) - 10])  # the recorder was killed while writing

    records = list(iter_records(path))
    assert records[0]["k"] == "header"
    assert 1 <= len(records) <= 51
    assert [r["m"] for r in records[1:]] == [at(i) for i in range(len(records) - 1)]


def test_a_partial_last_line_is_dropped(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as output:
        output.write('{"k":"ws","m":1}\n{"k":"ws","m"')
    assert list(iter_records(path)) == [{"k": "ws", "m": 1}]


def test_header_is_checked(tmp_path: Path) -> None:
    with pytest.raises(RecordingError, match="not a recording"):
        Header.from_record({"k": "ws", "m": 1})
    with pytest.raises(RecordingError, match="unsupported recording format 99"):
        Header.from_record({**header().to_record(), "format": 99})
    empty = tmp_path / "empty.jsonl.gz"
    write_records(empty, [])
    with pytest.raises(RecordingError, match="is empty"):
        read_header(empty)


# -- command line ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "bps"),
    [("30", D(30)), ("0.3%", D(30)), ("0,3%", D(30)), ("12.5", D("12.5")), ("0", D(0))],
)
def test_thresholds_are_bps_or_percent(text: str, bps: Decimal) -> None:
    assert threshold_arg(text) == bps


@pytest.mark.parametrize("text", ["-1", "abc", "1%%", "nan"])
def test_invalid_thresholds_are_refused(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        threshold_arg(text)


@pytest.mark.parametrize(
    ("text", "seconds"), [("90", 90), ("10m", 600), ("1h", 3600), ("1.5m", 90)]
)
def test_durations(text: str, seconds: float) -> None:
    assert duration_arg(text) == seconds


@pytest.mark.parametrize("text", ["0", "-5", "10d", "m"])
def test_invalid_durations_are_refused(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        duration_arg(text)


def test_record_can_be_restricted_to_enabled_exchanges_and_assets() -> None:
    config = make_config(exchanges={"binance": {"enabled": True}, "okx": {"enabled": True}})
    restricted = restrict(config, ["okx"], ["btc"])
    assert [e.value for e in restricted.enabled_exchanges] == ["okx"]
    assert restricted.symbols == ["BTC/USDC"]
    with pytest.raises(ConfigError, match="bybit, DOGE"):
        restrict(config, ["bybit"], ["DOGE"])


def test_restriction_keeps_the_skipped_assets_that_remain() -> None:
    # exchanges.<id>.skip_assets (D31) names assets of the full list only.
    config = make_config(
        exchanges={"binance": {"enabled": True, "skip_assets": ["ETH", "SOL"]}},
        assets=["BTC", "ETH", "SOL"],
    )
    assert restrict(config, [], ["btc"]).skipped_symbols(ExchangeId.BINANCE) == []
    assert restrict(config, ["binance"], ["BTC", "ETH"]).skipped_symbols(ExchangeId.BINANCE) == [
        "ETH/USDC"
    ]
    replayed = replay_config(config, header(exchanges=("binance",)), [], ["BTC/USDC", "ETH/USDC"])
    assert replayed.skipped_symbols(ExchangeId.BINANCE) == ["ETH/USDC"]


def test_replay_config_follows_the_recording() -> None:
    config = make_config(
        exchanges={"binance": {"enabled": True}, "okx": {"enabled": False}},
        detection={"order_book_depth": 10},
    )
    replayed = replay_config(config, header(), ["okx"], ["ETH/USDC"])
    assert [e.value for e in replayed.enabled_exchanges] == ["okx"]
    assert replayed.symbols == ["ETH/USDC"]
    assert replayed.detection.order_book_depth == 20  # the recorded depth
    everything = replay_config(config, header(), [], [])
    assert [e.value for e in everything.enabled_exchanges] == ["binance", "okx"]
    with pytest.raises(RecordingError, match="not in the recording: bybit, SOL/USDC"):
        replay_config(config, header(), ["bybit"], ["SOL/USDC"])


def test_format_1_recordings_are_read_but_hold_no_connection_token() -> None:
    older = Header.from_record({**header().to_record(), "format": 1})
    assert older.format == 1
    assert older.can_replay("okx")
    assert not older.can_replay("kucoin")
    assert header().can_replay("kucoin")  # format 2


def test_replay_leaves_out_exchanges_whose_token_was_not_recorded() -> None:
    config = make_config()
    older = header(format=1, exchanges=("binance", "kucoin", "okx"))
    replayed = replay_config(config, older, [], [])
    assert [e.value for e in replayed.enabled_exchanges] == ["binance", "okx"]
    with pytest.raises(RecordingError, match="cannot replay kucoin from this recording"):
        replay_config(config, older, ["kucoin", "okx"], [])
    with pytest.raises(RecordingError, match="format 1 does not hold the connection token"):
        replay_config(config, header(format=1, exchanges=("kucoin",)), [], [])
    current = header(exchanges=("binance", "kucoin", "okx"))
    replayed = replay_config(config, current, [], [])
    assert [e.value for e in replayed.enabled_exchanges] == ["binance", "kucoin", "okx"]


def test_replay_leaves_excluded_exchanges_out_of_older_recordings() -> None:
    config = make_config()
    older = header(exchanges=("binance", "bitfinex", "okx"))
    replayed = replay_config(config, older, [], [])
    assert [e.value for e in replayed.enabled_exchanges] == ["binance", "okx"]
    with pytest.raises(ConfigError, match="'bitfinex' cannot be enabled"):
        replay_config(config, older, ["bitfinex"], [])


# -- shared evaluations ---------------------------------------------------------------


def test_engines_share_an_evaluation_only_for_the_same_books_and_instant() -> None:
    shared = SharedEvaluations()
    buy = make_book([("99", "10")], [("100", "10")], exchange="binance")
    sell = make_book([("101", "10")], [("102", "10")], exchange="okx")
    params: dict[str, Any] = {
        "buy_spec": market_spec("binance"),
        "sell_spec": market_spec("okx"),
        "buy_fee_rate": D("0.001"),
        "sell_fee_rate": D("0.001"),
        "sizes": SizeSettings(D(500), D(5000), D(2)),
        "now_utc_ns": START_UTC_NS,
    }
    first = shared(buy_book=buy, sell_book=sell, now_mono_ns=1, **params)
    assert first == evaluate_pair(buy_book=buy, sell_book=sell, now_mono_ns=1, **params)
    assert shared(buy_book=buy, sell_book=sell, now_mono_ns=1, **params) is first
    assert (shared.computed, shared.reused) == (1, 1)

    same_levels = make_book([("99", "10")], [("100", "10")], exchange="binance")
    shared(buy_book=same_levels, sell_book=sell, now_mono_ns=1, **params)  # another book
    shared(buy_book=buy, sell_book=sell, now_mono_ns=2, **params)  # another instant
    shared(buy_book=buy, sell_book=sell, now_mono_ns=2, **{**params, "buy_fee_rate": D("0.002")})
    assert (shared.computed, shared.reused) == (4, 1)


def test_shared_evaluations_keep_the_best_net_spread_of_each_pair() -> None:
    shared = SharedEvaluations()
    params: dict[str, Any] = {
        "buy_spec": market_spec("binance"),
        "sell_spec": market_spec("okx"),
        "buy_fee_rate": D("0.001"),
        "sell_fee_rate": D("0.001"),
        "sizes": SizeSettings(D(500), D(5000), D(2)),
        "now_utc_ns": START_UTC_NS,
    }
    buy = make_book([("99", "10")], [("100", "10")], exchange="binance")
    for instant, sell_bid in enumerate(["100.1", "100.5", "100.2"]):
        sell = make_book([(sell_bid, "10")], [("103", "10")], exchange="okx")
        shared(buy_book=buy, sell_book=sell, now_mono_ns=instant, **params)
    thin = make_book([("101", "10")], [("102", "10")], exchange="okx")
    empty = make_book([("99", "1")], [], exchange="binance")  # not evaluable: no asks
    shared(buy_book=empty, sell_book=thin, now_mono_ns=9, **params)

    (key, best), *others = shared.best_by_pair().items()
    assert others == []
    assert key == OpportunityKey("BTC/USDC", "binance", "okx")
    assert isinstance(best, PairEvaluation)
    assert best.at_mono_ns == 1  # the evaluation selling at 100.5


@pytest.mark.parametrize(
    ("speed", "text"), [(0.95, "x0.9"), (1.38, "x1.4"), (9.94, "x9.9"), (12.4, "x12")]
)
def test_replay_speed_has_one_decimal_under_ten(speed: float, text: str) -> None:
    assert _speed(speed) == text


# -- book verification ----------------------------------------------------------------


def test_live_books_must_be_found_in_order_among_the_replayed_ones() -> None:
    verifier = BookVerifier()
    verifier.register("okx", "BTC/USDC")
    for digest in "abcd":
        verifier.replayed("okx", "BTC/USDC", digest)
    verifier.live("okx", "BTC/USDC", "b")  # the live connector skipped "a"
    verifier.live("okx", "BTC/USDC", "d")
    check = verifier.books[("okx", "BTC/USDC")]
    assert (check.live, check.replayed, check.matched, check.identical) == (2, 4, 2, True)

    verifier.replayed("okx", "BTC/USDC", "e")
    verifier.live("okx", "BTC/USDC", "x")  # never rebuilt
    verifier.live("okx", "BTC/USDC", "e")  # consumed while looking for "x"
    assert (check.live, check.matched, check.identical) == (4, 2, False)
    verifier.live("bybit", "BTC/USDC", "a")  # not replayed: ignored
    assert ("bybit", "BTC/USDC") not in verifier.books


# -- replay driver --------------------------------------------------------------------


def ws(ms: float, session: int, message: object, exchange: str = "okx") -> Record:
    return {"k": "ws", "m": at(ms), "x": exchange, "n": session, "c": URL, **encode_frame(message)}


def session_record(ms: float, session: int, edge: str, reason: str | None = None) -> Record:
    record: Record = {"k": "session", "m": at(ms), "x": "okx", "n": session, "e": edge}
    if reason is not None:
        record["reason"] = reason
    return record


class FakeInstance:
    """A replayed ccxt instance with one connection, as ``ReplayMixin`` builds it."""

    def __init__(self, player: Player, exchange: str = "okx") -> None:
        feed = player.feed(exchange)
        create = feed.wrap_factory(lambda _tap: SimpleNamespace())
        self.exchange = create(lambda _message, _connection: None)
        assert feed.instance is not None
        self.source = feed.instance  # what wrap_factory set as the instance's _arb_replay
        assert vars(self.exchange)["_arb_replay"] is self.source
        self.messages: list[object] = []
        self.errors: list[Exception] = []
        self.dropped = asyncio.Event()
        self.client = ReplayClient(
            URL,
            lambda _client, message: self.messages.append(message),
            self._on_error,
            lambda _client, _code: None,
            lambda _client: None,
            {"asyncio_loop": asyncio.get_running_loop(), "verbose": False},
        )
        self.source.on_client(self.client)

    def _on_error(self, _client: object, error: Exception) -> None:
        self.errors.append(error)
        self.dropped.set()


async def test_clock_follows_the_records_and_engines_tick_every_50_ms() -> None:
    clock = ReplayClock(START_NS, START_UTC_NS)
    ticks: list[int] = []
    player = Player(header(), clock, exchanges=["okx"], tick=lambda: ticks.append(clock.time_ns()))
    event = {"k": "event", "x": "okx", "kind": "connected", "reason": None}
    stats = await player.run(
        [header().to_record(), {**event, "m": at(120)}, {**event, "m": at(260)}, {"k": "footer"}]
    )
    assert ticks == [START_UTC_NS + ms * MS for ms in (50, 100, 150, 200, 250)]
    assert clock.monotonic_ns() == at(260)
    assert clock.time_ns() == START_UTC_NS + 260 * MS
    assert (stats.records, stats.ticks) == (2, 5)
    assert stats.replayed_seconds == pytest.approx(0.26)
    assert stats.live_events == {("okx", "connected", ""): 2}


async def test_records_of_exchanges_not_replayed_are_skipped() -> None:
    player = Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=["okx"])
    instance = FakeInstance(player)
    stats = await player.run([ws(1, 1, {"a": 1}, exchange="binance"), ws(2, 1, {"b": 2})])
    assert stats.skipped == 1
    assert instance.messages == [{"b": 2}]


async def test_a_recorded_session_end_drops_the_connection_until_the_next_session() -> None:
    player = Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=["okx"])
    feed = player.feed("okx")
    instances: list[FakeInstance] = []
    slept_until: list[int] = []

    async def connector() -> None:
        instances.append(FakeInstance(player))
        await instances[0].dropped.wait()
        await feed.sleep(5.0)  # backoff; ends when the recording starts session 2
        slept_until.append(player.clock.monotonic_ns())
        instances.append(FakeInstance(player))

    task = asyncio.create_task(connector())
    await settle()
    await player.run(
        [
            ws(10, 1, {"a": 1}),
            session_record(20, 1, "end", "stale_stream"),
            ws(30, 1, {"late": 1}),  # in flight when the live connection was lost
            session_record(1000, 2, "start"),
            ws(1010, 2, {"b": 2}),
        ]
    )
    await task
    first, second = instances
    assert first.messages == [{"a": 1}]
    assert [str(e) for e in first.errors] == ["replayed end of session: stale_stream"]
    assert isinstance(first.errors[0], ccxt.NetworkError)
    assert slept_until == [at(1000)]
    assert second.source.session == 2
    assert second.messages == [{"b": 2}]
    stats = feed.stats
    assert (stats.frames, stats.dropped_between_sessions, stats.forced_session_ends) == (3, 1, 1)


async def test_the_recorders_own_stop_does_not_end_the_replayed_session() -> None:
    player = Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=["okx"])
    instance = FakeInstance(player)
    await player.run([session_record(10, 1, "end", "stopped"), ws(11, 1, {"in_flight": 1})])
    assert instance.errors == []
    assert instance.messages == [{"in_flight": 1}]
    assert player.feed("okx").stats.forced_session_ends == 0


async def test_a_restart_of_the_replay_alone_reads_the_same_recorded_session() -> None:
    """The replayed connector restarts on its own (backoff 0.5 s); the recording goes on."""
    player = Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=["okx"])
    feed = player.feed("okx")
    woke_at: list[int] = []
    instances: list[FakeInstance] = []

    async def connector() -> None:
        await feed.sleep(0.5)
        woke_at.append(player.clock.monotonic_ns())
        instances.append(FakeInstance(player))

    task = asyncio.create_task(connector())
    await settle()
    await player.run([ws(200, 1, {"lost": 1}), ws(600, 1, {"after": 1})])
    await task
    assert woke_at == [at(500)]  # on the replay clock, before the frame at 600 ms
    assert instances[0].source.session == 1
    assert instances[0].messages == [{"after": 1}]
    assert feed.stats.dropped_between_sessions == 1


async def test_rest_results_are_released_at_their_recorded_time() -> None:
    player = Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=["okx"])
    instance = FakeInstance(player)
    markets = asyncio.create_task(instance.source.markets())
    book = asyncio.create_task(instance.source.order_book("BTC/USDC"))
    failed = asyncio.create_task(instance.source.order_book("ETH/USDC"))
    await settle()
    assert [task.done() for task in (markets, book, failed)] == [False, False, False]
    base: Record = {"x": "okx", "n": 1}
    await player.run(
        [
            {**base, "k": "markets", "m": at(1), "markets": [{"symbol": "BTC/USDC"}]},
            {**base, "k": "rest", "m": at(2), "s": "BTC/USDC", "r": {"bids": [[1.0, 2.0]]}},
            {**base, "k": "rest", "m": at(3), "s": "ETH/USDC", "err": "RequestTimeout: x"},
        ]
    )
    assert markets.result() == [{"symbol": "BTC/USDC"}]
    assert book.result() == {"bids": [[1.0, 2.0]]}
    with pytest.raises(ccxt.NetworkError, match="recorded error: RequestTimeout: x"):
        failed.result()


async def test_a_paced_replay_follows_real_time() -> None:
    loop = asyncio.get_running_loop()
    player = Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=["okx"], speed=10)
    started = loop.time()
    await player.run([ws(500, 1, {"a": 1})])  # 500 ms of recording, 10 times faster
    assert loop.time() - started >= 0.045
    with pytest.raises(ValueError, match="speed"):
        Player(header(), ReplayClock(START_NS, START_UTC_NS), exchanges=[], speed=-1)


# -- connection tokens (KuCoin) -------------------------------------------------------


def token_record(ms: float, session: int, token: str | None) -> Record:
    record: Record = {"k": "token", "m": at(ms), "x": "kucoin", "n": session}
    if token is None:
        record["err"] = "RequestTimeout: x"
    else:
        record["r"] = {"code": "200000", "data": {"token": token}}
    return record


def kucoin_player() -> Player:
    return Player(
        header(exchanges=("kucoin",)), ReplayClock(START_NS, START_UTC_NS), exchanges=["kucoin"]
    )


async def test_connection_tokens_are_released_at_their_recorded_time() -> None:
    player = kucoin_player()
    instance = FakeInstance(player, "kucoin")
    first = asyncio.create_task(instance.source.token())
    await settle()
    assert not first.done()
    await player.run([token_record(5, 1, "t1")])
    assert first.result() == {"code": "200000", "data": {"token": "t1"}}
    # ccxt asks again when the token has expired: the next recorded one.
    again = asyncio.create_task(instance.source.token())
    await settle()
    assert not again.done()
    await player.run([token_record(9, 1, None)])
    with pytest.raises(ccxt.NetworkError, match="recorded error: RequestTimeout: x"):
        again.result()


async def test_an_instance_restarted_by_the_replay_alone_takes_the_latest_token() -> None:
    player = kucoin_player()
    await player.run([token_record(1, 1, "t1"), token_record(2, 1, "t2")])
    restarted = FakeInstance(player, "kucoin")
    assert (await restarted.source.token())["data"]["token"] == "t2"


async def test_each_session_gets_its_own_token() -> None:
    player = kucoin_player()
    await player.run([token_record(1, 1, "t1"), token_record(2, 2, "t2")])
    feed = player.feed("kucoin")
    assert (await feed.token(2, None))[1]["r"]["data"]["token"] == "t2"
    assert (await feed.token(1, None))[1]["r"]["data"]["token"] == "t1"


def _kucoin_with(mixin: type) -> Any:
    factory = make_ccxt_factory(
        KUCOIN.ccxt_id,
        KUCOIN.ccxt_options,
        rest_timeout_s=10,
        mixins=(mixin, *KUCOIN.ccxt_mixins),  # as build_connectors orders them
    )
    return factory(lambda *_: None)


@pytest.mark.parametrize("mixin", [RecordingMixin, ReplayMixin])
async def test_the_token_request_ccxt_makes_goes_through_the_mixins(mixin: type) -> None:
    """ccxt calls ``publicPostBulletPublic``; its ``__init__`` points that alias at the
    snake_case method of the class, which the mixins override."""
    exchange = _kucoin_with(mixin)
    try:
        assert exchange.publicPostBulletPublic.__func__ is vars(mixin)["public_post_bullet_public"]
    finally:
        await exchange.close()


async def test_the_recorder_writes_the_token_result_or_error(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl.gz"
    writer = RecordingWriter(path, ManualClock(start_monotonic_ns=7))
    exchange = _kucoin_with(RecordingMixin)
    exchange._arb_recorder = SessionRecorder(writer, "kucoin", 3, ["BTC/USDC"])
    answers: list[Any] = [{"code": "200000", "data": {"token": "t"}}, ccxt.RequestTimeout("x")]

    async def request(*_args: Any, **_kwargs: Any) -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    exchange.request = request  # the HTTP layer of ccxt's implicit API methods
    try:
        assert await exchange.publicPostBulletPublic({}) == {
            "code": "200000",
            "data": {"token": "t"},
        }
        with pytest.raises(ccxt.RequestTimeout):
            await exchange.publicPostBulletPublic({})
    finally:
        await exchange.close()
        writer.close()
    assert list(iter_records(path)) == [
        {
            "k": "token",
            "m": 7,
            "x": "kucoin",
            "n": 3,
            "r": {"code": "200000", "data": {"token": "t"}},
        },
        {"k": "token", "m": 7, "x": "kucoin", "n": 3, "err": "RequestTimeout: x"},
    ]
