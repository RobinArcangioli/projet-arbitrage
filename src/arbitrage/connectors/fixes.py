"""Corrections to ccxt's order book handling for specific exchanges.

Each fix is a mixin placed before the ccxt.pro class in the connector's tapped subclass
(see ``make_ccxt_factory``). ccxt is pinned (``pyproject.toml``); re-check these methods
against ccxt's code before upgrading it.
"""

from __future__ import annotations

import asyncio
import zlib
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import ccxt

# Depth of the REST snapshot used to build MEXC books. The official procedure requests
# ``/api/v3/depth?limit=5000`` (weight 1, max 5000): levels outside the snapshot are only
# learnt when they change.
MEXC_SNAPSHOT_LIMIT = 5000


def _version(delta: Any, key: str) -> int | None:
    try:
        return int(delta[key])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


class MexcSpotFixes:
    """MEXC spot: markets loading and order book snapshot alignment.

    ``fetch_markets`` loads spot markets only: ccxt also queries the futures API
    (contract.mexc.com), whose failure would otherwise prevent spot books from starting.

    Snapshot alignment follows the official procedure
    (checked 2026-11-23):
    https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/how-to-properly-maintain-a-local-copy-of-the-order-book

    1-3. subscribe to ``spot@public.aggre.depth.v3.api.pb@100ms@<symbol>``, cache the
         pushes, fetch ``/api/v3/depth?limit=5000`` and record ``lastUpdateId``;
    5.   discard cached pushes whose ``toVersion`` <= ``lastUpdateId``;
    6.   if the first remaining push has ``fromVersion`` > ``lastUpdateId + 1`` the data is
         discontinuous: fetch the snapshot again (this also covers step 4, a snapshot
         older than the first cached push);
    7.   apply the remaining pushes, the local version becoming each push's ``toVersion``.

    ccxt 4.5.93 (pro/mexc.py) instead resumes at the first push whose ``fromVersion`` >=
    ``lastUpdateId`` and stores ``fromVersion`` as the book version, so an aggregated push
    that straddles the snapshot (``fromVersion`` <= ``lastUpdateId`` < ``toVersion``) is
    dropped and its changes are lost. Gaps between live pushes are detected separately by
    ``guards.MexcDepthVersionGuard``.
    """

    def get_cache_index(self: Any, orderbook: Any, cache: list[Any]) -> int:
        snapshot_version = self.safe_integer(orderbook, "nonce")  # lastUpdateId
        if snapshot_version is None:
            return -1
        for index, delta in enumerate(cache):
            first, last = _version(delta, "fromVersion"), _version(delta, "toVersion")
            if first is None or last is None:
                return -1
            if last <= snapshot_version:
                continue  # step 5: already contained in the snapshot
            if first > snapshot_version + 1:
                return -1  # step 6: discontinuous, ccxt fetches a new snapshot
            return index
        return len(cache)

    def handle_book_delta(self: Any, orderbook: Any, delta: Any) -> None:
        last = _version(delta, "toVersion")
        if last is None:  # not a spot differential depth push
            super().handle_book_delta(orderbook, delta)  # type: ignore[misc]
            return
        current = self.safe_integer(orderbook, "nonce")
        if current is not None and last <= current:
            return  # already contained in the book
        orderbook["nonce"] = last
        self.handle_bookside_delta(orderbook["asks"], self.safe_list(delta, "asks", []))
        self.handle_bookside_delta(orderbook["bids"], self.safe_list(delta, "bids", []))

    async def fetch_rest_order_book_safe(
        self: Any, symbol: str, limit: int | None = None, params: dict[str, Any] | None = None
    ) -> Any:
        depth = MEXC_SNAPSHOT_LIMIT if limit is None else limit
        return await super().fetch_rest_order_book_safe(symbol, depth, params or {})  # type: ignore[misc]

    async def fetch_markets(self: Any, params: dict[str, Any] | None = None) -> Any:
        return await self.fetch_spot_markets(params or {})


