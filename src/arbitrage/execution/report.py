"""Daily report of the execution link (milestone 2.3, D39), from the ledger.

The measurements of the roadmap's success criteria, for one UTC day: positions by
outcome, fill rate of the legs, gap between the detected and the realised net spread,
order latency per exchange (answer and final state, measured locally from the sending),
fees actually charged, and the result split into the arbitrage (realised, fees included)
and the revaluation of the asset held.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import asyncpg

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class LegStats:
    exchange: str
    sent: int
    filled: int
    answer_ms: float | None  # median, sending to answer
    final_ms: float | None  # median, sending to final state known


@dataclass(frozen=True, slots=True)
class DailySummary:
    start: datetime
    end: datetime
    positions: Mapping[str, int]  # status -> count
    realised_pnl_usdc: Decimal
    complete_detected_bps: Decimal | None  # mean over complete positions
    complete_realised_bps: Decimal | None
    legs: Sequence[LegStats]
    fees: Mapping[tuple[str, str], Decimal]  # (exchange, currency) -> total

    @property
    def total(self) -> int:
        return sum(self.positions.values())


async def load_summary(conn: asyncpg.Connection, start: datetime, end: datetime) -> DailySummary:
    window = (start, end)
    rows = await conn.fetch(
        "SELECT status, count(*) AS n, COALESCE(sum(realised_pnl_usdc), 0) AS pnl"
        " FROM exec_positions WHERE decided_at >= $1 AND decided_at < $2 GROUP BY status",
        *window,
    )
    positions = {r["status"]: int(r["n"]) for r in rows}
    pnl = sum((Decimal(r["pnl"]) for r in rows), _ZERO)
    spreads = await conn.fetchrow(
        "SELECT avg(detected_net_bps) AS detected, avg(realised_net_bps) AS realised"
        " FROM exec_positions WHERE status = 'complete' AND decided_at >= $1"
        " AND decided_at < $2",
        *window,
    )
    legs = await conn.fetch(
        "SELECT o.exchange, count(*) AS sent,"
        " count(*) FILTER (WHERE o.status = 'filled') AS filled,"
        " percentile_cont(0.5) WITHIN GROUP"
        " (ORDER BY extract(epoch FROM o.acknowledged_at - o.sent_at) * 1000) AS answer_ms,"
        " percentile_cont(0.5) WITHIN GROUP"
        " (ORDER BY extract(epoch FROM o.finished_at - o.sent_at) * 1000) AS final_ms"
        " FROM exec_orders o JOIN exec_positions p ON p.id = o.position_id"
        " WHERE o.role = 'leg' AND p.decided_at >= $1 AND p.decided_at < $2"
        " GROUP BY o.exchange ORDER BY o.exchange",
        *window,
    )
    fees = await conn.fetch(
        "SELECT o.exchange, f.fee_currency, sum(f.fee) AS fee"
        " FROM exec_fills f JOIN exec_orders o ON o.id = f.order_id"
        " JOIN exec_positions p ON p.id = o.position_id"
        " WHERE p.decided_at >= $1 AND p.decided_at < $2"
        " GROUP BY o.exchange, f.fee_currency ORDER BY 1, 2",
        *window,
    )
    return DailySummary(
        start=start,
        end=end,
        positions=positions,
        realised_pnl_usdc=pnl,
        complete_detected_bps=_dec(spreads["detected"]) if spreads else None,
        complete_realised_bps=_dec(spreads["realised"]) if spreads else None,
        legs=[
            LegStats(
                exchange=r["exchange"],
                sent=int(r["sent"]),
                filled=int(r["filled"]),
                answer_ms=_float(r["answer_ms"]),
                final_ms=_float(r["final_ms"]),
            )
            for r in legs
        ],
        fees={(r["exchange"], r["fee_currency"]): Decimal(r["fee"]) for r in fees},
    )


@dataclass(frozen=True, slots=True)
class HoldingsView:
    """Free balances read now, per exchange: (USDC, asset)."""

    balances: Mapping[str, tuple[Decimal, Decimal]]
    mid: Decimal  # asset price now

    @property
    def usdc(self) -> Decimal:
        return sum((b[0] for b in self.balances.values()), _ZERO)

    @property
    def asset(self) -> Decimal:
        return sum((b[1] for b in self.balances.values()), _ZERO)


def render_report(
    summary: DailySummary,
    asset: str,
    holdings: HoldingsView | None,
    previous_mid: Decimal | None,
    state: str,
    *,
    title: str | None = None,
) -> str:
    period = title or f"{summary.start.date().isoformat()} (UTC)"
    p = summary.positions
    lines = [f"Execution report {period}, {asset}/USDC", f"State: {state}"]
    if summary.total == 0:
        lines.append("Positions: none")
    else:
        complete = p.get("complete", 0)
        lines.append(
            f"Positions: {summary.total}: {complete} complete, {p.get('completed_late', 0)}"
            f" completed late, {p.get('undone', 0)} undone, {p.get('failed', 0)} failed,"
            f" {p.get('open', 0)} unresolved"
        )
        lines.append(f"Arbitrage result: {summary.realised_pnl_usdc:+.4f} USDC (fees included)")
        if summary.complete_detected_bps is not None and summary.complete_realised_bps is not None:
            gap = summary.complete_detected_bps - summary.complete_realised_bps
            lines.append(
                f"Net spread of complete positions: detected {summary.complete_detected_bps:.1f}"
                f" bps, realised {summary.complete_realised_bps:.1f} bps (gap {gap:.1f} bps)"
            )
        for leg in summary.legs:
            rate = leg.filled / leg.sent * 100 if leg.sent else 0.0
            lines.append(
                f"{leg.exchange}: legs filled {leg.filled}/{leg.sent} ({rate:.0f} %),"
                f" answer {_ms(leg.answer_ms)}, final state {_ms(leg.final_ms)} (median)"
            )
        if summary.fees:
            lines.append(
                "Fees: "
                + ", ".join(f"{ex} {fee:f} {cur}" for (ex, cur), fee in summary.fees.items())
            )
    if holdings is not None:
        value = holdings.usdc + holdings.asset * holdings.mid
        lines.append(
            f"Held: {holdings.usdc:.2f} USDC and {holdings.asset:f} {asset}"
            f" (about {value:.2f} USDC at {holdings.mid})"
        )
        if previous_mid is not None:
            revaluation = holdings.asset * (holdings.mid - previous_mid)
            lines.append(
                f"{asset} revaluation since the previous report: {revaluation:+.2f} USDC"
                f" ({previous_mid} -> {holdings.mid})"
            )
    return "\n".join(lines)


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f} ms"


def _dec(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _float(value: object) -> float | None:
    return None if value is None else float(str(value))
