"""Live tests against the public market data of every supported exchange (network
required). Excluded from ``make test``; run with ``make test-live`` (or ``make
vps-test-live`` from the test server)."""

from __future__ import annotations

import asyncio
import statistics
from decimal import Decimal
from typing import Any

import pytest

from arbitrage.clock import SystemClock
from arbitrage.config import ConnectorSection, ExchangeId
from arbitrage.connectors.ccxt_connector import CcxtConnector, make_ccxt_factory
from arbitrage.connectors.exchanges import PROFILES, ExchangeProfile
from arbitrage.models import ConnectorEventKind, InvalidationReason
from tests.helpers import RecordingSink, wait_until

pytestmark = pytest.mark.live

SYMBOLS = ("BTC/USDT", "ETH/USDT", "SOL/USDT")
# Native ids the unified symbols must resolve to (symbol normalisation).
BTC_MARKET_IDS = {
    ExchangeId.BINANCE: "BTCUSDT",
    ExchangeId.OKX: "BTC-USDT",
    ExchangeId.BYBIT: "BTCUSDT",
    ExchangeId.PHEMEX: "sBTCUSDT",
    ExchangeId.MEXC: "BTCUSDT",
    ExchangeId.BITFINEX: "tBTCUST",
}
# Bitfinex book messages carry no event time (ccxt does not enable the TIMESTAMP flag).
WITHOUT_EXCHANGE_TIME = {ExchangeId.BITFINEX}


def _connector(profile: ExchangeProfile, sink: RecordingSink) -> CcxtConnector:
    return CcxtConnector(
        exchange=profile.exchange.value,
        symbols=SYMBOLS,
        depth=20,
        settings=ConnectorSection(),
        factory=make_ccxt_factory(
            profile.ccxt_id, profile.ccxt_options, rest_timeout_s=10, mixins=profile.ccxt_mixins
        ),
        sink=sink,
        clock=SystemClock(),
        watch_limit=profile.watch_limit,
        gap_recovery=profile.gap_recovery,
        guard=profile.guard,
    )


def _all_books_seen(sink: RecordingSink, min_updates: int) -> bool:
    return {u.book.symbol for u in sink.updates} == set(SYMBOLS) and len(
        sink.updates
    ) >= min_updates


@pytest.mark.parametrize("profile", list(PROFILES.values()), ids=lambda p: p.ccxt_id)
async def test_books_are_received_and_consistent(profile: ExchangeProfile) -> None:
    sink = RecordingSink()
    connector = _connector(profile, sink)
    await connector.start()
    try:
        await wait_until(lambda: _all_books_seen(sink, 30), within_s=60)
    finally:
        await connector.stop()

    assert {m.symbol: m.market_id for m in sink.markets}["BTC/USDT"] == BTC_MARKET_IDS[
        profile.exchange
    ]
    assert all(m.min_amount is None or m.min_amount > 0 for m in sink.markets)
    # A side may briefly hold fewer levels than requested when the exchange deletes levels
    # faster than it publishes the next ones (seen once on Bitfinex, checksum valid).
    assert max(min(len(u.book.bids), len(u.book.asks)) for u in sink.updates) == 20
    for update in sink.updates:
        book = update.book
        assert not book.is_crossed
        assert 0 < len(book.bids) <= 20
        assert 0 < len(book.asks) <= 20
        if profile.exchange not in WITHOUT_EXCHANGE_TIME and not update.first_after_sync:
            # The first book of a sync may come from a REST snapshot without event time.
            assert book.exchange_ts_ms is not None
    assert sink.raw, "raw frames should have been tapped"
    problems = [
        e
        for e in sink.events
        if e.kind is ConnectorEventKind.RESYNC
        or (
            e.kind is ConnectorEventKind.DISCONNECTED and e.reason is not InvalidationReason.STOPPED
        )
    ]
    assert problems == []


async def test_prices_agree_across_exchanges() -> None:
    """Catches scaling or mapping errors (Phemex scaled integers, Bitfinex UST alias):
    every exchange's mid price must be within 1 % of the median across exchanges."""
    sinks = {p.exchange: RecordingSink() for p in PROFILES.values()}
    connectors = [_connector(p, sinks[p.exchange]) for p in PROFILES.values()]
    await asyncio.gather(*(c.start() for c in connectors))
    try:
        await wait_until(lambda: all(_all_books_seen(s, 3) for s in sinks.values()), within_s=60)
    finally:
        await asyncio.gather(*(c.stop() for c in connectors))

    for symbol in SYMBOLS:
        mids: dict[ExchangeId, Decimal] = {}
        for exchange, sink in sinks.items():
            book = next(u.book for u in reversed(sink.updates) if u.book.symbol == symbol)
            mids[exchange] = (book.bids[0].price + book.asks[0].price) / 2
        median = statistics.median(mids.values())
        deviations: dict[str, Any] = {e.value: abs(m / median - 1) for e, m in mids.items()}
        assert all(d < Decimal("0.01") for d in deviations.values()), (symbol, mids)
