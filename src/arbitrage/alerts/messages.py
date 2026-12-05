"""Every Telegram message of the monitor, in English (specification section 6.5).

Plain text, no parse mode: values never need escaping. Percentages are net spreads in %
(1 bps = 0.01 %); prices and amounts are rounded for reading only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal

from arbitrage.engine.types import (
    CloseReason,
    OpportunityClosed,
    OpportunityOpened,
    SizeLimit,
)

MINUS = "\u2212"  # typographic minus for costs, as in the specification examples
EXCHANGE_NAMES = {
    "binance": "Binance",
    "okx": "OKX",
    "bybit": "Bybit",
    "phemex": "Phemex",
    "mexc": "MEXC",
    "bitfinex": "Bitfinex",
    "kucoin": "KuCoin",
    "bitstamp": "Bitstamp",
    "kraken": "Kraken",
    "coinbase": "Coinbase",
    "whitebit": "WhiteBIT",
    "bullish": "Bullish",
    "gateeu": "Gate EU",
    "bybiteu": "Bybit EU",
}
_LIMITS = {
    SizeLimit.PROFITABILITY: "profitability",
    SizeLimit.MAX_TRADE_SIZE: "max trade size",
    SizeLimit.BOOK_DEPTH: "book depth",
}


def exchange_name(exchange: str) -> str:
    return EXCHANGE_NAMES.get(exchange, exchange.capitalize())


# -- opportunities ------------------------------------------------------------------------


def opportunity_opened(event: OpportunityOpened, *, not_alerted_in_cooldown: int = 0) -> str:
    key, evaluation = event.key, event.evaluation
    ref = evaluation.reference
    asset, buy, sell = key.asset, exchange_name(key.buy_exchange), exchange_name(key.sell_exchange)
    width = max(len(buy), len(sell))
    max_size = evaluation.max_size
    if max_size is None:
        max_line = "Max profitable size: none"
    else:
        max_line = (
            f"Max profitable size: {_amount(max_size.amount)} {asset}"
            f" = {_usdc(max_size.economics.net_profit_usdc)} net"
            f" (limited by {_LIMITS[max_size.limited_by]})"
        )
    lines = [
        f"🟢 ARB OPEN {asset} | net {_pct(ref.net_bps)}"
        f" | {_usdc(ref.net_profit_usdc)} on {_size(event.reference_size_usdc)} USDC"
        " (reference size)",
        f"BUY   {buy:<{width}}  {key.symbol}  VWAP {_price(ref.buy.vwap)}"
        f"  (taker {_rate(ref.buy_fee_rate)})",
        f"SELL  {sell:<{width}}  {key.symbol}  VWAP {_price(ref.sell.vwap)}"
        f"  (taker {_rate(ref.sell_fee_rate)})",
        f"Gross {_pct(ref.gross_bps)} | Fees {_cost(ref.fees_bps)}"
        f" | Rebalancing {_cost(ref.rebalancing_bps)}",
        f"{max_line} | Book age: {evaluation.buy_book_age_ms:.0f} ms"
        f" / {evaluation.sell_book_age_ms:.0f} ms",
        f"Requires: USDC on {buy}, {asset} on {sell}",
    ]
    if not_alerted_in_cooldown:
        lines.append(
            f"Not alerted during the cooldown: {not_alerted_in_cooldown}"
            f" opportunit{'y' if not_alerted_in_cooldown == 1 else 'ies'} on this pair"
        )
    return "\n".join(lines)


def opportunity_closed(event: OpportunityClosed) -> str:
    key, peak = event.key, event.peak
    max_size = peak.max_size
    size = f"{_amount(max_size.amount)} {key.asset}" if max_size is not None else "none"
    lines = [
        f"⚪ ARB CLOSED {key.asset} | {exchange_name(key.buy_exchange)} →"
        f" {exchange_name(key.sell_exchange)}",
        f"Range: [{_pct(event.threshold_bps, signed=False)}"
        f" : {_pct(event.max_net_bps, signed=False)}] (threshold : max observed, net of fees)",
        f"Duration: {duration(event.duration_ms)} | Peak at {_time(peak.at_utc_ns)} UTC"
        f" | Max profitable size at peak: {size}",
    ]
    if event.reason is CloseReason.SHUTDOWN:
        lines.append("Closed because the monitor is stopping.")
    return "\n".join(lines)


# -- system ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExchangeDown:
    exchange: str
    after_s: float
    last_error: str | None


@dataclass(frozen=True, slots=True)
class ExchangeUp:
    exchange: str
    down_s: float


@dataclass(frozen=True, slots=True)
class BookUnusable:
    exchange: str
    symbol: str
    after_s: float
    reason: str


@dataclass(frozen=True, slots=True)
class BookUsable:
    exchange: str
    symbol: str
    unusable_s: float


SystemChange = ExchangeDown | ExchangeUp | BookUnusable | BookUsable


def system_changes(changes: Sequence[SystemChange]) -> str:
    """One message for every change detected by one check of the system monitor."""
    lines = []
    for change in changes:
        if isinstance(change, ExchangeDown):
            error = f" | last error: {_clip(change.last_error)}" if change.last_error else ""
            lines.append(
                f"🔴 SYSTEM | {exchange_name(change.exchange)} disconnected for"
                f" {duration(change.after_s * 1000)}: its books are excluded{error}"
            )
        elif isinstance(change, ExchangeUp):
            lines.append(
                f"🟢 SYSTEM | {exchange_name(change.exchange)} reconnected after"
                f" {duration(change.down_s * 1000)}"
            )
        elif isinstance(change, BookUnusable):
            lines.append(
                f"🟠 SYSTEM | {exchange_name(change.exchange)} {change.symbol} book unusable for"
                f" {duration(change.after_s * 1000)} ({change.reason}): excluded"
            )
        else:
            lines.append(
                f"🟢 SYSTEM | {exchange_name(change.exchange)} {change.symbol} book usable again"
                f" after {duration(change.unusable_s * 1000)}"
            )
    return "\n".join(lines)


def service_started(
    *,
    revision: str,
    exchanges: Sequence[str],
    assets: Sequence[str],
    threshold_bps: Decimal,
    min_net_profit_usdc: Decimal,
    reference_size_usdc: Decimal,
    min_persistence_ms: int,
    cooldown_s: int,
    fees_to_verify: Sequence[str],
) -> str:
    lines = [
        "▶️ SYSTEM | Arbitrage monitor started (alert only: no order is ever sent)",
        f"Revision {revision} | {', '.join(exchange_name(e) for e in exchanges)}"
        f" | {', '.join(assets)} vs USDC",
        f"Alerts: net ≥ {_pct(threshold_bps, signed=False)} and ≥ {_size(min_net_profit_usdc)}"
        f" USDC on {_size(reference_size_usdc)} USDC, lasting ≥ {min_persistence_ms} ms"
        f" | cooldown {cooldown_s} s",
    ]
    if fees_to_verify:
        lines.append(f"Fees still to verify: {', '.join(fees_to_verify)}")
    return "\n".join(lines)


def service_stopping(*, uptime_s: float, closed_at_shutdown: int) -> str:
    return (
        f"⏹ SYSTEM | Arbitrage monitor stopping after {duration(uptime_s * 1000)}"
        f" | opportunities closed by the shutdown: {closed_at_shutdown}"
    )


def test_message(*, revision: str) -> str:
    return (
        "✅ TEST | Telegram alerts work: this chat receives the alerts of the arbitrage"
        f" monitor (revision {revision})."
    )


# -- formatting -----------------------------------------------------------------------------


def duration(ms: float) -> str:
    if ms < 1000:
        return f"{ms:.0f} ms"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {secs:02d} s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours:02d} h"


def _pct(bps: Decimal, *, signed: bool = True) -> str:
    return f"{bps / 100:{'+' if signed else ''}.2f}%"


def _cost(bps: Decimal) -> str:
    value = f"{abs(bps) / 100:.2f}%"
    return value if bps <= 0 else f"{MINUS}{value}"


def _rate(rate: Decimal) -> str:
    return f"{rate * 100:.2f}%"


def _usdc(value: Decimal) -> str:
    sign = "+" if value >= 0 else MINUS
    return f"{sign}{abs(value):,.2f} USDC"


def _size(value: Decimal) -> str:
    return f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"


def _price(value: Decimal) -> str:
    if value >= 100:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:,.4f}"
    return f"{value:.6g}"


def _amount(value: Decimal) -> str:
    text = format(value.quantize(Decimal("1e-8"), rounding=ROUND_DOWN).normalize(), "f")
    return text


def _time(utc_ns: int) -> str:
    return datetime.fromtimestamp(utc_ns / 1e9, tz=UTC).strftime("%H:%M:%S.%f")[:-3]


def _clip(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
