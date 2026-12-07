"""Execution engine of the link (milestone 2.3, D37, D39): real positions in ``live`` mode.

* **Trigger.** Every change of a book of the link is a chance: while the link is free
  (no position in progress, no pause, no kill switch), both directions are evaluated
  (``decision.Decider``) and the first one that qualifies is executed at once.
* **Position.** Both legs at once, then the leg left alone handled
  (``position.execute_position``); the outcome is written to the ledger after the orders
  (``journal``), announced on Telegram, and the balances are reconciled.
* **Risk.** ``risk.Risk``: pauses, daily loss limit, kill switch. The kill switch survives
  a restart (``exec_events``); a position left ``open`` in the ledger also stops the link.
* **Start.** Ledger, kill switch state, Bullish session, account check
  (``check.evaluate``: fees, market orders, holdings), holdings baseline. Retried every
  ``reconcile_interval_s`` until it succeeds; no order before.
* **Every** ``reconcile_interval_s`` **while free:** balances reconciled, sessions
  renewed, blocked directions checked (alert after ``blocked_alert_after_h``), daily report
  at ``daily_report_hour_utc``.
* **Owner commands** (``commands.TelegramCommands``): ``/status``, ``/stop``,
  ``/resume``, ``/report``.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

import asyncpg

from arbitrage.alerts.messages import exchange_name
from arbitrage.alerts.sender import AlertQueue
from arbitrage.clock import Clock
from arbitrage.config import ExecutionSection
from arbitrage.engine.constraints import floor_amount
from arbitrage.execution import messages
from arbitrage.execution.accounts import AccountReader, Balance
from arbitrage.execution.check import AccountSnapshot, Level, evaluate
from arbitrage.execution.decision import Decider, Holdings, Plan, median_mid
from arbitrage.execution.inventory import Inventory, free_of
from arbitrage.execution.journal import utc, write_outcome
from arbitrage.execution.orders import ClientOrderIds, OrderGateway
from arbitrage.execution.position import PositionOutcome, PositionStatus, execute_position
from arbitrage.execution.report import HoldingsView, load_summary, render_report
from arbitrage.execution.risk import NS_PER_H, Risk
from arbitrage.fees import FeeSchedule
from arbitrage.logs import get_logger, redact
from arbitrage.market_registry import MarketRegistry
from arbitrage.orderbook.store import BookStore
from arbitrage.storage.ledger import (
    last_event,
    last_stop_or_resume,
    leg_alone_times,
    open_position_ids,
    realised_pnl,
    record_balances,
    record_event,
    settle_open_positions,
)
from arbitrage.storage.migrate import apply_migrations
from arbitrage.storage.writer import ConnectFn

_log = get_logger(__name__)

Sleep = Callable[[float], Awaitable[None]]
SHUTDOWN_WAIT_S = 25.0  # the container's stop grace period is 30 s
RECONCILE_DELAY_S = 1.0  # after a position, before reading the balances
GAP_RECHECK_S = 3.0  # a gap is read again once before stopping the link
KIND = "execution"  # Telegram sender kind


class ExecutionEngine:
    def __init__(
        self,
        execution: ExecutionSection,
        *,
        store: BookStore,
        markets: MarketRegistry,
        fees: FeeSchedule,
        clock: Clock,
        alerts: AlertQueue,
        gateways: Mapping[str, OrderGateway],
        readers: Mapping[str, AccountReader],
        connect: ConnectFn,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._execution = execution
        self._symbol = execution.symbol
        self._asset = execution.asset
        self._exchanges = tuple(e.value for e in execution.exchanges)
        self._directions = (
            (self._exchanges[0], self._exchanges[1]),
            (self._exchanges[1], self._exchanges[0]),
        )
        self._store = store
        self._markets = markets
        self._fees = fees
        self._clock = clock
        self._alerts = alerts
        self._gateways = dict(gateways)
        self._readers = dict(readers)
        self._connect = connect
        self._sleep = sleep
        self.decider = Decider(execution, store=store, markets=markets, fees=fees)
        self.inventory = Inventory(self._exchanges, self._asset, execution.allocation_usdc)
        self.risk = Risk(execution)
        self._ids = ClientOrderIds(clock)
        self._conn: asyncpg.Connection | None = None
        self._db_lock = asyncio.Lock()
        self._ready = False
        self._closing = False
        self._start_error: str | None = None
        self._executing = False
        self._task: asyncio.Task[None] | None = None
        self._skips: Counter[str] = Counter()
        self._positions: Counter[str] = Counter()
        self._last_position: str | None = None
        self._blocked_since: dict[tuple[str, str], int] = {}
        self._blocked_alerted: set[tuple[str, str]] = set()
        self._report_day: str | None = None
        self._report_mid: Decimal | None = None
        self._last_mid: Decimal | None = None
        self._background: set[asyncio.Task[None]] = set()

    # -- state -----------------------------------------------------------------------------

    def state(self) -> str:
        if not self._ready:
            return f"starting ({self._start_error})" if self._start_error else "starting"
        if self._executing:
            return "executing a position"
        return self.risk.blocking_reason(self._clock.time_ns()) or "trading"

    def health(self) -> dict[str, Any]:
        holdings = self.inventory.holdings() if self.inventory.ready else {}
        return {
            "state": self.state(),
            "positions": dict(self._positions),
            "skips": dict(self._skips),
            "holdings": {
                ex: {"usdc": str(h.usdc), self._asset: str(h.asset)} for ex, h in holdings.items()
            },
            "last_position": self._last_position,
        }

    # -- trigger (synchronous, on the event loop) -------------------------------------------

    def on_book_changed(self, exchange: str, symbol: str) -> None:
        if (
            not self._ready
            or self._executing
            or self._closing
            or symbol != self._symbol
            or exchange not in self._exchanges
        ):
            return
        now_utc = self._clock.time_ns()
        if self.risk.blocking_reason(now_utc) is not None:
            return
        holdings = self.inventory.holdings()
        now_mono = self._clock.monotonic_ns()
        for buy, sell in self._directions:
            try:
                result = self.decider.decide(buy, sell, holdings, now_mono, now_utc)
            except Exception:
                _log.exception("execution_decision_failed", buy=buy, sell=sell)
                return
            if isinstance(result, Plan):
                self._executing = True
                self._task = asyncio.create_task(self._run(result), name="execution-position")
                return
            self._skips[result.value] += 1

    # -- position --------------------------------------------------------------------------

    async def _run(self, plan: Plan) -> None:
        try:
            _log.info(
                "execution_decided",
                buy_exchange=plan.buy_exchange,
                sell_exchange=plan.sell_exchange,
                quantity=str(plan.quantity),
                net_bps=f"{plan.net_bps:.2f}",
                buy_quote=str(plan.buy_quote),
            )
            outcome = await execute_position(
                plan, self._gateways, self._ids, self._clock, self._floor_quantity
            )
            for order in outcome.orders:
                self.inventory.apply(order)
            self._log_outcome(outcome)
            try:
                async with self._db_lock:
                    await write_outcome(await self._db(), outcome)
            except Exception as exc:
                _log.exception("execution_ledger_failed")
                self._drop_db()
                await self._stop(f"ledger write failed: {_text(exc)}")
            self._after(outcome)
            await self._sleep(RECONCILE_DELAY_S)
            await self._reconcile(record=True)
        except Exception as exc:
            _log.exception("execution_position_failed")
            await self._stop(f"unexpected error during a position: {_text(exc)}")
        finally:
            self._executing = False

    def _floor_quantity(self, exchange: str, quantity: Decimal) -> Decimal:
        spec = self._markets.get(exchange, self._symbol)
        return floor_amount(spec, quantity) if spec is not None else quantity

    def _log_outcome(self, outcome: PositionOutcome) -> None:
        plan = outcome.plan
        self._positions[outcome.status.value] += 1
        net = outcome.net_bps
        self._last_position = (
            f"{utc(plan.decided_utc_ns).isoformat(timespec='seconds')}"
            f" {plan.buy_exchange}->{plan.sell_exchange} {outcome.status.value}"
            + (f" {net:.1f} bps" if net is not None else "")
        )
        _log.info(
            "execution_position",
            status=outcome.status.value,
            buy_exchange=plan.buy_exchange,
            sell_exchange=plan.sell_exchange,
            quantity=str(plan.quantity),
            detected_net_bps=f"{plan.net_bps:.2f}",
            realised_net_bps=None if net is None else f"{net:.2f}",
            pnl_usdc=str(outcome.pnl_usdc),
            note=outcome.note,
            orders=[
                {
                    "role": o.request.role,
                    "exchange": o.exchange.value,
                    "side": o.request.side.value,
                    "client_order_id": o.client_order_id,
                    "exchange_order_id": o.exchange_order_id,
                    "status": o.status.value,
                    "filled_quantity": str(o.filled_quantity),
                    "filled_quote": str(o.filled_quote),
                    "fills": len(o.fills),
                    "answer_ms": None
                    if o.acknowledged_utc_ns is None
                    else round((o.acknowledged_utc_ns - o.sent_utc_ns) / 1e6, 1),
                    "error": o.error,
                }
                for o in outcome.orders
            ],
        )

    def _after(self, outcome: PositionOutcome) -> None:
        """Risk consequences of an outcome, and its announcement."""
        now = self._clock.time_ns()
        self._alert(messages.position_closed(outcome, self._asset))
        if outcome.status is PositionStatus.UNRESOLVED:
            self._stop_now(f"position unresolved: {outcome.note}")
            return
        if outcome.api_errors and self.risk.api_errors(outcome.api_errors, now):
            self._stop_now("burst of API errors (orders rejected or unanswered)")
        if outcome.leg_alone:
            limit = self._execution.leg_alone_kill_switch
            if self.risk.leg_alone(now):
                self._stop_now(f"{limit.max_events} legs left alone within {limit.window_h} h")
            elif self.risk.paused_until_ns is not None:
                self._announce_pause()
        if outcome.status is not PositionStatus.FAILED and self.risk.realised(
            outcome.pnl_usdc, now
        ):
            self._announce_pause()

    # -- kill switch and pauses --------------------------------------------------------------

    def _stop_now(self, reason: str) -> None:
        if self.risk.stop(reason):
            _log.warning("execution_stopped", reason=reason)
            self._alert(messages.stopped(reason))
            self._spawn_event("stop", reason)

    async def _stop(self, reason: str) -> None:
        if self.risk.stop(reason):
            _log.warning("execution_stopped", reason=reason)
            self._alert(messages.stopped(reason))
            await self._event("stop", reason)

    def _announce_pause(self) -> None:
        until, reason = self.risk.paused_until_ns, self.risk.pause_reason
        if until is None or reason is None:
            return
        _log.warning("execution_paused", reason=reason, until=utc(until).isoformat())
        self._alert(messages.paused(reason, until))
        self._spawn_event("pause", f"{reason} until {utc(until).isoformat()}")

    # -- start -------------------------------------------------------------------------------

    async def start(self) -> None:
        """Prepare the link; raises when it cannot (retried by ``run``)."""
        now = self._clock.time_ns()
        async with self._db_lock:
            conn = await self._db()
            last = await last_stop_or_resume(conn)
            open_ids = await open_position_ids(conn)
            window = self._execution.leg_alone_kill_switch.window_h
            since = utc(now) - timedelta(hours=float(window))
            resumed = await last_event(conn, "resume")
            if resumed is not None and resumed[0] > since:
                since = resumed[0]  # the owner's /resume resets the count
            legs = await leg_alone_times(conn, since)
            day_start = utc(now).replace(hour=0, minute=0, second=0, microsecond=0)
            day_pnl = await realised_pnl(conn, day_start)
            report = await last_event(conn, "daily_report")
        if last is not None and last[0] == "stop":
            self.risk.stop(last[1] or "kill switch engaged before the restart")
        if open_ids:
            self.risk.stop(
                f"position(s) {', '.join(map(str, open_ids))} left open (unresolved or"
                " interrupted): settle them on the exchanges, then /resume"
            )
        for at in legs:
            self.risk.leg_alone(int(at.timestamp() * 1e9))
        self.risk.realised(day_pnl, now)
        if report is not None:
            detail = _json(report[1])
            self._report_day = detail.get("day")
            mid = detail.get("mid")
            self._report_mid = Decimal(mid) if mid else None
        for gateway in self._gateways.values():
            await gateway.refresh_session()
        snapshots = await self._snapshots()
        _, findings = evaluate(self._execution, self._fees, snapshots)
        errors = [f.message for f in findings if f.level is Level.ERROR]
        for finding in findings:
            _log.warning(
                "execution_account_check", level=finding.level.value, message=finding.message
            )
        if errors:
            self.risk.stop("account check: " + "; ".join(errors))
        mid = sum((s.mid for s in snapshots), Decimal(0)) / len(snapshots)
        self._last_mid = mid
        self.inventory.baseline(
            {s.exchange.value: free_of(s.balances, self._asset) for s in snapshots}, mid
        )
        await self._record_balances({s.exchange.value: s.balances for s in snapshots}, "start")
        await self._event("start", self.state())
        self._ready = True
        self._start_error = None
        _log.info("execution_started", state=self.state())
        self._alert(messages.live_started(self._execution, self.state(), self.inventory.holdings()))

    async def _snapshots(self) -> list[AccountSnapshot]:
        snapshots = []
        for exchange in self._exchanges:
            reader = self._readers[exchange]
            snapshots.append(
                AccountSnapshot(
                    exchange=reader.exchange,
                    balances=await reader.balances(),
                    fee=await reader.trading_fee(self._symbol),
                    rules=await reader.market_rules(self._symbol),
                    mid=await reader.mid_price(self._symbol),
                )
            )
        return snapshots

    # -- periodic work -----------------------------------------------------------------------

    async def run(self) -> None:
        """Start, then the periodic work, until cancelled."""
        interval = float(self._execution.reconcile_interval_s)
        while not self._ready:
            try:
                await self.start()
            except Exception as exc:
                error = _text(exc)
                _log.exception("execution_start_failed")
                if self._start_error is None:
                    self._alert(messages.start_failed(self._execution, error))
                self._start_error = error
                self._drop_db()
                await self._sleep(interval)
        while True:
            await self._sleep(interval)
            if self._executing:
                continue
            try:
                for gateway in self._gateways.values():
                    await gateway.refresh_session()
                await self._reconcile(record=False)
                self._check_blocked()
                await self._daily_report()
            except Exception:
                _log.exception("execution_periodic_failed")

    async def _reconcile(self, *, record: bool) -> None:
        balances = await self._read_balances()
        mid = await self._mid()
        tolerance = self._execution.balance_tolerance_usdc
        gaps = self.inventory.reconcile(self._free(balances), mid, tolerance)
        if gaps:
            await self._sleep(GAP_RECHECK_S)
            balances = await self._read_balances()
            gaps = self.inventory.reconcile(self._free(balances), mid, tolerance)
        if gaps:
            text = messages.balance_gaps(gaps, self._asset)
            _log.warning("execution_balance_gap", gaps=[g.describe(self._asset) for g in gaps])
            await self._event("balance_gap", text)
            await self._stop("balance gap: " + "; ".join(g.describe(self._asset) for g in gaps))
        if record or gaps:
            await self._record_balances(balances, "reconcile")

    async def _read_balances(self) -> dict[str, Mapping[str, Balance]]:
        return {ex: await self._readers[ex].balances() for ex in self._exchanges}

    def _free(
        self, balances: Mapping[str, Mapping[str, Balance]]
    ) -> dict[str, tuple[Decimal, Decimal]]:
        return {ex: free_of(b, self._asset) for ex, b in balances.items()}

    async def _mid(self) -> Decimal:
        """Asset price: mid of the link's valid books, else of the reference books, else
        read over REST."""
        now = self._clock.monotonic_ns()
        mid = median_mid(self._store, self._exchanges, self._symbol, now)
        if mid is None:
            mid = self.decider.reference_mid(now)
        if mid is None:
            mid = await self._readers[self._exchanges[0]].mid_price(self._symbol)
        self._last_mid = mid
        return mid

    def _check_blocked(self) -> None:
        now = self._clock.time_ns()
        holdings = self.inventory.holdings()
        limit_ns = int(self._execution.blocked_alert_after_h * NS_PER_H)
        for direction in self._directions:
            if not self._blocked(direction, holdings):
                self._blocked_since.pop(direction, None)
                self._blocked_alerted.discard(direction)
                continue
            since = self._blocked_since.setdefault(direction, now)
            if now - since >= limit_ns and direction not in self._blocked_alerted:
                self._blocked_alerted.add(direction)
                text = messages.blocked(
                    *direction, self._asset, self._execution.blocked_alert_after_h
                )
                self._alert(text)
                self._spawn_event("blocked", text)

    def _blocked(self, direction: tuple[str, str], holdings: Mapping[str, Holdings]) -> bool:
        buy, sell = direction
        mid = self._last_mid
        if mid is None:
            return False
        position = self._execution.position_usdc
        quantity = (position / mid).quantize(Decimal("0.001"), rounding=ROUND_DOWN)
        buy_fee = self._fees.taker_fee(buy, self._symbol)
        sell_fee = self._fees.taker_fee(sell, self._symbol)
        return holdings[buy].usdc < quantity * mid * (1 + buy_fee) or holdings[
            sell
        ].asset < quantity * (1 + sell_fee)

    def blocked_directions(self) -> list[str]:
        return [
            f"{exchange_name(buy)} -> {exchange_name(sell)}" for buy, sell in self._blocked_since
        ]

    async def _daily_report(self) -> None:
        now = utc(self._clock.time_ns())
        if now.hour < self._execution.daily_report_hour_utc:
            return
        day_end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day = (day_end - timedelta(days=1)).date().isoformat()
        if self._report_day == day:
            return
        text, mid = await self._report(day_end - timedelta(days=1), day_end, title=None)
        self._alert(text)
        self._report_day, self._report_mid = day, mid
        await self._event("daily_report", json.dumps({"day": day, "mid": str(mid)}))

    async def _report(
        self, start: datetime, end: datetime, *, title: str | None
    ) -> tuple[str, Decimal]:
        async with self._db_lock:
            summary = await load_summary(await self._db(), start, end)
        mid = await self._mid()
        holdings = HoldingsView(self._free(await self._read_balances()), mid)
        text = render_report(
            summary, self._asset, holdings, self._report_mid, self.state(), title=title
        )
        return text, mid

    # -- owner commands ------------------------------------------------------------------------

    async def command(self, text: str) -> str:
        """Answer one of the owner's commands (``commands.TelegramCommands``)."""
        word = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
        if word == "/status":
            holdings = self.inventory.holdings() if self.inventory.ready else {}
            return messages.status(
                self._execution,
                self.state(),
                holdings,
                self.risk.day_pnl(self._clock.time_ns()),
                self.blocked_directions(),
                self._last_position,
            )
        if word == "/stop":
            await self._stop("owner's /stop")
            return f"Stopped. State: {self.state()}"
        if word == "/resume":
            return await self._resume()
        if word == "/report":
            end = utc(self._clock.time_ns())
            text, _ = await self._report(end - timedelta(days=1), end, title="last 24 h")
            return text
        return messages.COMMANDS

    async def _resume(self) -> str:
        if not self._ready:
            return f"Not started yet: {self.state()}"
        if self._executing:
            return "A position is in progress; try again in a few seconds."
        now = self._clock.time_ns()
        snapshots = await self._snapshots()
        _, findings = evaluate(self._execution, self._fees, snapshots)
        errors = [f.message for f in findings if f.level is Level.ERROR]
        if errors:
            return "Not resumed, account check: " + "; ".join(errors)
        async with self._db_lock:
            settled = await settle_open_positions(await self._db(), closed_at=utc(now))
        mid = sum((s.mid for s in snapshots), Decimal(0)) / len(snapshots)
        self._last_mid = mid
        self.inventory.baseline(
            {s.exchange.value: free_of(s.balances, self._asset) for s in snapshots}, mid
        )
        await self._record_balances({s.exchange.value: s.balances for s in snapshots}, "resume")
        self.risk.resume()
        self._blocked_since.clear()
        self._blocked_alerted.clear()
        detail = f"settled positions {settled}" if settled else ""
        await self._event("resume", detail)
        _log.warning("execution_resumed", settled=settled)
        text = messages.live_started(self._execution, self.state(), self.inventory.holdings())
        return text.replace("LIVE:", "RESUMED:", 1)

    # -- shutdown ------------------------------------------------------------------------------

    async def close(self) -> None:
        """Start no new position, wait for the one in progress, release the connections."""
        self._closing = True
        task = self._task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), SHUTDOWN_WAIT_S)
            except TimeoutError:
                _log.error("execution_shutdown_with_position_in_progress")
        if self._background:
            # Events (stop, pause) still being recorded.
            await asyncio.wait(set(self._background), timeout=5)
        closed: set[int] = set()
        for gateway in self._gateways.values():
            await gateway.close()
            closed.add(id(gateway))
        for reader in self._readers.values():
            if id(reader) not in closed:
                await reader.close()
        self._drop_db()

    # -- database --------------------------------------------------------------------------------

    async def _db(self) -> asyncpg.Connection:
        """The ledger connection (call under ``_db_lock``); migrations applied once."""
        if self._conn is None or self._conn.is_closed():
            conn = await self._connect()
            await apply_migrations(conn)
            self._conn = conn
        return self._conn

    def _drop_db(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None and not conn.is_closed():
            conn.terminate()

    def _spawn_event(self, kind: str, detail: str) -> None:
        """Record an event without waiting (from synchronous code)."""
        task = asyncio.create_task(self._event(kind, detail), name="execution-event")
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _event(self, kind: str, detail: str) -> None:
        try:
            async with self._db_lock:
                await record_event(await self._db(), kind, detail, at=utc(self._clock.time_ns()))
        except Exception:
            _log.exception("execution_event_not_recorded", kind=kind, detail=detail)
            self._drop_db()

    async def _record_balances(
        self, balances: Mapping[str, Mapping[str, Balance]], source: str
    ) -> None:
        at = utc(self._clock.time_ns())
        try:
            async with self._db_lock:
                conn = await self._db()
                for exchange, rows in balances.items():
                    await record_balances(conn, exchange, rows.values(), read_at=at, source=source)
        except Exception:
            _log.exception("execution_balances_not_recorded")
            self._drop_db()

    def _alert(self, text: str) -> None:
        self._alerts.submit(text, KIND)


def _text(exc: BaseException) -> str:
    return redact(f"{type(exc).__name__}: {exc}")[:300]


def _json(detail: str) -> dict[str, Any]:
    try:
        value = json.loads(detail)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
