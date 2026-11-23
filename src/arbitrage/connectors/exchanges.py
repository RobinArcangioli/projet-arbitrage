"""Per-exchange settings for the ccxt-based connectors, with the official documentation
each setting was checked against."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from arbitrage.config import ExchangeId


@dataclass(frozen=True)
class ExchangeProfile:
    exchange: ExchangeId
    ccxt_id: str
    # Options passed to the ccxt exchange constructor (deep-copied for every session).
    ccxt_options: Mapping[str, Any]
    # ``limit`` argument of ``watch_order_book``; None keeps ccxt's default for the exchange.
    watch_limit: int | None
    # Official API documentation used for this exchange.
    docs: tuple[str, ...] = field(default_factory=tuple)


# Binance Spot — public market data, no API key required.
# Sources (checked 2026-11-23):
#   https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams
#   https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md
#   https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints
# Facts relied upon:
#   * Diff. depth stream "<symbol>@depth@100ms": events {e, E, s, U, u, b, a}; E is the
#     event time in ms; U/u the first/final update id. Speeds: 1000ms (default) or 100ms.
#   * Local book: buffer events, fetch GET /api/v3/depth, drop events with u <= lastUpdateId,
#     then each event must satisfy U == previous u + 1, otherwise restart from a snapshot.
#     ccxt (pro/binance.py, handle_order_book) implements exactly this and raises
#     ChecksumError on a gap, which the connector turns into a resynchronisation.
#   * GET /api/v3/depth weight: 5 (limit 1-100), 25 (101-500), 50 (501-1000), 250 (1001-5000).
#     A 1000-level snapshot (weight 50) is used so that the top 20 levels stay accurate as the
#     price moves ("you won't learn the quantities for the levels outside of the initial
#     snapshot unless they change").
#   * Connections: valid 24 h; the server pings every 20 s and disconnects without a pong
#     within 1 minute (ccxt answers pings automatically); max 5 incoming messages per
#     second, 1024 streams per connection, 300 connection attempts per 5 minutes per IP.
#     ccxt opens one connection per watched symbol here (3 connections), well within limits.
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
        }
    ),
    watch_limit=None,
    docs=(
        "https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams",
        "https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints",
    ),
)

PROFILES: Mapping[ExchangeId, ExchangeProfile] = MappingProxyType({ExchangeId.BINANCE: BINANCE})
