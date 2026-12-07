"""Telegram messages of the execution link (milestone 2.3, D39), in English, plain text."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal

from arbitrage.alerts.messages import exchange_name
from arbitrage.config import ExecutionSection
from arbitrage.execution.decision import Holdings
from arbitrage.execution.inventory import BalanceGap
from arbitrage.execution.position import PositionOutcome, PositionStatus

COMMANDS = "Commands: /status, /stop, /resume, /report"

_TITLES = {
    PositionStatus.COMPLETE: "complete",
    PositionStatus.COMPLETED_LATE: "leg left alone, completed late",
    PositionStatus.UNDONE: "leg left alone, undone",
    PositionStatus.FAILED: "not executed (neither leg filled)",
    PositionStatus.UNRESOLVED: "UNRESOLVED",
}


def _time(at_ns: int) -> str:
    return datetime.fromtimestamp(at_ns / 1e9, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def link_name(execution: ExecutionSection) -> str:
    a, b = (exchange_name(e.value) for e in execution.exchanges)
    return f"{execution.symbol} {a} <-> {b}"


def holdings_lines(asset: str, holdings: Mapping[str, Holdings]) -> list[str]:
    return [
        f"  {exchange_name(ex)}: {h.usdc:.2f} USDC, {h.asset:f} {asset}"
        for ex, h in holdings.items()
    ]


def live_started(execution: ExecutionSection, state: str, holdings: Mapping[str, Holdings]) -> str:
    return "\n".join(
        [
            f"LIVE: real orders on {link_name(execution)}",
            f"Threshold {execution.min_net_profit_bps} bps net, positions of"
            f" {execution.position_usdc} USDC, market orders (fill or kill) on both legs.",
            f"State: {state}",
            "Holdings used by the engine:",
            *holdings_lines(execution.asset, holdings),
            COMMANDS,
        ]
    )


def start_failed(execution: ExecutionSection, error: str) -> str:
    return (
        f"LIVE start of {link_name(execution)} failed: {error}\n"
        "No order is sent; the engine tries again every minute."
    )


def position_closed(outcome: PositionOutcome, asset: str) -> str:
    plan = outcome.plan
    head = (
        f"{asset} {exchange_name(plan.buy_exchange)} -> {exchange_name(plan.sell_exchange)}:"
        f" {_TITLES[outcome.status]}"
    )
    lines = [head, f"{plan.quantity:f} {asset}, detected {plan.net_bps:.1f} bps net"]
    if outcome.status is not PositionStatus.FAILED:
        net = outcome.net_bps
        realised = f"{net:.1f} bps" if net is not None else "n/a"
        lines.append(f"Realised {realised} ({outcome.pnl_usdc:+.4f} USDC, fees included)")
    if outcome.note:
        lines.append(outcome.note)
    return "\n".join(lines)


def stopped(reason: str) -> str:
    return f"KILL SWITCH: no new position. Reason: {reason}\nThe owner restarts with /resume."


def paused(reason: str, until_ns: int) -> str:
    return f"Execution paused until {_time(until_ns)}: {reason}"


def balance_gaps(gaps: Sequence[BalanceGap], asset: str) -> str:
    return "Balance gap:\n" + "\n".join(f"  {g.describe(asset)}" for g in gaps)


def blocked(buy: str, sell: str, asset: str, hours: Decimal) -> str:
    return (
        f"Direction {asset} {exchange_name(buy)} -> {exchange_name(sell)} blocked by the"
        f" inventory for {hours} h: it waits for the other direction. Any rebalancing is"
        " the owner's."
    )


def status(
    execution: ExecutionSection,
    state: str,
    holdings: Mapping[str, Holdings],
    day_pnl: Decimal,
    blocked_directions: Sequence[str],
    last_position: str | None,
) -> str:
    lines = [
        f"{link_name(execution)}: {state}",
        "Holdings used by the engine:",
        *holdings_lines(execution.asset, holdings),
        f"Arbitrage result today (UTC): {day_pnl:+.4f} USDC",
    ]
    if blocked_directions:
        lines.append("Blocked by the inventory: " + ", ".join(blocked_directions))
    if last_position:
        lines.append(f"Last position: {last_position}")
    return "\n".join(lines)
