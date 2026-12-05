"""ccxt instances fed from a recording instead of the network.

The replay runs the very classes the production connectors use (``make_ccxt_factory``:
ccxt.pro class, fixes, raw-frame tap) with ``ReplayMixin`` first in their bases. Each
recorded frame is handed to ccxt's own entry point, ``Exchange.route_message(client,
message)``, as ccxt's WebSocket client does after decoding a frame
(``ccxt/async_support/base/ws/client.py``: ``handle_text_or_binary_message`` calls
``on_message_callback``, which ``Exchange.client()`` sets to ``self.route_message``). The
order book reconstruction, sequence and checksum checks are therefore ccxt's, unchanged.

What the mixin replaces, checked against ccxt 4.5.93 (``ccxt/async_support/base/
exchange.py``):

* ``open()``: no aiohttp session is created (only the event loop is recorded);
* ``client(url)``: returns a ``ReplayClient`` (built like ccxt's ``Client``) whose
  ``connect`` succeeds at once and whose ``send`` only keeps the subscription messages;
* ``load_markets()``: the recorded markets of the session, via ``set_markets``. It opens
  the instance first, as the REST request of a live run does (``fetch`` calls ``open``):
  ``spawn`` needs the event loop, and KuCoin's ``negotiate`` spawns its token request
  before any WebSocket client exists;
* ``fetch_order_book()``: the recorded REST snapshot, returned when the replay reaches the
  time it was received;
* ``public_post_bullet_public()`` (KuCoin's token request, called as
  ``publicPostBulletPublic`` in ``ccxt/pro/kucoin.py``: ``negotiate_helper``; ccxt points
  that camelCase alias at the snake_case method): the recorded result, so that ccxt
  builds the address the frames were recorded with;
* ``close()``: closes the replay clients, no network;
* ``_arb_pace_subscription()`` (``fixes.CoinbaseSpotFixes``): no real-time pause.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from ccxt.async_support.base.ws.client import Client


class ReplaySource(Protocol):
    """What a replayed ccxt instance gets from the replay (one per instance)."""

    async def markets(self) -> list[dict[str, Any]]: ...

    async def order_book(self, symbol: str) -> Any: ...

    async def token(self) -> Any: ...

    def on_client(self, client: ReplayClient) -> None: ...


async def _no_throttle(*_args: object) -> None:
    return None


class ReplayClient(Client):  # type: ignore[misc]  # ccxt is untyped
    """ccxt WebSocket client without a connection: frames are injected by the replay."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sent: list[object] = []
        self._closed = False

    def connect(self, session: object, backoff_delay: float = 0) -> Any:
        if not self.connected.done():
            self.connecting = False
            self.isConnected = True
            self.connected.resolve(self.url)
            self.on_connected_callback(self)
        return self.connected

    async def send(self, message: object) -> None:
        self.sent.append(message)

    def closed(self) -> bool:
        return self._closed

    async def aiohttp_close(self) -> None:
        self._closed = True

    def inject(self, message: object) -> None:
        """Hand a recorded frame to ccxt, as the network client would."""
        self.on_message_callback(self, message)

    def drop(self, error: Exception) -> None:
        """Replay a lost connection: ccxt rejects every pending watcher with ``error``."""
        if not self._closed:
            self.on_error(error)


class ReplayMixin:
    """First class of a replayed ccxt instance; ``_arb_replay`` is set by the replay."""

    _arb_replay: ReplaySource | None = None

    def _replay_source(self) -> ReplaySource:
        source = self._arb_replay
        if source is None:
            raise RuntimeError("replayed ccxt instance without a replay source")
        return source

    def open(self, lazy: bool = False) -> None:
        exchange: Any = self
        exchange.closed_by_user = False
        if exchange.asyncio_loop is None:
            exchange.asyncio_loop = asyncio.get_running_loop()
            if exchange.throttler is not None:
                exchange.throttler.loop = exchange.asyncio_loop

    def client(self, url: str) -> Any:
        exchange: Any = self
        self.open()
        exchange.clients = exchange.clients or {}
        client = exchange.clients.get(url)
        if client is None:
            client = ReplayClient(
                url,
                exchange.route_message,
                exchange.on_error,
                exchange.on_close,
                exchange.on_connected,
                {
                    "asyncio_loop": exchange.asyncio_loop,
                    "verbose": False,
                    "throttle": _no_throttle,
                    "log": exchange.log,
                },
            )
            exchange.clients[url] = client
            self._replay_source().on_client(client)
        return client

    async def load_markets(self, reload: bool = False, params: Any = None) -> Any:
        exchange: Any = self
        self.open()
        if not exchange.markets:
            exchange.set_markets(await self._replay_source().markets())
        return exchange.markets

    async def fetch_order_book(
        self, symbol: str, limit: int | None = None, params: Any = None
    ) -> Any:
        return await self._replay_source().order_book(symbol)

    async def public_post_bullet_public(self, params: Any = None) -> Any:
        return await self._replay_source().token()

    async def _arb_pace_subscription(self) -> None:
        # fixes.CoinbaseSpotFixes spaces subscriptions in real time; the recording already
        # holds the frames in the order that pacing gave, on the replay clock.
        return None

    async def close(self, clean_instance_data: bool = False) -> None:
        exchange: Any = self
        exchange.closed_by_user = True
        await exchange.close_ws_clients()