class KucoinSpotFixes:
    """KuCoin: heartbeat at half the interval the server asks for.

    The public token endpoint returns ``pingInterval`` (18000 ms) and the documentation
    asks clients to "send a ping at least once every pingInterval seconds", adding that
    "some users implement a heartbeat cycle of 9 seconds for higher reliability"
    (https://www.kucoin.com/docs-new/websocket-api/base-info/introduction, checked
    2026-11-26). ccxt 4.5.93 (pro/kucoin.py, ``negotiate_helper``) sets the client's
    ``keepAlive`` to ``pingInterval`` and its ping loop sleeps that long before each ping,
    so every ping would arrive at, or just after, the limit. The interval is halved.
    """

    async def negotiate_helper(
        self: Any, private_channel: Any, connect_id: str, params: dict[str, Any] | None = None
    ) -> Any:
        url = await super().negotiate_helper(private_channel, connect_id, params or {})  # type: ignore[misc]
        if url is not None:
            client = self.client(url)
            if client.keepAlive:
                client.keepAlive = client.keepAlive // 2
        return url


# -- Bitstamp ------------------------------------------------------------------------------

# Channel prefix of Bitstamp's "Live order book": the top 100 levels, one full book per
# message (https://www.bitstamp.net/websocket/v2/, checked 2026-12-04).
BITSTAMP_BOOK_CHANNEL = "order_book_"


class BitstampSpotFixes:
    """Bitstamp: order books from the ``order_book_<market>`` channel.

    Source (checked 2026-12-04): https://www.bitstamp.net/websocket/v2/ -- "Order book
    channel comparison": ``order_book_[market]``, update trigger "Every order book change",
    depth "Top 100 levels", "stateless (each message is a full snapshot)"; fields
    ``bids``, ``asks`` ("List of top 100 bids/asks"), ``timestamp`` and ``microtimestamp``
    ("Order book microtimestamp").

    ccxt 4.5.93 (pro/bitstamp.py) only implements ``diff_order_book_[market]``, which
    needs a REST snapshot aligned on ``microtimestamp`` (ccxt waits for 6 deltas before
    fetching it). A full book per message needs no alignment and cannot have a gap: every
    message replaces the book. The book timestamp is ``microtimestamp`` in ms, and its
    nonce the ``microtimestamp`` itself.

    ``bts:request_reconnect`` ("you will have a few seconds to reconnect before the
    connection is closed") fails every pending watch at once, so the connector restarts
    the session right away instead of when the connection closes.
    """

    async def watch_order_book(
        self: Any, symbol: str, limit: int | None = None, params: dict[str, Any] | None = None
    ) -> Any:
        if self.markets is None:
            await self.load_markets()
        market = self.market(symbol)
        message_hash = "orderbook:" + market["symbol"]
        request = {
            "event": "bts:subscribe",
            "data": {"channel": BITSTAMP_BOOK_CHANNEL + market["id"]},
        }
        orderbook = await self.watch(self.urls["api"]["ws"], message_hash, request, message_hash)
        return orderbook.limit()

    def handle_order_book_subscription(self: Any, client: Any, message: Any) -> None:
        # ccxt's version prepares the cache of diff_order_book deltas; a full book per
        # message needs none.
        return

    def handle_subject(self: Any, client: Any, message: Any) -> None:
        channel = self.safe_string(message, "channel")
        if channel is not None and channel.startswith(BITSTAMP_BOOK_CHANNEL):
            self._arb_handle_full_book(client, channel, self.safe_dict(message, "data", {}))
            return
        super().handle_subject(client, message)  # type: ignore[misc]

    def handle_message(self: Any, client: Any, message: Any) -> None:
        if self.safe_string(message, "event") == "bts:request_reconnect":
            client.reject(ccxt.NetworkError(f"{self.id} bts:request_reconnect"))
            return
        super().handle_message(client, message)  # type: ignore[misc]

    def _arb_handle_full_book(self: Any, client: Any, channel: str, data: Any) -> None:
        market = self.safe_market(channel[len(BITSTAMP_BOOK_CHANNEL) :])
        symbol = market["symbol"]
        micro = self.safe_integer(data, "microtimestamp")
        timestamp = micro // 1000 if micro is not None else self.safe_timestamp(data, "timestamp")
        snapshot = self.parse_order_book(data, symbol, timestamp)
        snapshot["nonce"] = micro
        orderbook = self.orderbooks.get(symbol)
        if orderbook is None:
            orderbook = self.orderbooks[symbol] = self.order_book(snapshot)
        else:
            orderbook.reset(snapshot)
        client.resolve(orderbook, "orderbook:" + symbol)


