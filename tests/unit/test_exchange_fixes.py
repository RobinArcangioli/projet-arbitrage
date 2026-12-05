"""Bitstamp, Kraken, Coinbase, WhiteBIT, Bullish and Gate EU: ccxt fixes and stream guards,
on messages shaped as in each exchange's documentation (sources in connectors/exchanges.py)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import ccxt
import pytest

from arbitrage.connectors.ccxt_connector import make_ccxt_factory
from arbitrage.connectors.convert import book_from_ccxt
from arbitrage.connectors.exchanges import (
    BITSTAMP,
    BULLISH,
    COINBASE,
    GATEEU,
    KRAKEN,
    WHITEBIT,
    GapRecovery,
)
from arbitrage.connectors.fixes import (
    COINBASE_SUBSCRIBE_INTERVAL_S,
    GATEEU_BOOK_CHANNEL,
    WHITEBIT_DEPTH,
    WHITEBIT_WS_URL,
    kraken_book_checksum,
    kraken_checksum_digits,
)
from arbitrage.connectors.guards import CoinbaseSequenceGuard, WhiteBitDepthGuard
from arbitrage.models import OrderBook


class _Client:
    """Stands for a ccxt WebSocket client: records resolutions and rejections."""

    url = "wss://example.invalid/ws"

    def __init__(self) -> None:
        self.subscriptions: dict[str, Any] = {}
        self.resolved: list[tuple[str, Any]] = []
        self.rejected: list[tuple[str | None, Any]] = []

    def resolve(self, result: Any, message_hash: str) -> None:
        self.resolved.append((message_hash, result))

    def reject(self, error: Any, message_hash: str | None = None) -> None:
        self.rejected.append((message_hash, error))


def _tapped(profile: Any) -> Any:
    factory = make_ccxt_factory(
        profile.ccxt_id, profile.ccxt_options, rest_timeout_s=10, mixins=profile.ccxt_mixins
    )
    exchange: Any = factory(lambda *_: None)
    exchange.timeout_on_exit = 0  # no network: nothing to wait for on close
    return exchange


def _market(symbol: str, market_id: str, **info: Any) -> dict[str, Any]:
    base, quote = symbol.split("/")
    return {
        "id": market_id,
        "symbol": symbol,
        "base": base,
        "quote": quote,
        "baseId": base,
        "quoteId": quote,
        "type": "spot",
        "spot": True,
        "active": True,
        "precision": {"price": 0.01, "amount": 1e-08},
        "limits": {},
        "info": info,
    }


def _book(raw: Any, symbol: str) -> OrderBook:
    return book_from_ccxt(
        raw, exchange="x", symbol=symbol, depth=200, received_mono_ns=0, received_utc_ns=0
    )


def _levels(side: Any) -> list[tuple[Decimal, Decimal]]:
    return [(level.price, level.amount) for level in side]


# -- Bitstamp ------------------------------------------------------------------------------


def _bitstamp_book(bids: list[list[str]], asks: list[list[str]], micro: int) -> Any:
    # "JSON example — order_book_btcusd" (https://www.bitstamp.net/websocket/v2/).
    return {
        "event": "data",
        "channel": "order_book_btcusdc",
        "data": {
            "bids": bids,
            "asks": asks,
            "timestamp": str(micro // 1_000_000),
            "microtimestamp": str(micro),
        },
    }


async def test_bitstamp_order_book_messages_replace_the_whole_book() -> None:
    exchange = _tapped(BITSTAMP)
    try:
        exchange.set_markets([_market("BTC/USDC", "btcusdc")])
        client = _Client()
        exchange.handle_message(
            client,
            {"event": "bts:subscription_succeeded", "channel": "order_book_btcusdc", "data": {}},
        )
        exchange.handle_message(
            client,
            _bitstamp_book(
                [["61200.00", "1.25000000"], ["61195.50", "0.50000000"]],
                [["61205.00", "0.80000000"], ["61210.00", "2.00000000"]],
                1712100000000000,
            ),
        )
        exchange.handle_message(
            client,
            _bitstamp_book([["61201.00", "0.1"]], [["61204.00", "0.2"]], 1712100000250123),
        )
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook:BTC/USDC"
        book = _book(raw, "BTC/USDC")
        # Levels absent from the latest message are gone: each message is the whole book.
        assert _levels(book.bids) == [(Decimal("61201.00"), Decimal("0.1"))]
        assert _levels(book.asks) == [(Decimal("61204.00"), Decimal("0.2"))]
        assert book.exchange_ts_ms == 1712100000250  # microtimestamp, for D18
        assert book.sequence == 1712100000250123
        assert client.rejected == []
    finally:
        await exchange.close()


async def test_bitstamp_request_reconnect_fails_every_watch() -> None:
    exchange = _tapped(BITSTAMP)
    try:
        client = _Client()
        exchange.handle_message(
            client, {"event": "bts:request_reconnect", "channel": "", "data": None}
        )
        [(message_hash, error)] = client.rejected
        assert message_hash is None  # every pending watch
        assert isinstance(error, ccxt.NetworkError)
    finally:
        await exchange.close()


def test_bitstamp_crossed_books_are_transient() -> None:
    assert BITSTAMP.crossed_book_self_corrects
    assert not KRAKEN.crossed_book_self_corrects


# -- Kraken --------------------------------------------------------------------------------

# Example of https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2 (BTC/USD).
_KRAKEN_BIDS = [
    (45283.5, 0.10000000),
    (45283.4, 1.54582015),
    (45282.1, 0.10000000),
    (45281.0, 0.10000000),
    (45280.3, 1.54592586),
    (45279.0, 0.07990000),
    (45277.6, 0.03310103),
    (45277.5, 0.30000000),
    (45277.3, 1.54602737),
    (45276.6, 0.15445238),
]
_KRAKEN_ASKS = [
    (45285.2, 0.00100000),
    (45286.4, 1.54571953),
    (45286.6, 1.54571109),
    (45289.6, 1.54560911),
    (45290.2, 0.15890660),
    (45291.8, 1.54553491),
    (45294.7, 0.04454749),
    (45296.1, 0.35380000),
    (45297.5, 0.09945542),
    (45299.5, 0.18772827),
]
_KRAKEN_CHECKSUM = 3310070434


def test_kraken_checksum_of_the_documented_example() -> None:
    assert kraken_checksum_digits(45285.2, 1) == "452852"
    assert kraken_checksum_digits(0.001, 8) == "100000"  # 0.00100000: zeros restored
    assert kraken_checksum_digits(45281.0, 1) == "452810"
    checksum = kraken_book_checksum(_KRAKEN_ASKS, _KRAKEN_BIDS, price_decimals=1, qty_decimals=8)
    assert checksum == _KRAKEN_CHECKSUM


@pytest.mark.parametrize(
    ("value", "decimals"),
    [
        (398.7, 5),
        (0.1, 8),
        (12345678.0, 8),
        (5, 2),
        (0.0, 8),
        (1e-05, 8),  # exponent notation: exact Decimal path
        (1.5e-07, 8),
        (1e16, 0),
        (0.123456789, 8),  # more decimals than the pair's: rounded as before
        (2.675, 2),
    ],
)
def test_kraken_checksum_digits_fast_path_matches_decimal(value: float, decimals: int) -> None:
    expected = format(Decimal(repr(value)), f".{decimals}f").replace(".", "").lstrip("0")
    assert kraken_checksum_digits(value, decimals) == expected


def _kraken(kind: str, asks: Any, bids: Any, checksum: int, timestamp: str) -> Any:
    return {
        "channel": "book",
        "type": kind,
        "data": [
            {
                "symbol": "BTC/USD",
                "bids": [{"price": p, "qty": q} for p, q in bids],
                "asks": [{"price": p, "qty": q} for p, q in asks],
                "checksum": checksum,
                "timestamp": timestamp,
            }
        ],
    }


async def test_kraken_snapshot_is_dated_and_checked() -> None:
    exchange = _tapped(KRAKEN)
    try:
        exchange.set_markets([_market("BTC/USD", "XXBTZUSD", pair_decimals=1, lot_decimals=8)])
        client = _Client()
        client.subscriptions["orderbook@BTC/USD"] = {"limit": 25}
        exchange.handle_message(
            client,
            _kraken(
                "snapshot",
                _KRAKEN_ASKS,
                _KRAKEN_BIDS,
                _KRAKEN_CHECKSUM,
                "2023-10-06T17:35:55.440295Z",
            ),
        )
        assert client.rejected == []
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook@BTC/USD"
        book = _book(raw, "BTC/USD")
        assert book.exchange_ts_ms == 1696613755440  # ccxt left the snapshot undated
        assert book.bids[0].price == Decimal("45283.5")
        assert len(book.asks) == 10
    finally:
        await exchange.close()


async def test_kraken_checksum_mismatch_fails_the_watch() -> None:
    exchange = _tapped(KRAKEN)
    try:
        exchange.set_markets([_market("BTC/USD", "XXBTZUSD", pair_decimals=1, lot_decimals=8)])
        client = _Client()
        client.subscriptions["orderbook@BTC/USD"] = {"limit": 25}
        exchange.handle_message(
            client,
            _kraken(
                "snapshot", _KRAKEN_ASKS, _KRAKEN_BIDS, _KRAKEN_CHECKSUM, "2023-10-06T17:35:55Z"
            ),
        )
        # An update whose checksum does not match the book after it is applied.
        exchange.handle_message(
            client, _kraken("update", [(45285.2, 0.5)], [], 12345, "2023-10-06T17:35:56Z")
        )
        [(message_hash, error)] = client.rejected
        assert message_hash == "orderbook@BTC/USD"
        assert isinstance(error, ccxt.ChecksumError)
        assert "orderbook@BTC/USD" not in client.subscriptions
        assert "BTC/USD" not in exchange.orderbooks
        assert KRAKEN.gap_recovery is GapRecovery.SESSION  # the subscription stays open
    finally:
        await exchange.close()


async def test_kraken_book_is_truncated_to_the_subscribed_depth() -> None:
    exchange = _tapped(KRAKEN)
    try:
        # No decimals in the market info: the checksum is not verified in this test.
        exchange.set_markets([_market("BTC/USD", "XXBTZUSD")])
        client = _Client()
        client.subscriptions["orderbook@BTC/USD"] = {"limit": 10}
        exchange.handle_message(
            client, _kraken("snapshot", _KRAKEN_ASKS, _KRAKEN_BIDS, 0, "2023-10-06T17:35:55Z")
        )
        # A better ask enters: the worst one leaves the subscribed depth with no "qty": 0.
        exchange.handle_message(
            client, _kraken("update", [(45285.0, 1.0)], [], 0, "2023-10-06T17:35:56Z")
        )
        book = _book(client.resolved[-1][1], "BTC/USD")
        assert len(book.asks) == 10
        assert book.asks[0].price == Decimal("45285.0")
        assert book.asks[-1].price == Decimal("45297.5")  # 45299.5 truncated
    finally:
        await exchange.close()


# -- Coinbase ------------------------------------------------------------------------------


def _l2(kind: str, updates: list[tuple[str, str, str, str]], sent: str, sequence: int) -> Any:
    # Level 2 message of https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/websocket/level2
    return {
        "channel": "l2_data",
        "client_id": "",
        "timestamp": sent,
        "sequence_num": sequence,
        "events": [
            {
                "type": kind,
                "product_id": "BTC-USD",  # the data of BTC-USDC is the BTC-USD book
                "updates": [
                    {"side": side, "event_time": time, "price_level": price, "new_quantity": qty}
                    for side, time, price, qty in updates
                ],
            }
        ],
    }


async def test_coinbase_updates_are_dated_by_the_trading_engine() -> None:
    exchange = _tapped(COINBASE)
    try:
        exchange.set_markets([_market("BTC/USD", "BTC-USD"), _market("BTC/USDC", "BTC-USDC")])
        client = _Client()
        epoch = "1970-01-01T00:00:00Z"
        exchange.handle_message(
            client,
            _l2(
                "snapshot",
                [("bid", epoch, "21921.74", "0.06"), ("offer", epoch, "21922.10", "0.5")],
                "2023-02-09T20:32:50.714964855Z",
                1,
            ),
        )
        snapshot_hashes = [h for h, _ in client.resolved]
        assert snapshot_hashes == ["level2::BTC/USD", "level2::BTC/USDC"]
        snapshot = _book(client.resolved[-1][1], "BTC/USDC")
        assert snapshot.exchange_ts_ms == 1675974770714  # send time: no engine time
        exchange.handle_message(
            client,
            _l2(
                "update",
                [
                    ("bid", "2023-02-09T20:32:50.100Z", "21921.74", "0"),
                    ("offer", "2023-02-09T20:32:50.300Z", "21922.00", "1.5"),
                ],
                "2023-02-09T20:32:51.000Z",
                2,
            ),
        )
        book = _book(client.resolved[-1][1], "BTC/USDC")
        assert book.exchange_ts_ms == 1675974770300  # the latest event_time, not the send time
        assert book.bids == ()
        assert _levels(book.asks) == [
            (Decimal("21922.0"), Decimal("1.5")),
            (Decimal("21922.1"), Decimal("0.5")),
        ]
    finally:
        await exchange.close()


async def test_coinbase_usd_events_resolve_usdc_without_the_usd_market() -> None:
    # A replay knows the watched markets only (BTC/USDC), not BTC/USD.
    exchange = _tapped(COINBASE)
    try:
        exchange.set_markets([_market("BTC/USDC", "BTC-USDC")])
        client = _Client()
        bids = [("bid", "1970-01-01T00:00:00Z", "21921.74", "0.06")]
        exchange.handle_message(client, _l2("snapshot", bids, "2023-02-09T20:32:50Z", 1))
        assert [h for h, _ in client.resolved] == ["level2::BTC/USD", "level2::BTC/USDC"]
    finally:
        await exchange.close()


async def test_coinbase_heartbeats_end_their_subscription_watch() -> None:
    exchange = _tapped(COINBASE)
    try:
        client = _Client()
        message = {"channel": "heartbeats", "sequence_num": 3, "events": []}
        exchange.handle_message(client, message)
        assert client.resolved == [("heartbeats", message)]
    finally:
        await exchange.close()


async def test_coinbase_subscriptions_are_paced() -> None:
    exchange = _tapped(COINBASE)
    try:
        loop = asyncio.get_running_loop()
        start = loop.time()
        await asyncio.gather(*(exchange._arb_pace_subscription() for _ in range(3)))
        assert loop.time() - start >= 2 * COINBASE_SUBSCRIBE_INTERVAL_S * 0.99
        # At most 4 a second: half the documented 8 messages a second per IP.
        assert 1 / COINBASE_SUBSCRIBE_INTERVAL_S <= 4
    finally:
        await exchange.close()


def test_coinbase_sequence_guard() -> None:
    guard = CoinbaseSequenceGuard(None)
    assert guard.check({"channel": "subscriptions", "sequence_num": 0}) is None
    assert guard.check({"channel": "l2_data", "sequence_num": 1}) is None
    assert guard.check({"channel": "heartbeats", "sequence_num": 2}) is None
    assert guard.check(b"binary") is None
    assert guard.check({"type": "error"}) is None  # no sequence number
    assert guard.check({"channel": "l2_data", "sequence_num": 4}) == (
        "",
        "sequence_num 4 after 2",
    )
    assert guard.check({"channel": "l2_data", "sequence_num": 5}) is None
    assert guard.check({"channel": "l2_data", "sequence_num": 5}) == (
        "",
        "sequence_num 5 after 5",
    )


# -- WhiteBIT ------------------------------------------------------------------------------


def _depth(
    snapshot: bool,
    asks: list[list[str]],
    bids: list[list[str]],
    update_id: int,
    past: int | None = None,
) -> Any:
    # depth_update of https://docs.whitebit.com/websocket/market-streams/depth
    data: dict[str, Any] = {
        "timestamp": 1708679568.940867,
        "update_id": update_id,
        "asks": asks,
        "bids": bids,
        "event_time": 1708679568.95,
    }
    if past is not None:
        data["past_update_id"] = past
    return {"method": "depth_update", "params": [snapshot, data, "BTC_USDC"], "id": None}


async def test_whitebit_uses_the_current_endpoint() -> None:
    exchange = _tapped(WHITEBIT)
    try:
        assert exchange.urls["api"]["ws"] == WHITEBIT_WS_URL == "wss://wss.whitebit.com/ws"
        assert WHITEBIT.watch_limit == WHITEBIT_DEPTH
    finally:
        await exchange.close()


async def test_whitebit_book_is_truncated_after_every_update() -> None:
    exchange = _tapped(WHITEBIT)
    try:
        exchange.set_markets([_market("BTC/USDC", "BTC_USDC")])
        client = _Client()
        asks = [[str(21000 + i), "1"] for i in range(WHITEBIT_DEPTH)]
        exchange.handle_message(client, _depth(True, asks, [["20999", "1"]], 100))
        exchange.handle_message(client, _depth(False, [["20999.5", "2"]], [], 101, past=100))
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook:BTC/USDC"
        book = _book(raw, "BTC/USDC")
        assert len(book.asks) == WHITEBIT_DEPTH  # the worst ask left the subscribed depth
        assert book.asks[0].price == Decimal("20999.5")
        assert book.asks[-1].price == Decimal(21000 + WHITEBIT_DEPTH - 2)
        assert book.exchange_ts_ms == 1708679568940  # "Timestamp from matchengine"
        assert book.sequence == 101
        # A keepalive snapshot replaces the book.
        exchange.handle_message(client, _depth(True, [["21500", "3"]], [["21400", "4"]], 180))
        book = _book(client.resolved[-1][1], "BTC/USDC")
        assert _levels(book.asks) == [(Decimal("21500"), Decimal("3"))]
        assert _levels(book.bids) == [(Decimal("21400"), Decimal("4"))]
    finally:
        await exchange.close()


def test_whitebit_depth_guard() -> None:
    guard = WhiteBitDepthGuard(None)
    assert guard.check({"id": 1, "result": {"status": "success"}}) is None
    assert guard.check(_depth(True, [], [], 100)) is None
    assert guard.check(_depth(False, [], [], 101, past=100)) is None
    assert guard.check(_depth(False, [], [], 103, past=102)) == (
        "BTC_USDC",
        "past_update_id 102 after update_id 101",
    )
    # A keepalive snapshot may skip ids: not a gap, and it resets the stored id.
    assert guard.check(_depth(True, [], [], 250)) is None
    assert guard.check(_depth(False, [], [], 251, past=250)) is None


@pytest.mark.parametrize(
    ("message", "detail"),
    [
        (_depth(False, [], [], 101, past=100), "depth update before the first snapshot"),
        (
            {"method": "depth_update", "params": [False, {"asks": []}, "BTC_USDC"]},
            "depth_update without update_id",
        ),
        ({"method": "depth_update", "params": "oops"}, "depth_update without"),
    ],
)
def test_whitebit_depth_guard_reports_broken_streams(message: Any, detail: str) -> None:
    gap = WhiteBitDepthGuard(None).check(message)
    assert gap is not None
    assert gap[1].startswith(detail)


# -- Bullish -------------------------------------------------------------------------------


def _bullish_l2(bids: list[str], asks: list[str], low: int, high: int, created: int) -> Any:
    # "Snapshot/Update for L2" of
    # https://docs.exchange.bullish.com/websocket/public/market-data/orderbook
    return {
        "type": "snapshot",
        "dataType": "V1TALevel2",
        "data": {
            "symbol": "BTCUSDC",
            "bids": bids,
            "asks": asks,
            "sequenceNumberRange": [low, high],
            "datetime": "2024-06-29T06:29:50.500Z",
            "timestamp": str(created),
            "publishedAtTimestamp": str(created + 40),
        },
    }


async def test_bullish_l2_messages_replace_the_whole_book() -> None:
    # No fix: ccxt 4.5.93 (pro/bullish.py, handle_order_book) is used as it is.
    assert BULLISH.ccxt_mixins == ()
    exchange = _tapped(BULLISH)
    try:
        exchange.set_markets([_market("BTC/USDC", "BTCUSDC")])
        client = _Client()
        exchange.handle_message(
            client,
            _bullish_l2(
                ["5199.5000", "61.95995262", "5199.4000", "20.92470365"],
                ["5199.6000", "96.59626782", "5199.7000", "0.92465082"],
                1370055970,
                1370055970,
                1719642590000,
            ),
        )
        exchange.handle_message(
            client,
            _bullish_l2(
                ["5199.4000", "1.5"], ["5199.8000", "2"], 1370055971, 1370055975, 1719642590500
            ),
        )
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook::BTC/USDC"
        book = _book(raw, "BTC/USDC")
        assert _levels(book.bids) == [(Decimal("5199.4000"), Decimal("1.5"))]
        assert _levels(book.asks) == [(Decimal("5199.8000"), Decimal("2"))]
        # "the epoch millisecond time the datum was created by the exchange", not the
        # publication time: the delayed-stream check (D18) sees the network delay too.
        assert book.exchange_ts_ms == 1719642590500
        assert book.sequence == 1370055975
    finally:
        await exchange.close()


# -- Gate EU -------------------------------------------------------------------------------


def _gate_book(bids: list[list[str]], asks: list[list[str]], update_id: int, t: int) -> Any:
    # spot.order_book "Notification example" of
    # https://www.gate.com/en-eu/docs/developers/apiv4/ws/en/
    return {
        "time": t // 1000,
        "time_ms": t + 80,
        "channel": GATEEU_BOOK_CHANNEL,
        "event": "update",
        "result": {"t": t, "lastUpdateId": update_id, "s": "BTC_USDC", "bids": bids, "asks": asks},
    }


async def test_gateeu_subscribes_to_the_whole_book_channel() -> None:
    exchange = _tapped(GATEEU)
    try:
        exchange.set_markets([_market("BTC/USDC", "BTC_USDC")])
        sent: list[tuple[str, str, Any]] = []

        async def watch(url: str, message_hash: str, message: Any, *_args: Any) -> Any:
            sent.append((url, message_hash, message))
            return exchange.order_book({})

        exchange.watch = watch
        await exchange.watch_order_book("BTC/USDC")
        [(url, message_hash, message)] = sent
        assert url == "wss://api.gateeu.com/ws/v4/"  # "Base URLs" of the EU documentation
        assert message_hash == "orderbook:BTC/USDC"
        assert message["channel"] == "spot.order_book"
        assert message["event"] == "subscribe"
        assert message["payload"] == ["BTC_USDC", "20", "100ms"]
        assert isinstance(message["time"], int)  # seconds, within 60 s of the server's
        assert exchange.urls["api"]["public"]["spot"] == "https://api.gateeu.com/api/v4"
    finally:
        await exchange.close()


async def test_gateeu_messages_replace_the_whole_book() -> None:
    exchange = _tapped(GATEEU)
    try:
        exchange.set_markets([_market("BTC/USDC", "BTC_USDC")])
        client = _Client()
        exchange.handle_message(
            client,
            {
                "time": 1606295412,
                "channel": GATEEU_BOOK_CHANNEL,
                "event": "subscribe",
                "payload": ["BTC_USDC", "20", "100ms"],
                "error": None,
                "result": {"status": "success"},
            },
        )
        exchange.handle_message(
            client,
            _gate_book(
                [["19079.55", "0.0195"], ["19079.07", "0.7341"]],
                [["19080.24", "0.1"], ["19080.25", "0.05"]],
                48791820,
                1606295412123,
            ),
        )
        exchange.handle_message(
            client, _gate_book([["19079.10", "1"]], [["19080.00", "2"]], 48791900, 1606295412400)
        )
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook:BTC/USDC"
        book = _book(raw, "BTC/USDC")
        assert _levels(book.bids) == [(Decimal("19079.10"), Decimal("1"))]
        assert _levels(book.asks) == [(Decimal("19080.00"), Decimal("2"))]
        assert book.exchange_ts_ms == 1606295412400  # t, "Order book update time"
        assert book.sequence == 48791900  # lastUpdateId
        assert client.rejected == []
    finally:
        await exchange.close()
