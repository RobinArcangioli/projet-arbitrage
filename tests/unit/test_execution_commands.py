"""The owner's Telegram commands, the execution messages and the daily report
(milestone 2.3, D39)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from arbitrage.alerts.telegram import TelegramRetryAfterError, TelegramTransientError
from arbitrage.execution import messages
from arbitrage.execution.commands import TelegramCommands, UpdatesApi
from arbitrage.execution.decision import Holdings
from arbitrage.execution.position import PositionOutcome, PositionStatus
from arbitrage.execution.report import DailySummary, HoldingsView, LegStats, render_report
from tests.helpers import EXECUTION, CollectedAlerts, FakeTime, make_plan, wait_until

OWNER = "42"


def _update(update_id: int, text: str, chat: str = OWNER) -> dict[str, Any]:
    return {"update_id": update_id, "message": {"chat": {"id": int(chat)}, "text": text}}


class FakeUpdates:
    """getUpdates double: answers (or raises) the scripted values, then waits forever."""

    def __init__(self, *answers: list[dict[str, Any]] | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[int | None, int]] = []

    async def get_updates(
        self, *, offset: int | None = None, timeout_s: int = 0
    ) -> list[dict[str, Any]]:
        self.calls.append((offset, timeout_s))
        if not self.answers:
            await asyncio.Event().wait()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Handler:
    def __init__(self) -> None:
        self.received: list[str] = []

    async def __call__(self, text: str) -> str:
        self.received.append(text)
        if text == "/boom":
            raise RuntimeError("database down")
        return f"done: {text}"


def _commands(
    api: FakeUpdates, time: FakeTime | None = None
) -> tuple[TelegramCommands, Handler, CollectedAlerts]:
    handler, replies = Handler(), CollectedAlerts()
    sleep = (time or FakeTime()).sleep
    return TelegramCommands(api, OWNER, handler, replies, sleep=sleep), handler, replies


def test_the_telegram_client_reads_updates() -> None:
    from arbitrage.alerts.telegram import TelegramClient

    assert isinstance(TelegramClient("1:t", OWNER), UpdatesApi)


async def test_only_the_owners_commands_are_handled() -> None:
    commands, handler, replies = _commands(FakeUpdates())
    await commands.handle(_update(1, "/status"))
    await commands.handle(_update(2, "/stop", chat="7"))  # another chat
    await commands.handle(_update(3, "hello"))  # not a command
    await commands.handle({"update_id": 4, "edited_message": {}})
    await commands.handle(_update(5, "/boom"))
    assert handler.received == ["/status", "/boom"]
    assert replies.sent == [
        ("done: /status", "command"),
        ("/boom failed: RuntimeError: database down", "command"),
    ]


async def _run_until(commands: TelegramCommands, predicate: Any) -> None:
    task = asyncio.create_task(commands.run())
    try:
        await wait_until(predicate)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_commands_sent_before_the_start_are_dropped() -> None:
    api = FakeUpdates([_update(7, "/resume")], [], [_update(9, "/status")])
    commands, handler, _ = _commands(api)
    await _run_until(commands, lambda: len(api.calls) == 4)
    # Last pending update read, then confirmed; long polling starts after it.
    assert api.calls == [(-1, 0), (8, 0), (8, 25), (10, 25)]
    assert handler.received == ["/status"]  # the old /resume is never applied


async def test_polling_failures_wait_and_retry() -> None:
    time = FakeTime()
    api = FakeUpdates(
        [],
        TelegramTransientError("HTTP 502"),
        TelegramTransientError("HTTP 502"),
        TelegramRetryAfterError(7, "flood"),
        [_update(1, "/report")],
    )
    commands, handler, _ = _commands(api, time)
    await _run_until(commands, lambda: handler.received == ["/report"])
    assert time.sleeps == [1.0, 2.0, 7]


def _outcome(status: PositionStatus, note: str = "") -> PositionOutcome:
    return PositionOutcome(make_plan(), status, (), note, 0)


def test_messages() -> None:
    assert messages.link_name(EXECUTION) == "SOL/USDC Bullish <-> Gate EU"
    complete = messages.position_closed(_outcome(PositionStatus.COMPLETE), "SOL")
    assert complete.splitlines()[0] == "SOL Bullish -> Gate EU: complete"
    assert "detected 79.8 bps net" in complete
    assert "Realised n/a (+0.0000 USDC, fees included)" in complete
    failed = messages.position_closed(_outcome(PositionStatus.FAILED, "leg x"), "SOL")
    assert "Realised" not in failed
    assert failed.endswith("leg x")
    assert messages.stopped("balance gap").startswith("KILL SWITCH: no new position.")
    assert messages.paused("leg left alone", 1_700_006_400 * 10**9) == (
        "Execution paused until 2023-11-15 00:00 UTC: leg left alone"
    )
    status = messages.status(
        EXECUTION,
        "trading",
        {"bullish": Holdings(Decimal("100"), Decimal("0.5"))},
        Decimal("-0.25"),
        ["Gate EU -> Bullish"],
        None,
    )
    assert status.splitlines() == [
        "SOL/USDC Bullish <-> Gate EU: trading",
        "Holdings used by the engine:",
        "  Bullish: 100.00 USDC, 0.5 SOL",
        "Arbitrage result today (UTC): -0.2500 USDC",
        "Blocked by the inventory: Gate EU -> Bullish",
    ]


def test_daily_report() -> None:
    day = datetime(2026, 12, 16, tzinfo=UTC)
    summary = DailySummary(
        start=day,
        end=day.replace(day=17),
        positions={"complete": 3, "undone": 1},
        realised_pnl_usdc=Decimal("0.2125"),
        complete_detected_bps=Decimal("21.4"),
        complete_realised_bps=Decimal("17.9"),
        legs=[LegStats("bullish", 4, 4, 18.0, 41.0), LegStats("gateeu", 5, 4, 25.0, None)],
        fees={("bullish", "USDC"): Decimal("0.01"), ("gateeu", "SOL"): Decimal("0.003")},
    )
    held = HoldingsView({"bullish": (Decimal(100), Decimal(1))}, mid=Decimal(140))
    text = render_report(summary, "SOL", held, Decimal(130), "trading")
    assert text.splitlines() == [
        "Execution report 2026-12-16 (UTC), SOL/USDC",
        "State: trading",
        "Positions: 4: 3 complete, 0 completed late, 1 undone, 0 failed, 0 unresolved",
        "Arbitrage result: +0.2125 USDC (fees included)",
        "Net spread of complete positions: detected 21.4 bps, realised 17.9 bps (gap 3.5 bps)",
        "bullish: legs filled 4/4 (100 %), answer 18 ms, final state 41 ms (median)",
        "gateeu: legs filled 4/5 (80 %), answer 25 ms, final state n/a (median)",
        "Fees: bullish 0.01 USDC, gateeu 0.003 SOL",
        "Held: 100.00 USDC and 1 SOL (about 240.00 USDC at 140)",
        "SOL revaluation since the previous report: +10.00 USDC (130 -> 140)",
    ]
    empty = DailySummary(day, day, {}, Decimal(0), None, None, [], {})
    assert render_report(empty, "SOL", None, None, "stopped", title="today").splitlines() == [
        "Execution report today, SOL/USDC",
        "State: stopped",
        "Positions: none",
    ]