# -- Kraken --------------------------------------------------------------------------------


def kraken_checksum_digits(value: float, decimals: int) -> str:
    """A Kraken book price or quantity as written in the checksum string.

    Source (checked 2026-12-04):
    https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2 -- the checksum
    uses "the digits of the number as the server wrote them, with the zeros at the end
    (for example 398.70000 and 0.10000000)", then "Remove `.`" and "remove leading zeros".
    ccxt parses the JSON numbers into floats, which drops those zeros; they are written
    back with the pair's decimals (``pair_decimals`` for prices, ``lot_decimals`` for
    quantities, from GET /0/public/AssetPairs:
    https://docs.kraken.com/api-reference/market-data/get-tradable-asset-pairs).
    """
    # Fast path (this runs 40 times per Kraken message): ``repr`` is the shortest string
    # that reads back as the same float, so its digits padded with zeros to ``decimals``
    # are the server's digits. Exponent notation or more decimals than the pair's: the
    # exact Decimal rounding, as before.
    text = repr(value)
    whole, _, fraction = text.partition(".")
    fraction = fraction.rstrip("0")
    if "e" in text or len(fraction) > decimals:
        text = format(Decimal(text), f".{decimals}f")
        return text.replace(".", "").lstrip("0")
    return (whole + fraction.ljust(decimals, "0")).lstrip("0")


def kraken_book_checksum(
    asks: Sequence[Sequence[float]],
    bids: Sequence[Sequence[float]],
    *,
    price_decimals: int,
    qty_decimals: int,
) -> int:
    """CRC32 of the top 10 asks (low to high) then the top 10 bids (high to low), each
    level written as price + quantity (same source as ``kraken_checksum_digits``)."""
    parts = [
        kraken_checksum_digits(level[0], price_decimals)
        + kraken_checksum_digits(level[1], qty_decimals)
        for side in (asks, bids)
        for level in side[:10]
    ]
    return zlib.crc32("".join(parts).encode()) & 0xFFFFFFFF


class KrakenSpotFixes:
    """Kraken WebSocket v2 ``book`` channel: snapshot timestamp and checksum.

    Sources (checked 2026-12-04):
    https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book and
    https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2.

    * The snapshot carries ``timestamp`` ("timestamp of the order book snapshot"); ccxt
      4.5.93 (pro/kraken.py, ``handle_order_book``) only reads it on updates, so the
      first book of every synchronisation had no exchange time.
    * "After each update, truncate your book to the subscribed depth -- you will not
      receive "qty": 0 for levels that fall out of scope": the book is created with the
      subscribed depth and truncated after every message, as ccxt does.
    * Each message carries ``checksum``, the CRC32 of the top 10 levels. ccxt disables its
      own check ("the exchange checksum was not reliable") because it compares floats that
      lost the zeros the server wrote; ``kraken_book_checksum`` restores them from the
      pair's decimals. A mismatch fails the watch with ``ChecksumError`` (an
      ``InvalidNonce``): the connector restarts the session (``GapRecovery.SESSION``),
      since the subscription stays open on Kraken's side.
    * ``data`` is a list; each entry is handled (ccxt reads the first one only).
    """

    def handle_order_book(self: Any, client: Any, message: Any) -> None:
        kind = self.safe_string(message, "type")
        for entry in self.safe_list(message, "data", []):
            self._arb_handle_book_entry(client, kind, entry)

    def _arb_handle_book_entry(self: Any, client: Any, kind: str | None, entry: Any) -> None:
        symbol = self.safe_string(entry, "symbol")
        message_hash = self.get_message_hash("orderbook", None, symbol)
        orderbook = self.orderbooks.get(symbol)
        if kind == "snapshot":
            subscription = self.safe_dict(client.subscriptions, message_hash, {})
            depth = self.safe_integer(subscription, "limit") or 10  # Kraken's default depth
            if orderbook is None or orderbook["asks"]._depth != depth:
                orderbook = self.orderbooks[symbol] = self.order_book({}, depth)
            else:
                orderbook.reset({})
        elif orderbook is None:
            return  # an update before the snapshot: nothing to apply it to
        for side in ("asks", "bids"):
            for level in self.safe_list(entry, side, []):
                orderbook[side].store(
                    self.safe_number(level, "price"), self.safe_number(level, "qty")
                )
        orderbook.limit()
        orderbook["symbol"] = symbol
        datetime = self.safe_string(entry, "timestamp")
        if datetime is not None:
            orderbook["timestamp"] = self.parse8601(datetime)
            orderbook["datetime"] = datetime
        expected = self.safe_integer(entry, "checksum")
        # Kraken's v2 symbols (BTC/USDC) are ccxt's unified symbols.
        info = ((self.markets or {}).get(symbol) or {}).get("info") or {}
        if expected is not None and "pair_decimals" in info and "lot_decimals" in info:
            actual = kraken_book_checksum(
                orderbook["asks"],
                orderbook["bids"],
                price_decimals=int(info["pair_decimals"]),
                qty_decimals=int(info["lot_decimals"]),
            )
            if actual != expected:
                client.subscriptions.pop(message_hash, None)
                self.orderbooks.pop(symbol, None)
                error = ccxt.ChecksumError(
                    f"{self.id} {symbol} book checksum {actual} != {expected} from Kraken"
                )
                client.reject(error, message_hash)
                return
        client.resolve(orderbook, message_hash)


