"""Per-exchange settings for the ccxt-based connectors, with the official documentation
each setting was checked against (all checked 2026-11-23).

ccxt.pro handles the protocol of each exchange: connection URL, subscription messages,
keep-alive pings, snapshot + delta reconstruction. What it does *not* do for some
exchanges (sequence checks, correct snapshot alignment) is added through ``guard`` and
``ccxt_mixins``; ``gap_recovery`` says how a gap reported by ccxt is recovered from.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from arbitrage.config import ExchangeId
from arbitrage.connectors.fixes import KucoinSpotFixes, MexcSpotFixes
from arbitrage.connectors.guards import GuardFactory, MexcDepthVersionGuard


class GapRecovery(StrEnum):
    # ccxt drops the book and re-subscribes cleanly on the next watch_order_book call
    # (verified in ccxt's code for the exchange): only that book is resynchronised.
    BOOK = "book"
    # Re-subscribing on the same connection is not reliable: restart the session.
    SESSION = "session"


@dataclass(frozen=True)
class ExchangeProfile:
    exchange: ExchangeId
    ccxt_id: str
    # Options passed to the ccxt exchange constructor (deep-copied for every session).
    ccxt_options: Mapping[str, Any]
    # ``limit`` argument of ``watch_order_book``; None keeps ccxt's default for the exchange.
    watch_limit: int | None
    gap_recovery: GapRecovery = GapRecovery.SESSION
    # Classes placed before the ccxt.pro class to correct its behaviour (connectors/fixes.py).
    ccxt_mixins: tuple[type, ...] = ()
    # Stream-continuity check that ccxt does not perform (connectors/guards.py).
    guard: GuardFactory | None = None
    # Official API documentation used for this exchange.
    docs: tuple[str, ...] = field(default_factory=tuple)


# Binance Spot — public market data, no API key required.
# Sources:
#   https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams
#   https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md
#   https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints
# Facts relied upon:
#   * Diff. depth stream "<symbol>@depth@100ms": events {e, E, s, U, u, b, a}; E is the
#     event time in ms; U/u the first/final update id. Speeds: 1000ms (default) or 100ms.
#   * Local book: buffer events, fetch GET /api/v3/depth, drop events with u <= lastUpdateId,
#     then each event must satisfy U == previous u + 1, otherwise restart from a snapshot.
#     ccxt (pro/binance.py, handle_order_book) implements exactly this and raises
#     ChecksumError on a gap; the next watch_order_book call takes a new snapshot.
#   * GET /api/v3/depth weight: 5 (limit 1-100), 25 (101-500), 50 (501-1000), 250 (1001-5000).
#     A 1000-level snapshot (weight 50) is used so that the top 20 levels stay accurate as the
#     price moves ("you won't learn the quantities for the levels outside of the initial
#     snapshot unless they change").
#   * Connections: valid 24 h; the server pings every 20 s and disconnects without a pong
#     within 1 minute (ccxt answers pings automatically); max 5 incoming messages per
#     second, 1024 streams per connection, 300 connection attempts per 5 minutes per IP.
#   * One connection for every symbol (``streamLimits``). ccxt 4.5.93 (pro/binance.py,
#     ``stream``) otherwise opens a new connection for each watched symbol, up to 50. A
#     quiet market then has a connection of its own that delivers nothing while its book
#     does not change, so the book is stale after detection.max_book_age_ms (D11: a quiet
#     book stays usable only while every connection of its exchange delivers frames). With
#     13 connections, the TRX/USDT book was stale 16 % of the time (2026-11-26). ccxt
#     sends the subscriptions one by one at its WebSocket cost of 5 (``options.ws.cost``)
#     on the exchange's 50 ms token bucket: 4 messages a second, within the limit of 5.
BINANCE = ExchangeProfile(
    exchange=ExchangeId.BINANCE,
    ccxt_id="binance",
    ccxt_options=MappingProxyType(
        {
            "defaultType": "spot",
            # Spot markets only: do not load futures/options metadata.
            "fetchMarkets": {"types": ["spot"]},
            "watchOrderBookRate": "100",
            "watchOrderBookLimit": 1000,
            "streamLimits": {"spot": 1},  # every symbol on one connection (see above)
        }
    ),
    watch_limit=None,
    gap_recovery=GapRecovery.BOOK,
    docs=(
        "https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams",
        "https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints",
    ),
)

# OKX (API v5) — public channel, no login.
# Sources:
#   https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel
#   https://www.okx.com/docs-v5/en/#overview-websocket-connect
# Facts relied upon:
#   * URL wss://ws.okx.com:443/ws/v5/public (ccxt pro/okx.py, get_url).
#   * Channel "books": "400 depth levels will be pushed in the initial full snapshot.
#     Incremental data will be pushed every 100 ms for the changes in the order book".
#     Rows are [price, quantity, "0" (deprecated), number of orders]; quantity 0 removes
#     the level. ``ts`` is the book generation time in ms.
#   * Sequence: "The prevSeqId in the new message matches with seqId of the previous
#     message"; snapshots have prevSeqId -1. Without changes for ~60 s, OKX sends an update
#     with empty asks/bids and seqId == prevSeqId; after maintenance seqId may restart
#     lower (seqId < prevSeqId) and the regular rule applies again. ccxt
#     (handle_order_book_message) raises InvalidNonce when prevSeqId != the previous seqId
#     and, on the next watch, unsubscribes and re-subscribes the channel to get a new
#     snapshot ("okx sends a snapshot only in reply to a subscribe").
#   * ``checksum`` is deprecated: "its value is fixed to 0 and must no longer be used for
#     integrity verification. Please use seqId/prevSeqId".
#   * Connections: 3 connection requests per second per IP; 480 subscribe/unsubscribe/login
#     requests per connection per hour; "The connection will break automatically if the
#     subscription is not established or data has not been pushed for more than 30
#     seconds" — the client sends the text 'ping' when idle (ccxt: every 18 s) and expects
#     'pong'. Fewer than 30 depth channels per connection are recommended (we use 13).
OKX = ExchangeProfile(
    exchange=ExchangeId.OKX,
    ccxt_id="okx",
    ccxt_options=MappingProxyType(
        {
            "defaultType": "spot",
            "fetchMarkets": {"types": ["spot"]},
            "watchOrderBook": {"depth": "books"},
        }
    ),
    watch_limit=None,
    gap_recovery=GapRecovery.BOOK,
    docs=(
        "https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel",
        "https://www.okx.com/docs-v5/en/#overview-websocket-connect",
    ),
)

# Bybit (API v5) — spot public stream.
# Sources:
#   https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook
#   https://bybit-exchange.github.io/docs/v5/ws/connect
#   https://bybit-exchange.github.io/docs/v5/rate-limit
# Facts relied upon:
#   * URL wss://stream.bybit.com/v5/public/spot; topic "orderbook.{depth}.{symbol}".
#     Spot depths: 1 (10 ms), 50 (20 ms), 200 (100 ms), 1000 (200 ms). Level 50 is the
#     fastest depth that covers the 20 levels used by the engine.
#   * Messages: type snapshot/delta, ``ts`` (ms, system generation time), data.b / data.a
#     rows [price, size]; "If you receive an amount that is 0, delete the entry"; "If you
#     receive a new snapshot message, you will have to reset your local orderbook" (ccxt
#     does). "u"=1 marks a snapshot after a service restart.
#   * ``u`` is documented only as "Update ID" and ``seq`` as "Cross sequence": no
#     continuity rule is published, so no gap check is possible (ccxt performs none).
#     Integrity relies on TCP ordering, snapshots re-sent by Bybit "if there is a problem
#     on Bybit's end", and the connector's crossed-book / silence checks.
#   * Connections: ping {"op": "ping"} recommended every 20 s (ccxt: every 18 s); at most
#     500 connections per 5 minutes per IP; spot accepts up to 10 args per subscription.
BYBIT = ExchangeProfile(
    exchange=ExchangeId.BYBIT,
    ccxt_id="bybit",
    ccxt_options=MappingProxyType({"defaultType": "spot", "fetchMarkets": {"types": ["spot"]}}),
    watch_limit=50,
    docs=(
        "https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook",
        "https://bybit-exchange.github.io/docs/v5/ws/connect",
    ),
)

# Phemex — spot public stream.
# Sources:
#   https://phemex-docs.github.io/#spot-websocket-api (Subscribe orderbook, Heartbeat)
#   https://phemex-docs.github.io/#price-ratio-value-scales-2
#   https://phemex-docs.github.io/#ip-ratelimits
# Facts relied upon:
#   * URL wss://ws.phemex.com; {"method": "orderbook.subscribe", "params": ["sBTCUSDT"]}
#     gives "depth = 30 and interval = 20ms"; the current book is sent at once as a
#     snapshot, then incremental messages; "Snapshot messages are published with 60-second
#     interval for client self-verification" (ccxt resets the book on every snapshot).
#     "qty 0 indicates price level deletion". ``timestamp`` is in nanoseconds (ccxt
#     converts it to ms).
#   * Scaled integers: "Fields with post-fix "Ep" ... are scaled prices, priceScale in
#     [products]"; "priceScale of sBTCUSDT follows USDT-valueScale, i.e. 1e8". Book rows
#     are [priceEp, qty] integers; ccxt (phemex.py, custom_parse_bid_ask / from_ep /
#     from_ev) divides them exactly (Precise) by 10**priceScale and 10**valueScale taken
#     from GET /public/products for each market. Checked offline in
#     tests/unit/test_exchange_profiles.py and live against the other exchanges' prices.
#   * ``sequence`` is documented only as "Latest message sequence": no gap rule.
#   * Heartbeat: a ping "with interval less than 30 seconds, otherwise DataGW will drop
#     the connection"; "Clients can use WS built-in ping message" (ccxt: built-in ping
#     every 9 s). wss://ws.phemex.com: 200 connections per 5 minutes per IP.
PHEMEX = ExchangeProfile(
    exchange=ExchangeId.PHEMEX,
    ccxt_id="phemex",
    ccxt_options=MappingProxyType({"defaultType": "spot"}),
    watch_limit=None,
    docs=(
        "https://phemex-docs.github.io/#spot-websocket-api",
        "https://phemex-docs.github.io/#price-ratio-value-scales-2",
    ),
)

# MEXC Spot V3 — Protocol Buffers streams.
# Sources:
#   https://www.mexc.com/api-docs/spot-v3/websocket-market-streams
#   https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/diffdepth-stream
#   https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/how-to-properly-maintain-a-local-copy-of-the-order-book
#   https://mexcdevelop.github.io/apidocs/spot_v3_en/#order-book (REST /api/v3/depth)
# Facts relied upon:
#   * URL wss://wbs-api.mexc.com/ws; "The current websocket push uses the protobuf
#     format" (change log 2025-02-24); definitions at
#     https://github.com/mexcdevelop/websocket-proto, decoded by ccxt with the protobuf
#     runtime (dependency pinned in pyproject.toml).
#   * Channel "spot@public.aggre.depth.v3.api.pb@(100ms|10ms)@<symbol>" (ccxt default
#     100ms); pushes carry fromVersion/toVersion; quantity 0 removes the level.
#   * Local book procedure (REST snapshot limit=5000, version alignment, "fromVersion =
#     previous toVersion + 1" or reinitialise): implemented by fixes.MexcSpotFixes and
#     guards.MexcDepthVersionGuard, because ccxt neither aligns straddling pushes nor
#     detects gaps. GET /api/v3/depth: weight 1, limit max 5000.
#   * The procedure caches pushes, then fetches the snapshot; it sets no number of pushes
#     to wait for. ccxt 4.5.93 (pro/mexc.py, handle_order_book) fetches it only once
#     ``snapshotDelay`` pushes are cached, 25 by default: a quiet market (TRX/USDT,
#     2026-11-26) did not reach 25 pushes within connectors.initial_sync_timeout_s, and
#     its timeout restarted the whole MEXC session every 30 s. With 0, the snapshot is
#     requested on the first push: 13 books synchronised in 5 to 6 s in 3 runs, and none of
#     the 39 snapshots was older than the cached pushes (step 6 refetches it if it is).
#   * Connections: "One ws connection supports a maximum of 30 subscriptions" (we use 13);
#     valid for no more than 24 hours; closed after 30 s without a valid subscription and
#     after one minute without data; client ping {"method": "PING"} (ccxt sends
#     {"method": "ping"} every 8 s); "The Websocket limits is: 100times/s".
MEXC = ExchangeProfile(
    exchange=ExchangeId.MEXC,
    ccxt_id="mexc",
    ccxt_options=MappingProxyType(
        {
            "defaultType": "spot",
            # snapshotDelay 0: request the REST snapshot on the first cached push, not
            # after 25 of them (ccxt's default, see the note above).
            "watchOrderBook": {"frequency": "100ms", "snapshotDelay": 0},
        }
    ),
    watch_limit=None,
    ccxt_mixins=(MexcSpotFixes,),
    guard=MexcDepthVersionGuard,
    docs=(
        "https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/diffdepth-stream",
        "https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/how-to-properly-maintain-a-local-copy-of-the-order-book",
    ),
)

# Bitfinex (API v2) — public channels.
# Sources:
#   https://docs.bitfinex.com/reference/ws-public-books
#   https://docs.bitfinex.com/docs/ws-general
#   https://docs.bitfinex.com/docs/ws-websocket-checksum
#   https://docs.bitfinex.com/docs/requirements-and-limitations
# Facts relied upon:
#   * URL wss://api-pub.bitfinex.com/ws/2 ("Public channels should use the domain
#     wss://api-pub.bitfinex.com/"). Book channel: prec P0 (5 significant figures), freq
#     F0 (realtime), len "25" by default. Snapshot [CHANNEL_ID, [[PRICE, COUNT, AMOUNT],
#     ...]] then updates [CHANNEL_ID, [PRICE, COUNT, AMOUNT]]; "Trading: if AMOUNT > 0 then
#     bid else ask"; "when count = 0 then you have to delete the price level".
#   * Checksums: ccxt sends {"event": "conf", "flags": 131072} (OB_CHECKSUM: "Checks the
#     top 25 entries for each side of book") and verifies each [CHAN_ID, "cs", CHECKSUM]
#     (CRC32 of the interleaved top-25 bids/asks), raising ChecksumError on a mismatch
#     (pro/bitfinex.py, handle_checksum). ccxt then forgets the subscription while the
#     channel stays open server-side, so the session is restarted instead.
#   * Heartbeat [CHANNEL_ID, "hb"] every 15 s. Info 20051 ("please reconnect") and
#     20060/20061 (maintenance) end in a closed socket, handled as a disconnection.
#   * Limits: "no more than 20 connections per minute using the wss://api-pub.bitfinex.com/
#     domain" (60 s block when exceeded); 25 channels per connection (another page says
#     30; we use 3).
#   * USDT is called UST on Bitfinex (tBTCUST, tETHUST, tSOLUST); see connectors/markets.py.
BITFINEX = ExchangeProfile(
    exchange=ExchangeId.BITFINEX,
    ccxt_id="bitfinex",
    ccxt_options=MappingProxyType({}),
    watch_limit=None,
    docs=(
        "https://docs.bitfinex.com/reference/ws-public-books",
        "https://docs.bitfinex.com/docs/ws-websocket-checksum",
        "https://docs.bitfinex.com/docs/requirements-and-limitations",
    ),
)

# KuCoin (Classic spot API) — public channels, no API key.
# Sources (checked 2026-11-26):
#   https://www.kucoin.com/docs-new/websocket-api/base-info/introduction
#   https://www.kucoin.com/docs-new/websocket-api/base-info/get-public-token-spot-margin
#   https://www.kucoin.com/docs-new/3470070w0 (Orderbook - Level 50)
#   https://www.kucoin.com/docs-new/3470068w0 (Orderbook - Increment)
#   https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-full-orderbook
#   https://www.kucoin.com/docs-new/rate-limit-rule-classic
# Facts relied upon:
#   * Connection: POST https://api.kucoin.com/api/v1/bullet-public ("api-channel: Public",
#     "api-permission: NULL", weight 10) returns a token and instanceServers [{endpoint,
#     pingInterval: 18000, pingTimeout: 10000}]; ccxt connects to
#     <endpoint>?token=...&connectId=... (pro/kucoin.py, negotiate_helper). "The token is
#     valid for only 24 hours, and a single connection is expected to be disconnected
#     after 24 hours"; every session of the connector asks for a new token.
#   * Channel "/spotMarket/level2Depth50:{symbol}": "The system will return the 50 best
#     ask/bid orders data", "Push frequency: once every 100ms", "If there is no change in
#     the market, data will not be pushed". Data: asks and bids as [price, size], and
#     ``timestamp``, "Timestamp of matching-engine last execution" (ms). Every push is a
#     complete top-50 book (ccxt resets the book on each one): no sequence, no snapshot,
#     no gap is possible.
#   * Not used: "/market/level2" (increments). Its "Calibration procedure" starts from
#     "Get Full OrderBook" (GET /api/v3/market/orderbook/level2), an "api-channel: Private"
#     endpoint that needs an API key (none in phase 1); ccxt 4.5.93 also skips the
#     documented continuity check "sequenceStart(new) < = sequenceEnd+1(old)".
#   * Heartbeat: clients must "send a ping at least once every pingInterval seconds"
#     (18 s); fixes.KucoinSpotFixes pings every 9 s, as the documentation suggests.
#   * Limits: at most 800 concurrent connections (public: counted by IP), "100 messages
#     per 10 seconds" from the client per connection, at most 400 spot topics per
#     connection (we use 1 connection, 13 topics). Public REST pool: 2000/30s per IP; when
#     exceeded, "HTTP code 429 with error code 429000". Load-balancing switches may close
#     connections "at most once or twice per week".
#   * Markets: spot symbols only (GET /api/v2/symbols, public), e.g. "BTC-USDT". Ticker
#     fees are not loaded: fees come from config/fees.yaml.
KUCOIN = ExchangeProfile(
    exchange=ExchangeId.KUCOIN,
    ccxt_id="kucoin",
    ccxt_options=MappingProxyType(
        {
            "defaultType": "spot",
            "fetchMarkets": {"types": ["spot"], "fetchTickersFees": False},
            "watchOrderBook": {"spotMethod": "/spotMarket/level2Depth50"},
        }
    ),
    watch_limit=50,
    ccxt_mixins=(KucoinSpotFixes,),
    docs=(
        "https://www.kucoin.com/docs-new/3470070w0",
        "https://www.kucoin.com/docs-new/websocket-api/base-info/introduction",
        "https://www.kucoin.com/docs-new/rate-limit-rule-classic",
    ),
)

PROFILES: Mapping[ExchangeId, ExchangeProfile] = MappingProxyType(
    {p.exchange: p for p in (BINANCE, OKX, BYBIT, PHEMEX, MEXC, BITFINEX, KUCOIN)}
)
