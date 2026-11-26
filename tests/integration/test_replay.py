"""Replay of a real recording through the production pipeline (section 9).

``tests/fixtures/recording_6x3_20s.jsonl.gz`` was recorded on the VPS on 2026-11-26 with
``make vps-record DURATION=20 ARGS="--exchanges binance okx bybit phemex mexc kucoin
--assets BTC ETH SOL"``: 20 s of the six exchanges, BTC, ETH and SOL against USDT, in
recording format 2 (KuCoin's connection token included, docs/DECISIONS.md D23). Re-record
it the same way after a ccxt upgrade that changes the parsed structures, or a change of
the connections an exchange uses (D22: one Binance connection).

* the replay rebuilds every live book identically;
* a frame removed from a Binance stream is a sequence gap: the connector resyncs the book;
* a known scenario (Binance BTC prices lowered by 2 %) gives exactly one opportunity and
  two Telegram messages, marked REPLAY (``test_storage_db.py`` checks the database row).
  Lowered rather than raised: buying on Binance and selling on OKX uses Binance's asks and
  OKX's bids, which always hold more than the 5,000 USDT reference size in this
  recording. Binance's 20 best BTC bids held about 4,000 USDT for a moment, which makes
  the pair not evaluable and closes the opportunity.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

from arbitrage.config import load_config, load_fees
from arbitrage.engine.types import CloseReason
from arbitrage.replay.backtest import REPLAY_PREFIX, Backtest, BacktestResult, ReplayOptions
from arbitrage.replay.recording import Record, iter_records, write_records
from arbitrage.replay.report import BacktestReport
from arbitrage.storage.writer import ConnectFn
from tests.helpers import REPO_ROOT, SHIPPED_CONFIG, FakeTelegram

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "recording_6x3_20s.jsonl.gz"
SCENARIO_FACTOR = Decimal("0.98")


async def replay(recording: Path = FIXTURE, **options: Any) -> BacktestResult:
    config = load_config(SHIPPED_CONFIG)
    fees = load_fees(config, SHIPPED_CONFIG)
    return await Backtest(config, fees, recording, ReplayOptions(**options)).run()


def derived(tmp_path: Path, change: Callable[[Iterator[Record]], Iterator[Record]]) -> Path:
    """A copy of the fixture changed record by record."""
    path = tmp_path / "derived.jsonl.gz"
    write_records(path, change(iter_records(FIXTURE)))
    return path


def is_binance_btc_depth(record: Record) -> bool:
    message = record.get("j")
    return (
        record["k"] == "ws"
        and record.get("x") == "binance"
        and isinstance(message, dict)
        and message.get("e") == "depthUpdate"
        and message.get("s") == "BTCUSDT"
    )


def is_binance_btc_snapshot(record: Record) -> bool:
    return record["k"] == "rest" and record.get("x") == "binance" and record["s"] == "BTC/USDT"


# -- books ----------------------------------------------------------------------------


async def test_replay_rebuilds_every_live_book_identically() -> None:
    result = await replay()

    # 6 exchanges x 3 symbols.
    assert len(result.books) == 18
    for (exchange, symbol), check in result.books.items():
        assert check.live > 0, (exchange, symbol)
        assert check.identical, (exchange, symbol, check)
    for exchange, feed in result.feeds.items():
        assert feed.frames > 0, exchange
        assert feed.dropped_between_sessions == feed.dropped_no_connection == 0, exchange
        assert feed.handler_errors == feed.forced_session_ends == 0, exchange
    connected = {(x, "connected", ""): 1 for x in result.config.enabled_exchanges}
    stopped = {(x, "disconnected", "stopped"): 1 for x in result.config.enabled_exchanges}
    assert result.replay_events == {**connected, **stopped}
    assert result.stats.live_events == result.replay_events

    report = BacktestReport.build(result)
    assert report.books_identical == (18, 18)
    text = report.to_text()
    assert "Books: 18/18 rebuilt identical to the live run" in text
    assert "Connector incidents: live none; replay none" in text
    assert "Telegram: disabled" in text
    # Every ordered pair of the 6 exchanges was evaluated (6 x 5 x 3 symbols).
    assert len(result.best_spreads) == 90
    assert "Best net spread observed per pair" in text
    assert "... and 80 more pairs" in text


# -- sequence gap ---------------------------------------------------------------------


def without_one_binance_btc_update(records: Iterator[Record]) -> Iterator[Record]:
    """Drops the 20th Binance BTC/USDT depth update received after the REST snapshot."""
    synced, seen = False, 0
    for record in records:
        if is_binance_btc_snapshot(record):
            synced = True
        elif synced and is_binance_btc_depth(record):
            seen += 1
            if seen == 20:
                continue
        yield record


async def test_a_missing_update_is_a_sequence_gap_and_the_book_is_resynced(
    tmp_path: Path,
) -> None:
    only_binance_btc: dict[str, Any] = {"exchanges": ("binance",), "symbols": ("BTC/USDT",)}
    intact = await replay(FIXTURE, **only_binance_btc)
    assert intact.books[("binance", "BTC/USDT")].identical
    assert not any(kind == "resync" for (_x, kind, _r) in intact.replay_events)

    gap = await replay(derived(tmp_path, without_one_binance_btc_update), **only_binance_btc)
    # ccxt sees U != previous u + 1 and raises ChecksumError; the connector resyncs the
    # book (Binance: GapRecovery.BOOK) instead of using it.
    assert gap.replay_events[("binance", "resync", "sequence_gap")] == 1
    assert gap.feeds["binance"].handler_errors == 0
    check = gap.books[("binance", "BTC/USDT")]
    assert 0 < check.matched < check.live  # no book after the gap was taken as valid
    text = BacktestReport.build(gap).to_text()
    assert "Books: 0/1 rebuilt DIFFERENT" in text
    assert "replay 1 resync/sequence_gap" in text


# -- known scenario -------------------------------------------------------------------


def _scaled(value: Any) -> Any:
    scaled = Decimal(str(value)) * SCENARIO_FACTOR
    return str(scaled) if isinstance(value, str) else float(scaled)


def _scale_levels(levels: list[list[Any]]) -> list[list[Any]]:
    return [[_scaled(level[0]), *level[1:]] for level in levels]


def binance_btc_two_percent_lower(records: Iterator[Record]) -> Iterator[Record]:
    """Every Binance BTC/USDT price (REST snapshot and WebSocket updates) times 0.98."""
    for record in records:
        if is_binance_btc_depth(record):
            message = dict(record["j"])
            message["b"], message["a"] = _scale_levels(message["b"]), _scale_levels(message["a"])
            record = {**record, "j": message}
        elif is_binance_btc_snapshot(record) and "r" in record:
            snapshot = dict(record["r"])
            snapshot["bids"] = _scale_levels(snapshot["bids"])
            snapshot["asks"] = _scale_levels(snapshot["asks"])
            record = {**record, "r": snapshot}
        yield record


SCENARIO_OPTIONS: dict[str, Any] = {
    "exchanges": ("binance", "okx"),
    "symbols": ("BTC/USDT",),
    "verify_books": False,  # the Binance books are no longer the recorded ones
}


def scenario_recording(tmp_path: Path) -> Path:
    return derived(tmp_path, binance_btc_two_percent_lower)


def check_scenario(result: BacktestResult, api: FakeTelegram) -> None:
    """One opportunity, buy on Binance and sell on OKX, open until the recording ends."""
    (run,) = result.runs
    assert len(run.collector.opened) == 1
    (closed,) = run.collector.closed
    assert (closed.key.buy_exchange, closed.key.sell_exchange) == ("binance", "okx")
    assert closed.reason is CloseReason.SHUTDOWN
    assert closed.threshold_bps == result.config.detection.min_net_profit_bps
    assert closed.max_net_bps > 150  # about 2 % minus fees and rebalancing
    assert run.alerts == {"opportunity_open": 1, "opportunity_close": 1}

    opened, closing = api.sent
    assert opened.startswith(REPLAY_PREFIX + "🟢 ARB OPEN BTC | net +1.")
    assert closing.startswith(REPLAY_PREFIX + "⚪ ARB CLOSED BTC | Binance → OKX")
    assert result.telegram_sent == 2

    data = BacktestReport.build(result).to_json()
    (threshold,) = data["thresholds"]
    assert threshold["opportunities"] == 1
    assert threshold["ended_with_recording"] == 1
    assert [pair["pair"] for pair in threshold["pairs"]] == [str(closed.key)]
    (row,) = threshold["opportunity_list"]
    assert (row["buy"], row["sell"], row["ended_with_recording"]) == ("binance", "okx", True)
    best, reverse = data["best_net_spreads"]  # both directions of the only pair
    assert (best["buy"], best["sell"]) == ("binance", "okx")
    assert Decimal(best["net_bps"]) == closed.max_net_bps
    assert (reverse["buy"], reverse["sell"]) == ("okx", "binance")
    assert Decimal(reverse["net_bps"]) < -200


async def run_scenario(tmp_path: Path, database: ConnectFn | None = None) -> BacktestResult:
    api = FakeTelegram()
    result = await replay(
        scenario_recording(tmp_path), telegram=api, database=database, **SCENARIO_OPTIONS
    )
    check_scenario(result, api)
    return result


async def test_known_scenario_gives_one_opportunity_and_two_telegram_messages(
    tmp_path: Path,
) -> None:
    await run_scenario(tmp_path)


async def test_without_telegram_the_alerts_are_only_counted(tmp_path: Path) -> None:
    result = await replay(scenario_recording(tmp_path), **SCENARIO_OPTIONS)
    (run,) = result.runs
    assert run.alerts == {"opportunity_open": 1, "opportunity_close": 1}
    assert result.telegram_sent is None
    assert "Telegram: disabled" in BacktestReport.build(result).to_text()


async def test_thresholds_are_compared_in_one_pass(tmp_path: Path) -> None:
    result = await replay(
        scenario_recording(tmp_path),
        thresholds_bps=(Decimal(10), Decimal(1000)),
        **SCENARIO_OPTIONS,
    )
    low, high = result.runs
    assert (low.threshold_bps, len(low.collector.closed)) == (Decimal(10), 1)
    assert (high.threshold_bps, len(high.collector.closed)) == (Decimal(1000), 0)
    assert high.alerts == {}
    text = BacktestReport.build(result).to_text()
    assert "10.0 bps" in text
    assert "1000.0 bps" in text
    assert "Thresholds under" not in text  # 5 USDT on 5000 USDT: 10 bps


async def test_thresholds_below_the_min_profit_are_flagged(tmp_path: Path) -> None:
    result = await replay(
        scenario_recording(tmp_path), thresholds_bps=(Decimal(0), Decimal(10)), **SCENARIO_OPTIONS
    )
    low, high = result.runs
    assert len(low.collector.closed) == len(high.collector.closed) == 1
    text = BacktestReport.build(result).to_text()
    assert (
        "Thresholds under 10.0 bps act as about 10.0 bps: an opportunity also needs"
        " min_net_profit_usdt (5.00 USDT) at the reference size." in text
    )