# -- Coinbase ------------------------------------------------------------------------------

# "WebSocket connections and unauthenticated messages are each limited to 8 per second per
# IP" (https://docs.cdp.coinbase.com/coinbase-app/advanced-trade-apis/websocket/websocket-rate-limits,
# checked 2026-12-04). Subscriptions are sent at most 4 times a second, half the limit.
COINBASE_SUBSCRIBE_INTERVAL_S = 0.25


class CoinbaseSpotFixes:
    """Coinbase Advanced Trade: book time, heartbeats and subscription pacing.

    Sources (checked 2026-12-04):
    https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/websocket/level2,
    https://docs.cdp.coinbase.com/coinbase-app/advanced-trade-apis/websocket/websocket-endpoints,
    https://docs.cdp.coinbase.com/coinbase-app/advanced-trade-apis/websocket/websocket-rate-limits.

    * Book time: the message ``timestamp`` is the "Server time the message was sent";
      each update has ``event_time``, the "Time of the event as recorded by the trading
      engine". ccxt 4.5.93 (pro/coinbase.py, ``handle_order_book``) uses the send time;
      an update is dated by its latest ``event_time`` instead, so that the lag check
      (D18) measures how old the market shown is. A snapshot keeps the send time.
    * Heartbeats: "Most channels close within 60-90 seconds when no updates arrive.
      Subscribe to ``heartbeats`` to keep the connection open" (the server sends one every
      second, which also keeps unchanged books usable, D11). Subscribed once per session,
      before the first book.
    * Pacing: subscriptions are sent ``COINBASE_SUBSCRIBE_INTERVAL_S`` apart; ccxt sends
      one per symbol at once.
    * "-USDC product IDs other than USDT-USDC and EURC-USDC return the same data as the
      matching -USD product": books arrive as BTC-USD for a BTC-USDC subscription, and
      ccxt's ``try_resolve_usdc`` hands them to the USDC watch.
    """

    async def watch_order_book(
        self: Any, symbol: str, limit: int | None = None, params: dict[str, Any] | None = None
    ) -> Any:
        if not getattr(self, "_arb_heartbeats", False):
            self._arb_heartbeats = True
            await self.subscribe("heartbeats", False, None, {})
        return await super().watch_order_book(symbol, limit, params or {})  # type: ignore[misc]

    async def subscribe(
        self: Any,
        name: str,
        isPrivate: bool = False,  # noqa: N803 - ccxt's parameter name
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        message_hash = name if symbol is None else f"{name}::{symbol}"
        if message_hash not in self.client(self.urls["api"]["ws"]).subscriptions:
            await self._arb_pace_subscription()
        return await super().subscribe(name, isPrivate, symbol, params or {})  # type: ignore[misc]

    async def _arb_pace_subscription(self: Any) -> None:
        lock = self.__dict__.setdefault("_arb_subscribe_lock", asyncio.Lock())
        async with lock:
            loop = asyncio.get_running_loop()
            last = getattr(self, "_arb_last_subscribe", None)
            if last is not None:
                wait = COINBASE_SUBSCRIBE_INTERVAL_S - (loop.time() - last)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._arb_last_subscribe = loop.time()

    def handle_heartbeats(self: Any, client: Any, message: Any) -> Any:
        client.resolve(message, "heartbeats")  # ends the heartbeats subscription's watch
        return message

    def handle_order_book(self: Any, client: Any, message: Any) -> None:
        events = self.safe_list(message, "events")
        if events is None:
            return
        sent = self.parse8601(self.safe_string(message, "timestamp"))
        for event in events:
            # The events of a -USDC subscription carry the -USD product id. A replay only
            # knows the watched (USDC) markets: the "-" delimiter gives the same BTC/USD
            # symbol as the live markets, so that try_resolve_usdc below resolves BTC/USDC.
            market = self.safe_market(self.safe_string(event, "product_id"), None, "-")
            symbol = market["symbol"]
            message_hash = "level2::" + symbol
            kind = self.safe_string(event, "type")
            orderbook = self.orderbooks.get(symbol)
            if kind == "snapshot":
                if orderbook is None:
                    orderbook = self.orderbooks[symbol] = self.order_book({})
                else:
                    orderbook.reset({})
            elif orderbook is None:
                continue  # an update before the snapshot: nothing to apply it to
            updates = self.safe_list(event, "updates", [])
            self.handle_order_book_helper(orderbook, updates)
            timestamp = sent
            if kind != "snapshot":
                # The updates of one event usually share one event_time: parse each once.
                stamps = {self.safe_string(u, "event_time") for u in updates}
                engine_times = [t for t in map(self.parse8601, stamps) if t]
                if engine_times:
                    timestamp = max(engine_times)
            orderbook["timestamp"] = timestamp
            orderbook["datetime"] = self.iso8601(timestamp)
            orderbook["symbol"] = symbol
            client.resolve(orderbook, message_hash)
            self.try_resolve_usdc(client, message_hash, orderbook)


# -- WhiteBIT ------------------------------------------------------------------------------

# "Connect to wss://wss.whitebit.com/ws"; ccxt 4.5.93 still uses wss://api.whitebit.com/ws,
# deprecated since 2026-09-01 and refused from 2027-03-01
# (https://docs.whitebit.com/websocket/market-streams/depth, checked 2026-12-04).
WHITEBIT_WS_URL = "wss://wss.whitebit.com/ws"
# Levels of the depth subscription (the documentation's example uses 100).
WHITEBIT_DEPTH = 100


class WhiteBitSpotFixes:
    """WhiteBIT ``depth_subscribe``: endpoint, truncation and update ids.

    Source (checked 2026-12-04): https://docs.whitebit.com/websocket/market-streams/depth
    -- "The first depth_update is always a full snapshot -- params[0] is true"; then
    "Subsequent depth_update messages contain only changed price levels"; after 10 s
    without one, "the server pushes a full snapshot as a keepalive ... Treat the message
    as a full reset"; "Truncate to the configured limit after each update". ccxt 4.5.93
    (pro/whitebit.py, ``handle_order_book``) keeps every level it ever received, so a
    level that left the subscribed depth without an update stayed in the book. The book
    is created with ``WHITEBIT_DEPTH`` levels and truncated after every message. Its nonce
    is ``update_id``, whose continuity ``guards.WhiteBitDepthGuard`` checks. The book time
    is ``timestamp``, "Timestamp from matchengine" in seconds (as in ccxt).
    """

    def describe(self: Any) -> Any:
        return self.deep_extend(
            super().describe(),  # type: ignore[misc]
            {"urls": {"api": {"ws": WHITEBIT_WS_URL}}},
        )

    def handle_order_book(self: Any, client: Any, message: Any) -> None:
        params = self.safe_list(message, "params", [])
        symbol = self.safe_market(self.safe_string(params, 2))["symbol"]
        data = self.safe_dict(params, 1, {})
        orderbook = self.orderbooks.get(symbol)
        if orderbook is None:
            orderbook = self.orderbooks[symbol] = self.order_book({}, WHITEBIT_DEPTH)
        if self.safe_bool(params, 0, False):
            orderbook.reset(self.parse_order_book(data, symbol))
        else:
            self.handle_deltas(orderbook["asks"], self.safe_list(data, "asks", []))
            self.handle_deltas(orderbook["bids"], self.safe_list(data, "bids", []))
        orderbook.limit()
        timestamp = self.safe_timestamp(data, "timestamp")
        orderbook["timestamp"] = timestamp
        orderbook["datetime"] = self.iso8601(timestamp)
        orderbook["nonce"] = self.safe_integer(data, "update_id")
        orderbook["symbol"] = symbol
        client.resolve(orderbook, "orderbook:" + symbol)


# -- Gate EU -------------------------------------------------------------------------------

# Gate EU's "Limited-Level Full Order Book Snapshot" channel, with the engine's depth
# (detection.order_book_depth) and the fastest interval
# (https://www.gate.com/en-eu/docs/developers/apiv4/ws/en/, checked 2026-12-05).
GATEEU_BOOK_CHANNEL = "spot.order_book"
GATEEU_BOOK_LEVEL = "20"
GATEEU_BOOK_INTERVAL = "100ms"


class GateEuSpotFixes:
    """Gate EU: order books from the ``spot.order_book`` channel.

    Source (checked 2026-12-05): https://www.gate.com/en-eu/docs/developers/apiv4/ws/en/
    -- "Limited-Level Full Order Book Snapshot", ``spot.order_book``, payload ``[cp,
    level, interval]`` (level 5, 10, 20, 50 or 100; interval 100ms or 1000ms); result
    ``t`` ("Order book update time in milliseconds"), ``lastUpdateId`` ("Order book update
    ID of this snapshot"), ``s`` and ``bids`` / ``asks`` ("Top level bids/asks in current
    snapshot").

    ccxt 4.5.93 (pro/gate.py, ``watch_order_book``) uses ``spot.order_book_update`` on the
    EU host: changed levels to apply to a REST snapshot (GET /spot/order_book with
    ``with_id``). From Strasbourg on 2026-12-05 that snapshot was older than the first
    update received in 11 of 34 requests (11 of the first 13); ccxt then asks again at once
    and gives the connection up after three attempts. A full book per message needs no
    snapshot and cannot have a gap: every message replaces the book. The channel pushed a
    book only when it changed (every ``lastUpdateId`` distinct over 2 minutes on the 13
    pairs), so ``t`` dates the change. The level 50 subscription was acknowledged but
    pushed nothing in a test of the same day; 20 and 100 did.
    """

    async def watch_order_book(
        self: Any, symbol: str, limit: int | None = None, params: dict[str, Any] | None = None
    ) -> Any:
        if self.markets is None:
            await self.load_markets()
        market = self.market(symbol)
        message_hash = "orderbook:" + market["symbol"]
        payload = [market["id"], GATEEU_BOOK_LEVEL, GATEEU_BOOK_INTERVAL]
        url = self.get_url_by_market(market)
        orderbook = await self.subscribe_public(url, message_hash, payload, GATEEU_BOOK_CHANNEL)
        return orderbook.limit()

    def handle_message(self: Any, client: Any, message: Any) -> None:
        if (
            self.safe_string(message, "channel") == GATEEU_BOOK_CHANNEL
            and self.safe_string(message, "event") == "update"
        ):
            self._arb_handle_full_book(client, self.safe_dict(message, "result", {}))
            return
        super().handle_message(client, message)  # type: ignore[misc]

    def _arb_handle_full_book(self: Any, client: Any, result: Any) -> None:
        market = self.safe_market(self.safe_string(result, "s"), None, "_", "spot")
        symbol = market["symbol"]
        snapshot = self.parse_order_book(result, symbol, self.safe_integer(result, "t"))
        snapshot["nonce"] = self.safe_integer(result, "lastUpdateId")
        orderbook = self.orderbooks.get(symbol)
        if orderbook is None:
            orderbook = self.orderbooks[symbol] = self.order_book(snapshot)
        else:
            orderbook.reset(snapshot)
        client.resolve(orderbook, "orderbook:" + symbol)
