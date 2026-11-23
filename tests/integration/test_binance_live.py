"""Live smoke test against Binance public market data (network required).

Excluded from ``make test``; run with ``make test-live``.
"""

from __future__ import annotations

import pytest

from arbitrage.clock import SystemClock
from arbitrage.config import ConnectorSection
from arbitrage.connectors.ccxt_connector import CcxtConnector, make_ccxt_factory
from arbitrage.connectors.exchanges import BINANCE
from tests.helpers import RecordingSink, wait_until

pytestmark = pytest.mark.live

SYMBOLS = ("BTC/USDT", "ETH/USDT", "SOL/USDT")


async def test_binance_books_are_received_and_consistent() -> None:
    sink = RecordingSink()
    connector = CcxtConnector(
        exchange="binance",
        symbols=SYMBOLS,
        depth=20,
        settings=ConnectorSection(),
        factory=make_ccxt_factory(BINANCE.ccxt_id, BINANCE.ccxt_options, rest_timeout_s=10),
        sink=sink,
        clock=SystemClock(),
        watch_limit=BINANCE.watch_limit,
    )
    await connector.start()
    try:
        await wait_until(
            lambda: (
                {u.book.symbol for u in sink.updates} == set(SYMBOLS) and len(sink.updates) > 30
            ),
            within_s=60,
        )
    finally:
        await connector.stop()

    for update in sink.updates:
        book = update.book
        assert not book.is_crossed
        assert len(book.bids) == len(book.asks) == 20
        if not update.first_after_sync:
            # The first book of a sync may come straight from the REST snapshot, which
            # carries no event time; every WebSocket diff event has one (field E).
            assert book.exchange_ts_ms is not None
        assert book.sequence is not None
    assert sink.raw, "raw frames should have been tapped"
