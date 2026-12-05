"""Pure parts of scripts/run_report.py (the queries themselves run against the live stack)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from scripts import run_report as rr

NOW = datetime(2026, 11, 26, 5, 41, 38, 500000, tzinfo=UTC)


# -- window ---------------------------------------------------------------------------


def test_window_from_iso_times() -> None:
    window = rr.Window.parse("2026-11-25T17:41:38Z", "2026-11-26T05:41:38Z", NOW)
    assert window.seconds == 12 * 3600
    assert window.range == "[43200s]"
    assert rr.iso(window.start) == "2026-11-25T17:41:38Z"


def test_window_start_as_a_duration_before_the_end() -> None:
    window = rr.Window.parse("12h", "now", NOW)
    assert rr.iso(window.end) == "2026-11-26T05:41:38Z"  # whole seconds
    assert rr.iso(window.start) == "2026-11-25T17:41:38Z"
    assert rr.Window.parse("30m", "2026-11-25T18:00:00+01:00", NOW).seconds == 1800


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ("2026-11-25T17:41:38", "now", "no time zone"),
        ("yesterday", "now", "not a time"),
        ("now", "now", "the window is empty"),
        ("2026-11-26T06:00:00Z", "2026-11-26T05:00:00Z", "the window is empty"),
    ],
)
def test_invalid_windows(start: str, end: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        rr.Window.parse(start, end, NOW)


# -- counters -------------------------------------------------------------------------


def points(*values: float, start: float = 100.0) -> list[tuple[float, float]]:
    return [(start + 5 * i, value) for i, value in enumerate(values)]


def test_counter_increase_from_a_baseline() -> None:
    assert rr.counter_increase(points(12, 15, 15, 20), baseline=10) == (10, [])


def test_a_series_created_in_the_window_counts_in_full() -> None:
    # increase() would give 0 here: the series appeared with value 1 and never changed.
    assert rr.counter_increase(points(1, 1, 1), baseline=None) == (1, [])


def test_a_lower_value_is_a_reset() -> None:
    assert rr.counter_increase(points(105, 110, 3, 8), baseline=100) == (10 + 8, [2])


def test_a_restart_time_resets_a_series_already_past_its_old_value() -> None:
    # Old process: 2 reconnections; the new one has 3 by its first scrape at t=110.
    assert rr.counter_increase(points(2, 3, start=105.0), 2, restarts=[110.0]) == (3, [1])
    # Restarted just before the window: its first sample counts in full.
    assert rr.counter_increase(points(1, 1), baseline=1, restarts=[100.0]) == (1, [0])
    # A restart after the series' last sample changes nothing.
    assert rr.counter_increase(points(5, 6), baseline=4, restarts=[200.0]) == (2, [])


def test_group_sums_per_label_combination() -> None:
    values: dict[rr.Labels, float] = {
        (("exchange", "okx"), ("symbol", "BTC/USDC")): 2.0,
        (("exchange", "okx"), ("symbol", "ETH/USDC")): 3.0,
        (("exchange", "mexc"), ("symbol", "BTC/USDC")): 1.0,
    }
    assert rr.group(values, "exchange") == {("okx",): 5.0, ("mexc",): 1.0}
    assert rr.labels_key({"__name__": "x", "job": "engine", "exchange": "okx"}) == (
        ("exchange", "okx"),
    )


def test_prometheus_numbers() -> None:
    assert rr.number("0.25") == 0.25
    assert rr.number("NaN") is None
    assert rr.number("+Inf") is None


# -- formatting -----------------------------------------------------------------------


def test_formats() -> None:
    assert rr.fmt_duration(43203) == "12h 00m 03s"
    assert rr.fmt_duration(339) == "5m 39s"
    assert rr.fmt_duration(12.34) == "12.3 s"
    assert rr.fmt_ms(0.1714) == "171 ms"
    assert rr.fmt_us(0.000538) == "538 µs"
    assert rr.fmt_pct(0.98507) == "98.51 %"
    assert rr.fmt_count(92190.4) == "92,190"
    assert rr.fmt_bps("-0.85") == "-0.85"
    assert rr.fmt_bps("") == "-"
    assert rr.fmt_time("2026-11-25 17:42:25.123+00") == "11-25 17:42:25"
    assert rr.fmt_ms(None) == rr.fmt_pct(None) == rr.fmt_time("") == "-"


def test_table_aligns_numbers_right_and_text_left() -> None:
    text = rr.table(["exchange", "valid", "range"], [["okx", "100.00 %", "[10 : 12.5]"]])
    assert text.splitlines() == [
        "  exchange     valid  range",
        "  okx       100.00 %  [10 : 12.5]",
    ]
    assert rr.table(["a"], []) == "  (none)"


# -- logs -----------------------------------------------------------------------------


def test_log_summary() -> None:
    lines = [
        '{"event":"book_synced","level":"info","exchange":"okx",'
        '"timestamp":"2026-11-25T17:41:45Z"}',
        '{"event":"connector_disconnected","level":"warning","exchange":"bitfinex",'
        '"reason":"sequence_gap","timestamp":"2026-11-25T17:42:17Z"}',
        '{"event":"rest_failed","level":"warning","exchange":"binance",'
        '"detail":"binance GET https://api.binance.com/api/v3/depth 429 Too Many Requests",'
        '"timestamp":"2026-11-25T18:00:00Z"}',
        '{"event":"book_synced","level":"info","exchange":"mexc","sequence":87637319211,'
        '"price":"418.5","timestamp":"2026-11-25T18:01:00Z"}',
        "Traceback (most recent call last):",
        "",
    ]
    summary = rr.summarize_logs(lines)
    assert summary.lines == 5
    assert (summary.first, summary.last) == ("2026-11-25T17:41:45Z", "2026-11-25T18:01:00Z")
    assert summary.levels == {"info": 2, "warning": 2, "?": 1}
    assert summary.unparsed == 1
    assert summary.warnings[("warning", "connector_disconnected", "bitfinex", "sequence_gap")] == 1
    assert summary.rate_limits == {"binance": 1}  # not the 418.5 price
    assert "429 Too Many Requests" in summary.rate_limit_examples[0]


@pytest.mark.parametrize(
    "message",
    [
        "okx 50011 Rate limit reached",
        "bitfinex ERR_RATE_LIMIT",
        "bybit Too many visits!",
        "ccxt.base.errors.DDoSProtection: binance 418 I'm a teapot",
        "phemex TOO_MANY_REQUESTS",
        "ccxt.base.errors.RateLimitExceeded",
    ],
)
def test_rate_limit_wordings(message: str) -> None:
    assert rr.RATE_LIMIT.search(message)


def test_arguments() -> None:
    args = rr.parse_args(["--start", "12h", "--docker-prefix", "sudo"])
    assert (args.start, args.end, args.docker_prefix, args.top) == ("12h", "now", "sudo", 15)
    assert args.prometheus == "http://127.0.0.1:9090"
