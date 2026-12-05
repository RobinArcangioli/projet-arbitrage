"""Exchange-specific behaviour, checked offline against the pinned ccxt version with
messages in the format of each exchange's official documentation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import ccxt.pro
import pytest
from ccxt.protobuf.mexc import PushDataV3ApiWrapper_pb2

from arbitrage.config import ExchangeId
from arbitrage.connectors.ccxt_connector import make_ccxt_factory
from arbitrage.connectors.convert import book_from_ccxt
from arbitrage.connectors.exchanges import (
    BINANCE,
    KUCOIN,
    MEXC,
    PHEMEX,
    PROFILES,
    GapRecovery,
)
from arbitrage.connectors.fixes import MEXC_SNAPSHOT_LIMIT, MexcSpotFixes
from arbitrage.connectors.guards import MexcDepthVersionGuard


class _Client:
    """Stands for a ccxt WebSocket client: records resolved futures."""

    url = "wss://example.invalid/ws"

    def __init__(self) -> None:
        self.subscriptions: dict[str, Any] = {}
        self.futures: dict[str, Any] = {}
        self.resolved: list[tuple[str, Any]] = []

    def resolve(self, result: Any, message_hash: str) -> None:
        self.resolved.append((message_hash, result))

    def reject(self, error: Any, message_hash: str | None = None) -> None:
        raise AssertionError(f"unexpected rejection: {error}")


def _tapped(profile: Any) -> Any:
    factory = make_ccxt_factory(
        profile.ccxt_id, profile.ccxt_options, rest_timeout_s=10, mixins=profile.ccxt_mixins
    )
    return factory(lambda *_: None)


# -- profiles --------------------------------------------------------------------------


def test_every_exchange_has_a_profile() -> None:
    assert set(PROFILES) == set(ExchangeId)


@pytest.mark.parametrize("profile", list(PROFILES.values()), ids=lambda p: p.ccxt_id)
async def test_profile_builds_a_public_spot_instance(profile: Any) -> None:
    exchange = _tapped(profile)
    try:
        assert exchange.id == profile.ccxt_id
        assert not exchange.apiKey
        assert not exchange.secret
        for key, value in profile.ccxt_options.items():
            if isinstance(value, dict):
                assert value.items() <= exchange.options[key].items()
            else:
                assert exchange.options[key] == value
        assert all(isinstance(exchange, mixin) for mixin in profile.ccxt_mixins)
        assert profile.docs
        assert all(url.startswith("https://") for url in profile.docs)
    finally:
        await exchange.close()


def test_book_level_recovery_only_where_ccxt_resubscribes() -> None:
    # Verified in ccxt's code: binance re-snapshots on the next watch, okx unsubscribes and
    # re-subscribes. Elsewhere a gap restarts the session.
    book_level = {p.exchange for p in PROFILES.values() if p.gap_recovery is GapRecovery.BOOK}
    assert book_level == {ExchangeId.BINANCE, ExchangeId.OKX}


async def test_binance_watches_every_symbol_on_one_connection() -> None:
    # A quiet book needs a live connection shared with busy books to stay usable (D11).
    exchange = _tapped(BINANCE)
    try:
        assets = ("BTC", "ETH", "SOL", "XRP", "BNB", "TRX", "LINK", "TAO", "SUI", "NEAR")
        streams = {exchange.stream("spot", f"multipleOrderbook::{a}/USDC", 1) for a in assets}
        assert streams == {"0"}
        # Subscriptions are throttled: cost 5 on a 50 ms token bucket, 4 messages a
        # second, below the 5 a second Binance allows per connection.
        assert exchange.enableRateLimit
        assert (exchange.options["ws"]["cost"], exchange.rateLimit) == (5, 50)
    finally:
        await exchange.close()


# -- Phemex: scaled integers -------------------------------------------------------------

_PHEMEX_BTC = {
    "id": "sBTCUSDC",
    "symbol": "BTC/USDC",
    "base": "BTC",
    "quote": "USDC",
    "baseId": "BTC",
    "quoteId": "USDC",
    "type": "spot",
    "spot": True,
    "swap": False,
    "settle": None,
    "active": True,
    "priceScale": 8,  # GET /public/products: "priceScale of sBTCUSDC ... i.e. 1e8"
    "valueScale": 8,
    "precision": {"price": 0.01, "amount": 1e-06},
    "limits": {},
}


async def test_phemex_scaled_integers_are_converted_exactly() -> None:
    exchange = _tapped(PHEMEX)
    try:
        exchange.set_markets([_PHEMEX_BTC])
        client = _Client()
        # Spot orderbook message as documented: book rows are [priceEp, qty] integers,
        # timestamp in nanoseconds.
        exchange.handle_order_book(
            client,
            {
                "book": {
                    "asks": [[8762500000000, 120000], [8763000000000, 250000000]],
                    "bids": [[8761200000000, 50000]],
                },
                "depth": 30,
                "sequence": 677996311,
                "symbol": "sBTCUSDC",
                "timestamp": 1590000000123456789,
                "type": "snapshot",
            },
        )
        exchange.handle_order_book(
            client,
            {
                "book": {"asks": [[8762500000000, 0]], "bids": []},  # qty 0 deletes
                "depth": 30,
                "sequence": 677996941,
                "symbol": "sBTCUSDC",
                "timestamp": 1590000000223456789,
                "type": "incremental",
            },
        )
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook:BTC/USDC"
        book = book_from_ccxt(
            raw,
            exchange="phemex",
            symbol="BTC/USDC",
            depth=20,
            received_mono_ns=0,
            received_utc_ns=0,
        )
        assert [(lvl.price, lvl.amount) for lvl in book.bids] == [
            (Decimal("87612.0"), Decimal("0.0005"))
        ]
        assert [(lvl.price, lvl.amount) for lvl in book.asks] == [
            (Decimal("87630.0"), Decimal("2.5"))
        ]
        assert book.exchange_ts_ms == 1590000000223
        assert book.sequence == 677996941
    finally:
        await exchange.close()


# -- KuCoin: complete top-50 books, heartbeat -------------------------------------------

_KUCOIN_BTC = {
    "id": "BTC-USDC",
    "symbol": "BTC/USDC",
    "base": "BTC",
    "quote": "USDC",
    "baseId": "BTC",
    "quoteId": "USDC",
    "type": "spot",
    "spot": True,
    "swap": False,
    "settle": None,
    "active": True,
    "precision": {"price": 0.1, "amount": 1e-08},
    "limits": {},
}


def _kucoin_depth50(asks: list[list[str]], bids: list[list[str]], timestamp: int) -> Any:
    # "Orderbook - Level 50" message as documented (https://www.kucoin.com/docs-new/3470070w0).
    return {
        "topic": "/spotMarket/level2Depth50:BTC-USDC",
        "type": "message",
        "subject": "level2",
        "data": {"asks": asks, "bids": bids, "timestamp": timestamp},
    }


async def test_kucoin_level50_pushes_replace_the_whole_book() -> None:
    exchange = _tapped(KUCOIN)
    try:
        exchange.set_markets([_KUCOIN_BTC])
        client = _Client()
        exchange.handle_order_book(
            client,
            _kucoin_depth50(
                [["95964.3", "0.08168874"], ["95967.9", "0.00985094"]],
                [["95964.2", "1.35483359"], ["95964.1", "0.01117492"]],
                1733124805073,
            ),
        )
        # The next push no longer lists 95967.9 and 95964.1: they are no longer in the book.
        exchange.handle_order_book(
            client, _kucoin_depth50([["95964.4", "0.5"]], [["95964.2", "1.2"]], 1733124805173)
        )
        message_hash, raw = client.resolved[-1]
        assert message_hash == "orderbook:BTC/USDC"
        book = book_from_ccxt(
            raw,
            exchange="kucoin",
            symbol="BTC/USDC",
            depth=20,
            received_mono_ns=0,
            received_utc_ns=0,
        )
        assert [(lvl.price, lvl.amount) for lvl in book.asks] == [
            (Decimal("95964.4"), Decimal("0.5"))
        ]
        assert [(lvl.price, lvl.amount) for lvl in book.bids] == [
            (Decimal("95964.2"), Decimal("1.2"))
        ]
        assert book.exchange_ts_ms == 1733124805173  # required by the lag check (D18)
    finally:
        await exchange.close()


async def test_kucoin_subscribes_to_level50_and_pings_twice_per_interval() -> None:
    exchange = _tapped(KUCOIN)
    try:

        async def bullet_public(params: Any) -> Any:
            # "Get Public Token - Classic Spot/Margin" response as documented.
            return {
                "code": "200000",
                "data": {
                    "token": "test-token",
                    "instanceServers": [
                        {
                            "endpoint": "wss://ws-api-spot.kucoin.com/",
                            "encrypt": True,
                            "protocol": "websocket",
                            "pingInterval": 18000,
                            "pingTimeout": 10000,
                        }
                    ],
                },
            }

        exchange.publicPostBulletPublic = bullet_public
        exchange.open()  # binds ccxt to the running event loop, as load_markets would
        url = await exchange.negotiate(False)
        assert url.startswith("wss://ws-api-spot.kucoin.com/?token=test-token")
        assert exchange.client(url).keepAlive == 9000  # 18000 ms halved
        assert exchange.options["watchOrderBook"]["spotMethod"] == "/spotMarket/level2Depth50"
        assert KUCOIN.watch_limit == 50
    finally:
        await exchange.close()


# -- Bitfinex: currency alias ------------------------------------------------------------


async def test_bitfinex_udc_is_usdc() -> None:
    exchange = ccxt.pro.bitfinex()
    try:
        # tBTCUDC is BTC/USDC: Bitfinex names USD Coin "UDC" ("USDc" in
        # https://api-pub.bitfinex.com/v2/conf/pub:map:currency:label, checked 2026-12-04).
        assert exchange.safe_currency_code("UDC") == "USDC"
    finally:
        await exchange.close()


# -- MEXC: protobuf version guard --------------------------------------------------------


def _mexc_depth(from_version: int | None, to_version: int | None, symbol: str = "BTCUSDC") -> bytes:
    push = PushDataV3ApiWrapper_pb2.PushDataV3ApiWrapper(
        channel=f"spot@public.aggre.depth.v3.api.pb@100ms@{symbol}",
        symbol=symbol,
        sendTime=1700000000123,
    )
    depths = push.publicAggreDepths
    depths.eventType = "spot@public.aggre.depth.v3.api.pb@100ms"
    if from_version is not None:
        depths.fromVersion = str(from_version)
    if to_version is not None:
        depths.toVersion = str(to_version)
    ask = depths.asks.add()
    ask.price, ask.quantity = "100.5", "0.3"
    encoded: bytes = push.SerializeToString()
    return encoded


async def test_mexc_guard_detects_version_gaps_per_symbol() -> None:
    exchange = ccxt.pro.mexc()
    try:
        guard = MexcDepthVersionGuard(exchange)
        assert guard.check(_mexc_depth(10, 12)) is None
        assert guard.check(_mexc_depth(13, 13)) is None  # fromVersion = previous toVersion + 1
        assert guard.check(_mexc_depth(500, 501, symbol="ETHUSDC")) is None  # own sequence
        assert guard.check(_mexc_depth(15, 20)) == (
            "BTCUSDC",
            "depth version gap: fromVersion 15 after toVersion 13",
        )
        assert guard.check(_mexc_depth(21, 22)) is None  # continuity is tracked again
        assert guard.check({"id": 0, "code": 0, "msg": "PONG"}) is None  # JSON control frame
        assert guard.check(_mexc_depth(None, None)) == (
            "BTCUSDC",
            "depth push without fromVersion/toVersion",
        )
    finally:
        await exchange.close()


# -- MEXC: snapshot alignment (official procedure) ---------------------------------------


def _push(first: int, last: int, asks: list[tuple[str, str]]) -> dict[str, Any]:
    # Cached pushes as ccxt stores them: the decoded ``publicAggreDepths`` dict.
    return {
        "fromVersion": str(first),
        "toVersion": str(last),
        "asks": [{"price": p, "quantity": q} for p, q in asks],
        "bids": [],
    }


async def test_mexc_snapshot_keeps_a_push_that_straddles_it() -> None:
    exchange = _tapped(MEXC)
    try:
        assert MexcSpotFixes in type(exchange).__mro__
        cache = [
            _push(90, 99, [("101", "1")]),  # older than the snapshot: discarded (step 5)
            _push(100, 106, [("102", "2")]),  # straddles lastUpdateId 105: applied
            _push(107, 110, [("103", "3")]),
        ]
        assert exchange.get_cache_index({"nonce": 105}, cache) == 1
        # Step 6: the first remaining push must start at lastUpdateId + 1 at the latest.
        assert exchange.get_cache_index({"nonce": 105}, [_push(107, 110, [])]) == -1
        assert exchange.get_cache_index({"nonce": 105}, [_push(106, 110, [])]) == 0
        assert exchange.get_cache_index({"nonce": 120}, cache) == len(cache)
        assert exchange.get_cache_index({"nonce": None}, cache) == -1

        book = exchange.order_book({"bids": [], "asks": [[104.0, 4.0]], "nonce": 105})
        exchange.handle_book_deltas(book, cache[1:])
        assert book["nonce"] == 110  # the local version is the last toVersion (step 7)
        assert [list(level) for level in book["asks"]] == [
            [102.0, 2.0],
            [103.0, 3.0],
            [104.0, 4.0],
        ]
        exchange.handle_book_delta(book, _push(108, 109, [("99", "9")]))  # already applied
        assert book["nonce"] == 110
        assert book["asks"][0][0] == 102.0
    finally:
        await exchange.close()


async def test_mexc_snapshot_is_requested_on_the_first_push() -> None:
    # A quiet market may get few pushes: the snapshot must not wait for 25 of them.
    exchange = _tapped(MEXC)
    spawned: list[tuple[str, str]] = []
    try:
        exchange.spawn = lambda method, *args: spawned.append((method.__name__, args[2]))
        client = _Client()
        ack = {"id": 0, "code": 0, "msg": "spot@public.aggre.depth.v3.api.pb@100ms@TRXUSDC"}
        exchange.handle_order_book_subscription(client, ack)
        push = {"symbol": "TRXUSDC", "publicAggreDepths": _push(10, 12, [("0.3", "50")])}
        exchange.handle_order_book(client, push)
        assert spawned == [("load_order_book", "TRXUSDC")]
        exchange.handle_order_book(client, {**push, "publicAggreDepths": _push(13, 13, [])})
        assert len(spawned) == 1  # requested once; both pushes wait in the cache
        assert len(exchange.orderbooks["TRXUSDC"].cache) == 2
    finally:
        await exchange.close()


async def test_mexc_snapshot_depth_and_spot_only_markets() -> None:
    exchange = _tapped(MEXC)
    calls: list[tuple[str, Any]] = []

    async def fetch_order_book(symbol: str, limit: Any = None, params: Any = None) -> Any:
        calls.append((symbol, limit))
        return {"bids": [], "asks": [], "nonce": 1}

    async def fetch_spot_markets(params: Any = None) -> list[Any]:
        calls.append(("spot-markets", params))
        return []

    try:
        exchange.fetch_order_book = fetch_order_book
        exchange.fetch_spot_markets = fetch_spot_markets
        await exchange.fetch_rest_order_book_safe("BTC/USDC")
        await exchange.fetch_markets()
        assert calls == [("BTC/USDC", MEXC_SNAPSHOT_LIMIT), ("spot-markets", {})]
    finally:
        await exchange.close()
