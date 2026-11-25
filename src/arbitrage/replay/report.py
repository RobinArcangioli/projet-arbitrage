"""Backtest report: what each threshold would have detected and alerted on a recording.

Per threshold: opportunities (count, per hour, time open, durations, best net spread),
theoretical profit and alerts; per pair (asset, buy exchange, sell exchange): the same
details. Profits are taken from the evaluation at opening, the moment an alert is sent:
at the reference size, and at the maximum profitable size (capped by
``max_trade_size_usdt``). They are theoretical upper bounds: the replay does not model
execution latency, liquidity taken by other traders, balances or transfers.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from arbitrage.clock import NS_PER_S
from arbitrage.engine.types import (
    CloseReason,
    OpportunityClosed,
    OpportunityKey,
    OpportunityOpened,
    PairEvaluation,
)
from arbitrage.replay.backtest import BacktestResult, ThresholdRun

_CENT = Decimal("0.01")
_TENTH = Decimal("0.1")


@dataclass(frozen=True, slots=True)
class Opportunity:
    key: OpportunityKey
    started_utc_ns: int
    duration_s: float
    max_net_bps: Decimal
    net_bps_at_open: Decimal
    profit_at_open_usdt: Decimal  # at the reference size
    max_size_at_open_usdt: Decimal  # buy notional of the maximum profitable size
    max_profit_at_open_usdt: Decimal
    ended_with_recording: bool


@dataclass(frozen=True, slots=True)
class Summary:
    """Opportunities of one threshold, or of one pair at that threshold."""

    opportunities: int
    per_hour: float
    open_s: float
    median_duration_s: float | None
    longest_s: float | None
    max_net_bps: Decimal | None
    profit_at_open_usdt: Decimal
    max_profit_at_open_usdt: Decimal


@dataclass(frozen=True, slots=True)
class PairSummary:
    key: OpportunityKey
    summary: Summary


@dataclass(frozen=True, slots=True)
class ThresholdSummary:
    threshold_bps: Decimal
    summary: Summary
    alerts_open: int
    alerts_close: int
    ended_with_recording: int
    pairs: tuple[PairSummary, ...]  # most opportunities first
    opportunities: tuple[Opportunity, ...]


def opportunities(run: ThresholdRun) -> list[Opportunity]:
    opened: dict[tuple[OpportunityKey, int], OpportunityOpened] = {
        (event.key, event.started_utc_ns): event for event in run.collector.opened
    }
    rows = []
    for closed in run.collector.closed:
        opening = opened.get((closed.key, closed.started_utc_ns))
        rows.append(_row(closed, opening))
    return sorted(rows, key=lambda row: row.started_utc_ns)


def _row(closed: OpportunityClosed, opening: OpportunityOpened | None) -> Opportunity:
    evaluation = opening.evaluation if opening is not None else closed.peak
    best = evaluation.max_size.economics if evaluation.max_size is not None else None
    return Opportunity(
        key=closed.key,
        started_utc_ns=closed.started_utc_ns,
        duration_s=closed.duration_ms / 1000,
        max_net_bps=closed.max_net_bps,
        net_bps_at_open=evaluation.net_bps,
        profit_at_open_usdt=evaluation.net_profit_usdt,
        max_size_at_open_usdt=best.buy.notional_usdt if best is not None else Decimal(0),
        max_profit_at_open_usdt=best.net_profit_usdt if best is not None else Decimal(0),
        ended_with_recording=closed.reason is CloseReason.SHUTDOWN,
    )


def summarize(rows: Sequence[Opportunity], hours: float) -> Summary:
    durations = [row.duration_s for row in rows]
    return Summary(
        opportunities=len(rows),
        per_hour=len(rows) / hours if hours > 0 else 0.0,
        open_s=sum(durations),
        median_duration_s=statistics.median(durations) if durations else None,
        longest_s=max(durations) if durations else None,
        max_net_bps=max((row.max_net_bps for row in rows), default=None),
        profit_at_open_usdt=sum((row.profit_at_open_usdt for row in rows), Decimal(0)),
        max_profit_at_open_usdt=sum((row.max_profit_at_open_usdt for row in rows), Decimal(0)),
    )


@dataclass(frozen=True)
class BacktestReport:
    result: BacktestResult
    thresholds: tuple[ThresholdSummary, ...]

    @classmethod
    def build(cls, result: BacktestResult) -> BacktestReport:
        hours = result.stats.replayed_seconds / 3600
        summaries = []
        for run in result.runs:
            rows = opportunities(run)
            by_pair: dict[OpportunityKey, list[Opportunity]] = defaultdict(list)
            for row in rows:
                by_pair[row.key].append(row)
            pairs = sorted(
                (
                    PairSummary(key, summarize(pair_rows, hours))
                    for key, pair_rows in by_pair.items()
                ),
                key=lambda pair: (-pair.summary.opportunities, -pair.summary.open_s, str(pair.key)),
            )
            summaries.append(
                ThresholdSummary(
                    threshold_bps=run.threshold_bps,
                    summary=summarize(rows, hours),
                    alerts_open=run.alerts.get("opportunity_open", 0),
                    alerts_close=run.alerts.get("opportunity_close", 0),
                    ended_with_recording=sum(1 for row in rows if row.ended_with_recording),
                    pairs=tuple(pairs),
                    opportunities=tuple(rows),
                )
            )
        return cls(result, tuple(summaries))

    # -- checks --------------------------------------------------------------------------

    @property
    def books_identical(self) -> tuple[int, int]:
        """(books rebuilt identically, books checked); books the live run never produced
        are not counted."""
        checked = [check for check in self.result.books.values() if check.live > 0]
        return sum(1 for check in checked if check.identical), len(checked)

    @property
    def best_spreads(self) -> list[tuple[OpportunityKey, PairEvaluation]]:
        """Best net spread observed per pair, highest first."""
        return sorted(
            self.result.best_spreads.items(), key=lambda item: (-item[1].net_bps, str(item[0]))
        )

    @property
    def min_profit_floor_bps(self) -> Decimal:
        """Net spread that ``min_net_profit_usdt`` requires at the reference size: lower
        thresholds cannot open more opportunities."""
        detection = self.result.config.detection
        return detection.min_net_profit_usdt / detection.reference_trade_size_usdt * 10_000

    # -- rendering -----------------------------------------------------------------------

    def to_text(self, *, pairs: int = 10) -> str:
        result = self.result
        header, config, stats = result.header, result.config, result.stats
        detection = config.detection
        start = _utc(header.start_utc_ns)
        end = _utc(header.start_utc_ns + int(stats.replayed_seconds * NS_PER_S))
        lines = [
            f"Backtest of {result.recording}",
            f"Recorded {start:%Y-%m-%d %H:%M:%S} -> {end:%H:%M:%S} UTC "
            f"({_duration(stats.replayed_seconds)}), revision {header.revision}",
            f"Exchanges: {', '.join(e.value for e in config.enabled_exchanges)}",
            f"Symbols: {', '.join(config.symbols)}",
            f"Settings: reference size {_usdt(detection.reference_trade_size_usdt)}, "
            f"min profit {_usdt(detection.min_net_profit_usdt)}, "
            f"persistence {detection.min_persistence_ms} ms, "
            f"grace {detection.close_grace_ms} ms, "
            f"rebalancing {detection.rebalancing_cost_bps} bps, "
            f"cooldown {config.alerts.telegram.cooldown_s} s",
            "",
            *self._replay_lines(),
            "",
            "Thresholds (net spread after fees and rebalancing)",
        ]
        table = [
            (
                "threshold",
                "opportunities",
                "per hour",
                "time open",
                "median",
                "longest",
                "best net",
                "profit at open",
                "at max size",
                "alerts",
            )
        ]
        for item in self.thresholds:
            s = item.summary
            table.append(
                (
                    _bps(item.threshold_bps),
                    str(s.opportunities),
                    f"{s.per_hour:.1f}",
                    _duration(s.open_s),
                    _duration(s.median_duration_s),
                    _duration(s.longest_s),
                    _bps(s.max_net_bps),
                    _usdt(s.profit_at_open_usdt),
                    _usdt(s.max_profit_at_open_usdt),
                    str(item.alerts_open + item.alerts_close),
                )
            )
        lines += _table(table)
        floor_bps = self.min_profit_floor_bps
        if any(item.threshold_bps < floor_bps for item in self.thresholds):
            lines.append(
                f"  Thresholds under {_bps(floor_bps)} act as about {_bps(floor_bps)}: an "
                f"opportunity also needs min_net_profit_usdt "
                f"({_usdt(detection.min_net_profit_usdt)}) at the reference size."
            )
        lines += self._best_spread_lines(pairs)
        for item in self.thresholds:
            lines += ["", f"Pairs at {_bps(item.threshold_bps)} (most opportunities first)"]
            if not item.pairs:
                lines.append("  no opportunity")
                continue
            rows = [("pair", "opportunities", "time open", "longest", "best net", "profit at open")]
            for pair in item.pairs[:pairs]:
                s = pair.summary
                rows.append(
                    (
                        str(pair.key),
                        str(s.opportunities),
                        _duration(s.open_s),
                        _duration(s.longest_s),
                        _bps(s.max_net_bps),
                        _usdt(s.profit_at_open_usdt),
                    )
                )
            lines += _table(rows)
            if len(item.pairs) > pairs:
                lines.append(f"  ... and {len(item.pairs) - pairs} more pairs")
            if item.ended_with_recording:
                lines.append(
                    f"  {item.ended_with_recording} opportunity(ies) still open at the end of "
                    "the recording (duration truncated)"
                )
        lines += [
            "",
            "Profits are theoretical: taken at opening from the books, after fees and "
            "rebalancing, without execution latency, liquidity taken by others, balances or "
            "transfers.",
        ]
        if result.telegram_sent is not None:
            lines.append(f"Telegram: {result.telegram_sent} message(s) sent (marked REPLAY).")
        else:
            lines.append("Telegram: disabled (alerts above are only counted).")
        return "\n".join(lines)

    def _best_spread_lines(self, pairs: int) -> list[str]:
        lines = [
            "",
            "Best net spread observed per pair (reference size, whatever the threshold; "
            "highest first)",
        ]
        best = self.best_spreads
        if not best:
            return [*lines, "  no pair could be evaluated"]
        rows = [("pair", "best net", "at (UTC)", "net profit")]
        for key, evaluation in best[:pairs]:
            rows.append(
                (
                    str(key),
                    _bps(evaluation.net_bps),
                    f"{_utc(evaluation.at_utc_ns):%Y-%m-%d %H:%M:%S}",
                    _usdt(evaluation.net_profit_usdt),
                )
            )
        lines += _table(rows)
        if len(best) > pairs:
            lines.append(f"  ... and {len(best) - pairs} more pairs")
        return lines

    def _replay_lines(self) -> list[str]:
        result = self.result
        stats = result.stats
        frames = sum(feed.frames for feed in result.feeds.values())
        dropped = sum(
            feed.dropped_between_sessions + feed.dropped_no_connection
            for feed in result.feeds.values()
        )
        errors = sum(feed.handler_errors for feed in result.feeds.values())
        speed = stats.replayed_seconds / stats.real_seconds if stats.real_seconds > 0 else 0
        lines = [
            f"Replay: {frames} frames ({dropped} not delivered, {errors} handler errors), "
            f"{_duration(stats.real_seconds)} for {_duration(stats.replayed_seconds)} "
            f"({_speed(speed)})"
        ]
        if result.books:
            identical, checked = self.books_identical
            verdict = "identical to the live run" if identical == checked else "DIFFERENT"
            lines.append(f"Books: {identical}/{checked} rebuilt {verdict}")
            for (exchange, symbol), check in sorted(result.books.items()):
                if check.live and not check.identical:
                    lines.append(
                        f"  {exchange} {symbol}: {check.matched}/{check.live} live books found"
                        f" among {check.replayed} replayed"
                    )
        live = _incidents(stats.live_events)
        replayed = _incidents(result.replay_events)
        lines.append(f"Connector incidents: live {live or 'none'}; replay {replayed or 'none'}")
        return lines

    def to_json(self) -> dict[str, Any]:
        result = self.result
        identical, checked = self.books_identical
        return {
            "recording": str(result.recording),
            "start_utc": _utc(result.header.start_utc_ns).isoformat(),
            "replayed_s": round(result.stats.replayed_seconds, 3),
            "exchanges": [e.value for e in result.config.enabled_exchanges],
            "symbols": result.config.symbols,
            "books_identical": identical,
            "books_checked": checked,
            "best_net_spreads": [
                {
                    "pair": str(key),
                    "symbol": key.symbol,
                    "buy": key.buy_exchange,
                    "sell": key.sell_exchange,
                    "net_bps": str(evaluation.net_bps),
                    "at_utc": _utc(evaluation.at_utc_ns).isoformat(),
                    "net_profit_usdt": str(evaluation.net_profit_usdt),
                }
                for key, evaluation in self.best_spreads
            ],
            "thresholds": [
                {
                    "threshold_bps": str(item.threshold_bps),
                    **_summary_json(item.summary),
                    "alerts_open": item.alerts_open,
                    "alerts_close": item.alerts_close,
                    "ended_with_recording": item.ended_with_recording,
                    "pairs": [
                        {"pair": str(pair.key), **_summary_json(pair.summary)}
                        for pair in item.pairs
                    ],
                    "opportunity_list": [_opportunity_json(row) for row in item.opportunities],
                }
                for item in self.thresholds
            ],
        }


def _summary_json(summary: Summary) -> dict[str, Any]:
    return {
        "opportunities": summary.opportunities,
        "per_hour": round(summary.per_hour, 3),
        "open_s": round(summary.open_s, 3),
        "median_duration_s": summary.median_duration_s,
        "longest_s": summary.longest_s,
        "max_net_bps": None if summary.max_net_bps is None else str(summary.max_net_bps),
        "profit_at_open_usdt": str(summary.profit_at_open_usdt),
        "max_profit_at_open_usdt": str(summary.max_profit_at_open_usdt),
    }


def _opportunity_json(row: Opportunity) -> dict[str, Any]:
    return {
        "symbol": row.key.symbol,
        "buy": row.key.buy_exchange,
        "sell": row.key.sell_exchange,
        "start_utc": _utc(row.started_utc_ns).isoformat(),
        "duration_s": round(row.duration_s, 3),
        "max_net_bps": str(row.max_net_bps),
        "net_bps_at_open": str(row.net_bps_at_open),
        "profit_at_open_usdt": str(row.profit_at_open_usdt),
        "max_size_at_open_usdt": str(row.max_size_at_open_usdt),
        "max_profit_at_open_usdt": str(row.max_profit_at_open_usdt),
        "ended_with_recording": row.ended_with_recording,
    }


def _incidents(events: Any) -> str:
    counts: dict[str, int] = defaultdict(int)
    for (_exchange, kind, reason), count in events.items():
        if kind in ("connected",) or reason == "stopped":
            continue
        counts[f"{kind}{'/' + reason if reason else ''}"] += count
    return ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for row in rows:
        cells = [row[0].ljust(widths[0])] + [
            cell.rjust(width) for cell, width in zip(row[1:], widths[1:], strict=True)
        ]
        lines.append("  " + "  ".join(cells))
    return lines


def _utc(utc_ns: int) -> datetime:
    return datetime.fromtimestamp(utc_ns / NS_PER_S, tz=UTC)


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {rest:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def _speed(times_real_time: float) -> str:
    """Replay speed as a multiple of real time: one decimal under 10 (x1.4, x25)."""
    if times_real_time < 10:
        return f"x{times_real_time:.1f}"
    return f"x{times_real_time:.0f}"


def _bps(value: Decimal | None) -> str:
    return "-" if value is None else f"{value.quantize(_TENTH)} bps"


def _usdt(value: Decimal) -> str:
    return f"{value.quantize(_CENT)} USDT"
