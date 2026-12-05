"""Telegram client (simulated HTTP), message templates and token redaction."""

from __future__ import annotations

import dataclasses
import json
import logging
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from arbitrage import logs
from arbitrage.alerts import messages
from arbitrage.alerts.telegram import (
    MAX_TEXT_LENGTH,
    TelegramClient,
    TelegramPermanentError,
    TelegramRetryAfterError,
    TelegramTransientError,
)
from arbitrage.engine.evaluate import SizeSettings, evaluate_pair
from arbitrage.engine.types import (
    CloseReason,
    OpportunityClosed,
    OpportunityKey,
    OpportunityOpened,
    PairEvaluation,
)
from tests.helpers import make_book, market_spec

TOKEN = "123456:AAH-secret-token-value"
MS = 1_000_000
# 2026-11-23 14:02:31.512 UTC
PEAK_UTC_NS = (
    int(datetime(2026, 11, 23, 14, 2, 31, tzinfo=UTC).timestamp()) * 1_000_000_000 + 512 * MS
)


def _client(
    status: int, body: object, requests: list[httpx.Request] | None = None
) -> TelegramClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return httpx.Response(status, json=body)

    return TelegramClient(TOKEN, "42", transport=httpx.MockTransport(handler))


async def test_send_message_posts_chat_and_text_to_the_bot_url() -> None:
    requests: list[httpx.Request] = []
    client = _client(200, {"ok": True, "result": {"message_id": 1}}, requests)
    await client.send_message("hello")
    await client.aclose()
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert json.loads(request.content) == {"chat_id": "42", "text": "hello"}


async def test_long_text_is_cut_to_the_api_limit() -> None:
    requests: list[httpx.Request] = []
    client = _client(200, {"ok": True, "result": {}}, requests)
    await client.send_message("x" * 5000)
    assert len(json.loads(requests[0].content)["text"]) == MAX_TEXT_LENGTH


async def test_flood_control_gives_retry_after() -> None:
    body = {
        "ok": False,
        "error_code": 429,
        "description": "Too Many Requests: retry after 7",
        "parameters": {"retry_after": 7},
    }
    with pytest.raises(TelegramRetryAfterError) as info:
        await _client(429, body).send_message("x")
    assert info.value.retry_after_s == 7


@pytest.mark.parametrize(
    ("status", "description", "error"),
    [
        (401, "Unauthorized", TelegramPermanentError),
        (400, "Bad Request: chat not found", TelegramPermanentError),
        (403, "Forbidden: bot was blocked by the user", TelegramPermanentError),
        (502, "Bad Gateway", TelegramTransientError),
    ],
)
async def test_errors_are_classified(status: int, description: str, error: type[Exception]) -> None:
    body = {"ok": False, "error_code": status, "description": description}
    with pytest.raises(error, match=description):
        await _client(status, body).send_message("x")


async def test_network_errors_are_transient_and_never_show_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    client = TelegramClient(TOKEN, "42", transport=httpx.MockTransport(handler))
    with pytest.raises(TelegramTransientError) as info:
        await client.send_message("x")
    assert "ConnectError" in str(info.value)
    assert TOKEN not in str(info.value)
    assert logs.REDACTED in str(info.value)


def test_logs_never_contain_a_registered_secret() -> None:
    logs.register_secret(TOKEN)
    line = logs._json_dumps({"event": "x", "url": f"https://api.telegram.org/bot{TOKEN}/getMe"})
    assert TOKEN not in line
    assert logs.REDACTED in line
    logs.configure_logging("INFO")
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING


# -- messages -----------------------------------------------------------------------------


def sample_evaluation() -> PairEvaluation:
    """Buy 50 BTC at 100 on Binance, sell at 101 on OKX: net 38.949 USDC (77.82 bps)."""
    now = 10_000 * MS
    result = evaluate_pair(
        buy_book=make_book(
            [("99.9", "1000")],
            [("100", "1000")],
            exchange="binance",
            received_mono_ns=now - 120 * MS,
        ),
        sell_book=make_book(
            [("101", "1000")], [("101.1", "1000")], exchange="okx", received_mono_ns=now - 85 * MS
        ),
        buy_spec=market_spec("binance"),
        sell_spec=market_spec("okx"),
        buy_fee_rate=Decimal("0.001"),
        sell_fee_rate=Decimal("0.001"),
        sizes=SizeSettings(
            reference_trade_size_usdc=Decimal(5000),
            max_trade_size_usdc=Decimal(50000),
            rebalancing_cost_bps=Decimal(2),
        ),
        now_mono_ns=now,
        now_utc_ns=PEAK_UTC_NS,
    )
    assert isinstance(result, PairEvaluation)
    return result


KEY = OpportunityKey(symbol="BTC/USDC", buy_exchange="binance", sell_exchange="okx")


