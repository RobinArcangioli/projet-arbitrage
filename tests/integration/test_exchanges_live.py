"""Live tests against the public market data of every exchange enabled in the shipped
configuration, for the server named by ARB_SERVER (every server when it is not set;
network required; excluded and suspended exchanges are not contacted). Excluded from
``make test``; run with ``make test-live`` (or ``make vps-test-live`` from the test
server)."""

from __future__ import annotations

import asyncio
import statistics
from decimal import Decimal
from typing import Any

import pytest

from arbitrage.clock import SystemClock
from arbitrage.config import ConnectorSection, ExchangeId, load_config
from arbitrage.connectors.ccxt_connector import CcxtConnector, make_ccxt_factory
from arbitrage.connectors.exchanges import PROFILES, ExchangeProfile
from arbitrage.models import ConnectorEventKind, InvalidationReason
from tests.helpers import SHIPPED_CONFIG, RecordingSink, wait_until

pytestmark = pytest.mark.live

CONFIG = load_config(SHIPPED_CONFIG)
# Every monitored market of the shipped configuration.
SYMBOLS = tuple(CONFIG.symbols)
# Markets that an exchange does not list (checked on 2026-12-04, Bullish, Gate EU and Bybit
# EU on 2026-12-05), or that the configuration skips there (exchanges.<id>.skip_assets, D31): not
# monitored there (docs/DECISIONS.md D21). The test fails when this changes, so that the
# README is updated.
NOT_LISTED = {
    ExchangeId.BULLISH: {f"{asset}/USDC" for asset in ("BNB", "TAO", "ADA", "ARB", "LINK", "NEAR")},
    ExchangeId.BYBIT: {"TAO/USDC"},
    ExchangeId.BYBITEU: {"TAO/USDC"},
    ExchangeId.BITSTAMP: {
        f"{asset}/USDC"
        for asset in ("BNB", "TRX", "LINK", "TAO", "SUI", "NEAR", "ADA", "AVAX", "ARB")
    },
    ExchangeId.KRAKEN: {f"{asset}/USDC" for asset in ("TRX", "TAO", "SUI", "NEAR", "ARB")},
    ExchangeId.COINBASE: {"TRX/USDC"},
}
# Native ids the unified symbols must resolve to (symbol normalisation).
BTC_MARKET_IDS = {
    ExchangeId.BINANCE: "BTCUSDC",
    ExchangeId.OKX: "BTC-USDC",
    ExchangeId.BYBIT: "BTCUSDC",
    ExchangeId.PHEMEX: "sBTCUSDC",
    ExchangeId.MEXC: "BTCUSDC",
    ExchangeId.KUCOIN: "BTC-USDC",
    ExchangeId.BITSTAMP: "btcusdc",
    ExchangeId.KRAKEN: "XBTUSDC",
    ExchangeId.COINBASE: "BTC-USDC",
    ExchangeId.WHITEBIT: "BTC_USDC",
    ExchangeId.BULLISH: "BTCUSDC",
    ExchangeId.GATEEU: "BTC_USDC",
    ExchangeId.BYBITEU: "BTCUSDC",
}
ENABLED_PROFILES = [PROFILES[exchange] for exchange in CONFIG.enabled_exchanges]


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
        crossed_book_self_corrects=profile.crossed_book_self_corrects,
        skipped_symbols=CONFIG.skipped_symbols(profile.exchange),
    )


def _listed(exchange: ExchangeId) -> set[str]:
    return set(SYMBOLS) - NOT_LISTED.get(exchange, set())


def _all_books_seen(sink: RecordingSink, exchange: ExchangeId, min_updates: int) -> bool:
    return {u.book.symbol for u in sink.updates} == _listed(exchange) and len(
        sink.updates
    ) >= min_updates


@pytest.mark.parametrize("profile", ENABLED_PROFILES, ids=lambda p: p.ccxt_id)
async def test_books_are_received_and_consistent(profile: ExchangeProfile) -> None:
    sink = RecordingSink()
    connector = _connector(profile, sink)
    await connector.start()
    try:
        await wait_until(lambda: _all_books_seen(sink, profile.exchange, 30), within_s=60)
    finally:
        await connector.stop()

    unavailable = sink.events_of(ConnectorEventKind.SYMBOL_UNAVAILABLE)
    assert {e.reason for e in unavailable} <= {InvalidationReason.NOT_LISTED}
    assert {e.symbol for e in unavailable} == NOT_LISTED.get(profile.exchange, set())
    assert {m.symbol for m in sink.markets} == _listed(profile.exchange)

    assert {m.symbol: m.market_id for m in sink.markets}["BTC/USDC"] == BTC_MARKET_IDS[
        profile.exchange
    ]
    # MEXC publishes "min order quantity" (baseSizePrecision) 0 for some markets (SUI, ARB
    # on 2026-11-26): no minimum quantity, the minimum order amount still applies.
    # https://www.mexc.com/api-docs/spot-v3/market-data-endpoints/exchange-information
    assert all(m.min_amount is None or m.min_amount >= 0 for m in sink.markets)
    # A side may briefly hold fewer levels than requested when the exchange deletes levels
    # faster than it publishes the next ones (seen once, on Bitfinex before its exclusion).
    assert max(min(len(u.book.bids), len(u.book.asks)) for u in sink.updates) == 20
    for update in sink.updates:
        book = update.book
        assert not book.is_crossed
        assert 0 < len(book.bids) <= 20
        assert 0 < len(book.asks) <= 20
        if not update.first_after_sync:
            # Required by the delayed-stream check (D18). The first book of a sync may come
            # from a REST snapshot without event time.
            assert book.exchange_ts_ms is not None
    assert sink.raw, "raw frames should have been tapped"
    # A crossed book that the exchange documents as transient (Bitstamp) is not a problem.
    transient = {InvalidationReason.CROSSED_BOOK} if profile.crossed_book_self_corrects else set()
    problems = [
        e
        for e in sink.events
        if (e.kind is ConnectorEventKind.RESYNC and e.reason not in transient)
        or (
            e.kind is ConnectorEventKind.DISCONNECTED and e.reason is not InvalidationReason.STOPPED
        )
    ]
    assert problems == []


async def test_prices_agree_across_exchanges() -> None:
    """Catches scaling or mapping errors (Phemex scaled integers): every exchange's mid
    price must be within 1 % of the median across exchanges."""
    sinks = {p.exchange: RecordingSink() for p in ENABLED_PROFILES}
    connectors = [_connector(p, sinks[p.exchange]) for p in ENABLED_PROFILES]
    await asyncio.gather(*(c.start() for c in connectors))
    try:
        await wait_until(
            lambda: all(_all_books_seen(s, e, 3) for e, s in sinks.items()), within_s=60
        )
    finally:
        await asyncio.gather(*(c.stop() for c in connectors))

    for symbol in SYMBOLS:
        mids: dict[ExchangeId, Decimal] = {}
        for exchange, sink in sinks.items():
            if symbol not in _listed(exchange):
                continue
            book = next(u.book for u in reversed(sink.updates) if u.book.symbol == symbol)
            mids[exchange] = (book.bids[0].price + book.asks[0].price) / 2
        median = statistics.median(mids.values())
        deviations: dict[str, Any] = {e.value: abs(m / median - 1) for e, m in mids.items()}
        assert all(d < Decimal("0.01") for d in deviations.values()), (symbol, mids)
