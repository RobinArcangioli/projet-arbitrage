"""Corrections to ccxt's order book handling for specific exchanges.

Each fix is a mixin placed before the ccxt.pro class in the connector's tapped subclass
(see ``make_ccxt_factory``). ccxt is pinned (``pyproject.toml``); re-check these methods
against ccxt's code before upgrading it.
"""

from __future__ import annotations

from typing import Any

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
