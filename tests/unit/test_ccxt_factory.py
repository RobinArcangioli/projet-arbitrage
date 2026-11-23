"""The real ccxt.pro factory, without any network access."""

from __future__ import annotations

from typing import Any

import pytest

from arbitrage.connectors.ccxt_connector import make_ccxt_factory
from arbitrage.connectors.exchanges import BINANCE, PROFILES


async def test_factory_builds_public_only_spot_instances() -> None:
    factory = make_ccxt_factory(BINANCE.ccxt_id, BINANCE.ccxt_options, rest_timeout_s=7)
    exchange: Any = factory(lambda *_: None)
    other: Any = factory(lambda *_: None)
    try:
        assert exchange.id == "binance"
        assert not exchange.apiKey
        assert not exchange.secret
        assert exchange.enableRateLimit is True
        assert exchange.timeout == 7000
        assert exchange.timeout_on_exit == 1000
        assert exchange.options["defaultType"] == "spot"
        assert exchange.options["watchOrderBookRate"] == "100"
        # Options are deep-copied: ccxt mutates them at runtime.
        assert exchange.options["fetchMarkets"] is not other.options["fetchMarkets"]
    finally:
        await exchange.close()
        await other.close()


async def test_factory_taps_every_routed_frame() -> None:
    received: list[tuple[object, str]] = []
    factory = make_ccxt_factory(BINANCE.ccxt_id, BINANCE.ccxt_options, rest_timeout_s=7)
    exchange: Any = factory(lambda message, connection: received.append((message, connection)))
    try:
        frame = {"result": None, "id": 999}  # a subscription ack with no pending request
        exchange.route_message(client=_FakeClient(), message=frame)
        assert received == [(frame, _FakeClient.url)]  # with the receiving connection
    finally:
        await exchange.close()


class _FakeClient:
    url = "wss://stream.binance.com:9443/ws/0"
    subscriptions: dict[str, Any] = {}  # noqa: RUF012 - read-only test double
    futures: dict[str, Any] = {}  # noqa: RUF012

    def resolve(self, *_: Any) -> None:
        return None


@pytest.mark.parametrize("profile", list(PROFILES.values()), ids=lambda p: p.ccxt_id)
def test_profiles_cite_official_docs(profile: Any) -> None:
    assert profile.docs
    assert all(url.startswith("https://") for url in profile.docs)
