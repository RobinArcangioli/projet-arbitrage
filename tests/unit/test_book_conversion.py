from __future__ import annotations

from decimal import Decimal

import pytest

from arbitrage.connectors.ccxt_connector import MalformedBookError, book_from_ccxt, to_decimal
from tests.helpers import ccxt_book


def _convert(raw: dict[str, object], depth: int = 20) -> object:
    return book_from_ccxt(
        raw,
        exchange="binance",
        symbol="BTC/USDT",
        depth=depth,
        received_mono_ns=5,
        received_utc_ns=7,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.1, "0.1"),  # Decimal(0.1) would be 0.1000000000000000055511151231257827...
        (61390.01, "61390.01"),
        (0.00012345, "0.00012345"),
        (97000.0, "97000.0"),
        (3, "3"),
        ("1234.5678", "1234.5678"),
    ],
)
def test_to_decimal_is_exact(value: object, expected: str) -> None:
    result = to_decimal(value)
    assert result == Decimal(expected)
    assert str(result) == expected


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "NaN", "abc", True, None, [1]])
def test_to_decimal_rejects_invalid(value: object) -> None:
    with pytest.raises(MalformedBookError):
        to_decimal(value)


def test_conversion_keeps_order_metadata_and_truncates_depth() -> None:
    raw = ccxt_book(
        bids=[(100.2, 1.5), (100.1, 2.0), (100.0, 3.0)],
        asks=[(100.3, 0.1), (100.4, 0.2), (100.5, 0.3)],
        timestamp=1_700_000_000_123,
        nonce=42,
    )
    book = book_from_ccxt(
        raw,
        exchange="binance",
        symbol="BTC/USDT",
        depth=2,
        received_mono_ns=5,
        received_utc_ns=7,
    )
    assert [lvl.price for lvl in book.bids] == [Decimal("100.2"), Decimal("100.1")]
    assert [lvl.amount for lvl in book.asks] == [Decimal("0.1"), Decimal("0.2")]
    assert book.exchange_ts_ms == 1_700_000_000_123
    assert book.sequence == 42
    assert (book.received_mono_ns, book.received_utc_ns) == (5, 7)
    assert all(isinstance(lvl.price, Decimal) for lvl in (*book.bids, *book.asks))


def test_levels_with_extra_fields_are_accepted() -> None:
    raw = {"bids": [[100.0, 1.0, 3]], "asks": [[101.0, 1.0, 1]], "timestamp": None}
    book = book_from_ccxt(
        raw, exchange="x", symbol="BTC/USDT", depth=5, received_mono_ns=0, received_utc_ns=0
    )
    assert book.exchange_ts_ms is None
    assert book.sequence is None


def test_empty_sides_are_accepted() -> None:
    book = book_from_ccxt(
        ccxt_book([], []),
        exchange="x",
        symbol="BTC/USDT",
        depth=5,
        received_mono_ns=0,
        received_utc_ns=0,
    )
    assert book.bids == ()
    assert book.asks == ()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (ccxt_book([(100.0, 1.0), (101.0, 1.0)], [(102.0, 1.0)]), "strictly sorted"),
        (ccxt_book([(100.0, 1.0)], [(102.0, 1.0), (101.0, 1.0)]), "strictly sorted"),
        (ccxt_book([(100.0, 1.0), (100.0, 2.0)], [(102.0, 1.0)]), "strictly sorted"),
        (ccxt_book([(100.0, 0.0)], [(102.0, 1.0)]), "non-positive"),
        (ccxt_book([(-1.0, 1.0)], [(102.0, 1.0)]), "non-positive"),
        ({"bids": [[100.0]], "asks": []}, "invalid level"),
        ({"bids": None, "asks": []}, "side missing"),
        ({"asks": []}, "side missing"),
    ],
)
def test_malformed_books_are_rejected(raw: dict[str, object], message: str) -> None:
    with pytest.raises(MalformedBookError, match=message):
        _convert(raw)
