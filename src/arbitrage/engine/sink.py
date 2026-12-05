"""Consumers of opportunity events.

Milestone 3 logs them; milestone 4 adds Telegram alerts and PostgreSQL storage behind the
same interface. Sink methods are called synchronously from the event loop and must return
quickly (slow consumers sit behind their own queues).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

from arbitrage.engine.types import OpportunityClosed, OpportunityOpened, PairEvaluation
from arbitrage.logs import get_logger

_log = get_logger(__name__)


class OpportunitySink(Protocol):
    def on_opportunity_opened(self, event: OpportunityOpened) -> None: ...

    def on_opportunity_closed(self, event: OpportunityClosed) -> None: ...


class FanOutSink:
    """Forwards every event to several sinks; one failing sink does not stop the others."""

    def __init__(self, sinks: Sequence[OpportunitySink]) -> None:
        self._sinks = tuple(sinks)

    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        for sink in self._sinks:
            try:
                sink.on_opportunity_opened(event)
            except Exception:
                _log.exception("opportunity_sink_failed", sink=type(sink).__name__)

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        for sink in self._sinks:
            try:
                sink.on_opportunity_closed(event)
            except Exception:
                _log.exception("opportunity_sink_failed", sink=type(sink).__name__)


class LoggingSink:
    """Structured log lines ``opportunity_opened`` and ``opportunity_closed``."""

    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        _log.info(
            "opportunity_opened",
            **_key_fields(event.key.symbol, event.key.buy_exchange, event.key.sell_exchange),
            threshold_bps=_round(event.threshold_bps, 2),
            started_at=_iso(event.started_utc_ns),
            **evaluation_fields(event.evaluation),
        )

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        _log.info(
            "opportunity_closed",
            **_key_fields(event.key.symbol, event.key.buy_exchange, event.key.sell_exchange),
            range_bps=f"[{_round(event.threshold_bps, 2)} : {_round(event.max_net_bps, 2)}]",
            duration_ms=round(event.duration_ms, 1),
            started_at=_iso(event.started_utc_ns),
            ended_at=_iso(event.ended_utc_ns),
            max_at=_iso(event.peak.at_utc_ns),
            reason=event.reason.value,
            **{f"peak_{k}": v for k, v in evaluation_fields(event.peak).items()},
        )


def evaluation_fields(evaluation: PairEvaluation) -> dict[str, object]:
    """Loggable summary of an evaluation (rounded for reading, not for computing)."""
    ref = evaluation.reference
    max_size = evaluation.max_size
    return {
        "net_bps": _round(ref.net_bps, 2),
        "net_usdc": _round(ref.net_profit_usdc, 2),
        "gross_bps": _round(ref.gross_bps, 2),
        "fees_bps": _round(ref.fees_bps, 2),
        "rebalancing_bps": _round(ref.rebalancing_bps, 2),
        "amount": str(ref.amount),
        "buy_vwap": _round(ref.buy.vwap, 8),
        "sell_vwap": _round(ref.sell.vwap, 8),
        "buy_taker_fee": str(ref.buy_fee_rate),
        "sell_taker_fee": str(ref.sell_fee_rate),
        "max_size": str(max_size.amount) if max_size else "0",
        "max_size_net_usdc": _round(max_size.economics.net_profit_usdc, 2) if max_size else "0",
        "max_size_limited_by": max_size.limited_by.value if max_size else None,
        "book_age_ms": [round(evaluation.buy_book_age_ms), round(evaluation.sell_book_age_ms)],
    }


def _key_fields(symbol: str, buy: str, sell: str) -> dict[str, str]:
    return {"symbol": symbol, "buy_exchange": buy, "sell_exchange": sell}


def _round(value: Decimal, places: int) -> str:
    return format(value, f".{places}f")


def _iso(utc_ns: int) -> str:
    return datetime.fromtimestamp(utc_ns / 1e9, tz=UTC).isoformat(timespec="milliseconds")
