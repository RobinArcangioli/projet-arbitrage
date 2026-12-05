"""Database rows built from events (column order of the ``*_COLUMNS`` tuples)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from arbitrage.engine.types import OpportunityClosed
from arbitrage.models import ConnectorEvent

NS_PER_US = 1_000

OPPORTUNITY_COLUMNS = (
    "asset",
    "symbol",
    "buy_exchange",
    "sell_exchange",
    "threshold_bps",
    "max_net_bps",
    "started_at",
    "ended_at",
    "duration_ms",
    "close_reason",
    "min_net_profit_usdc",
    "reference_size_usdc",
    "max_at",
    "gross_bps_at_max",
    "fees_bps_at_max",
    "rebalancing_bps_at_max",
    "net_profit_usdc_at_max",
    "amount_at_max",
    "buy_vwap_at_max",
    "sell_vwap_at_max",
    "buy_fee_rate",
    "sell_fee_rate",
    "buy_book_age_ms_at_max",
    "sell_book_age_ms_at_max",
    "max_profitable_size",
    "max_profit_usdc",
    "max_size_limited_by",
)

CONNECTOR_EVENT_COLUMNS = ("occurred_at", "exchange", "symbol", "kind", "reason", "detail")

SPREAD_SAMPLE_COLUMNS = ("sampled_at", "pair_id", "net_bps")

_BPS_PLACES = Decimal("0.01")  # spread_samples.net_bps is numeric(10, 2)


def utc_datetime(utc_ns: int) -> datetime:
    """Exact to the microsecond (PostgreSQL timestamptz resolution)."""
    return datetime.fromtimestamp(utc_ns // 1_000_000_000, tz=UTC).replace(
        microsecond=(utc_ns // NS_PER_US) % 1_000_000
    )


def opportunity_row(event: OpportunityClosed) -> tuple[object, ...]:
    key, peak = event.key, event.peak
    ref = peak.reference
    max_size = peak.max_size
    return (
        key.asset,
        key.symbol,
        key.buy_exchange,
        key.sell_exchange,
        event.threshold_bps,
        event.max_net_bps,
        utc_datetime(event.started_utc_ns),
        utc_datetime(event.ended_utc_ns),
        _ms(event.duration_ms),
        event.reason.value,
        event.min_net_profit_usdc,
        event.reference_size_usdc,
        utc_datetime(peak.at_utc_ns),
        ref.gross_bps,
        ref.fees_bps,
        ref.rebalancing_bps,
        ref.net_profit_usdc,
        ref.amount,
        ref.buy.vwap,
        ref.sell.vwap,
        ref.buy_fee_rate,
        ref.sell_fee_rate,
        _ms(peak.buy_book_age_ms),
        _ms(peak.sell_book_age_ms),
        max_size.amount if max_size is not None else None,
        max_size.economics.net_profit_usdc if max_size is not None else None,
        max_size.limited_by.value if max_size is not None else None,
    )


def connector_event_row(event: ConnectorEvent) -> tuple[object, ...]:
    return (
        utc_datetime(event.at_utc_ns),
        event.exchange,
        event.symbol,
        event.kind.value,
        event.reason.value if event.reason is not None else None,
        event.detail,
    )


def sample_bps(net_bps: Decimal | None) -> Decimal | None:
    return None if net_bps is None else net_bps.quantize(_BPS_PLACES)


def _ms(value: float) -> Decimal:
    return Decimal(f"{value:.3f}")