def test_opening_message() -> None:
    event = OpportunityOpened(
        key=KEY,
        threshold_bps=Decimal(10),
        min_net_profit_usdc=Decimal(5),
        reference_size_usdc=Decimal(5000),
        started_utc_ns=PEAK_UTC_NS - 300 * MS,
        opened_utc_ns=PEAK_UTC_NS,
        evaluation=sample_evaluation(),
    )
    # Max size: 500 BTC = 50,000 USDC of asks at 100 (the cap); net
    # 50500 x 0.999 - 50000 x 1.001 x 1.0002 = 389.49 USDC.
    assert messages.opportunity_opened(event) == (
        "🟢 ARB OPEN BTC | net +0.78% | +38.95 USDC on 5,000 USDC (reference size)\n"
        "BUY   Binance  BTC/USDC  VWAP 100.00  (taker 0.10%)\n"
        "SELL  OKX      BTC/USDC  VWAP 101.00  (taker 0.10%)\n"
        "Gross +1.00% | Fees \u22120.20% | Rebalancing \u22120.02%\n"
        "Max profitable size: 500 BTC = +389.49 USDC net (limited by max trade size)"
        " | Book age: 120 ms / 85 ms\n"
        "Requires: USDC on Binance, BTC on OKX"
    )
    assert messages.opportunity_opened(event, not_alerted_in_cooldown=2).endswith(
        "\nNot alerted during the cooldown: 2 opportunities on this pair"
    )


def test_closing_message() -> None:
    event = OpportunityClosed(
        key=KEY,
        threshold_bps=Decimal(10),
        min_net_profit_usdc=Decimal(5),
        reference_size_usdc=Decimal(5000),
        started_utc_ns=PEAK_UTC_NS - 1000 * MS,
        ended_utc_ns=PEAK_UTC_NS + 1400 * MS,
        duration_ms=2400.0,
        peak=sample_evaluation(),
        reason=CloseReason.BELOW_THRESHOLD,
    )
    assert messages.opportunity_closed(event) == (
        "⚪ ARB CLOSED BTC | Binance → OKX\n"
        "Range: [0.10% : 0.78%] (threshold : max observed, net of fees)\n"
        "Duration: 2.4 s | Peak at 14:02:31.512 UTC | Max profitable size at peak: 500 BTC"
    )
    shutdown = dataclasses.replace(event, reason=CloseReason.SHUTDOWN)
    assert messages.opportunity_closed(shutdown).endswith(
        "\nClosed because the monitor is stopping."
    )


def test_system_messages() -> None:
    text = messages.system_changes(
        [
            messages.ExchangeDown("okx", 30.4, "NetworkError: connection reset\n by peer"),
            messages.ExchangeUp("mexc", 75.0),
            messages.BookUnusable("phemex", "SOL/USDC", 61.0, "stale"),
            messages.BookUsable("bitfinex", "ETH/USDC", 90.0),
        ]
    )
    assert text.splitlines() == [
        "🔴 SYSTEM | OKX disconnected for 30.4 s: its books are excluded"
        " | last error: NetworkError: connection reset by peer",
        "🟢 SYSTEM | MEXC reconnected after 1 min 15 s",
        "🟠 SYSTEM | Phemex SOL/USDC book unusable for 1 min 01 s (stale): excluded",
        "🟢 SYSTEM | Bitfinex ETH/USDC book usable again after 1 min 30 s",
    ]


def test_service_messages() -> None:
    started = messages.service_started(
        revision="abc1234",
        exchanges=["binance", "okx"],
        assets=["BTC", "ETH"],
        threshold_bps=Decimal(10),
        min_net_profit_usdc=Decimal(5),
        reference_size_usdc=Decimal(5000),
        min_persistence_ms=300,
        cooldown_s=60,
        fees_to_verify=["phemex", "mexc"],
    )
    assert started.splitlines() == [
        "▶️ SYSTEM | Arbitrage monitor started (alert only: no order is ever sent)",
        "Revision abc1234 | Binance, OKX | BTC, ETH vs USDC",
        "Alerts: net ≥ 0.10% and ≥ 5 USDC on 5,000 USDC, lasting ≥ 300 ms | cooldown 60 s",
        "Fees still to verify: phemex, mexc",
    ]
    assert messages.service_stopping(uptime_s=11_520, closed_at_shutdown=1) == (
        "⏹ SYSTEM | Arbitrage monitor stopping after 3 h 12 min"
        " | opportunities closed by the shutdown: 1"
    )


@pytest.mark.parametrize(
    ("ms", "text"),
    [(850, "850 ms"), (2400, "2.4 s"), (75_000, "1 min 15 s"), (3 * 86_400_000, "3 d 00 h")],
)
def test_durations(ms: float, text: str) -> None:
    assert messages.duration(ms) == text
