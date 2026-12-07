"""Shared test helpers."""

from __future__ import annotations

import asyncio
import contextlib
import copy
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import yaml

from arbitrage.alerts.sender import TelegramSender
from arbitrage.clock import ManualClock
from arbitrage.config import (
    AppConfig,
    ConnectorSection,
    ExchangeId,
    ExecutionSection,
    PriceCoherenceSection,
    Secrets,
)
from arbitrage.engine.economics import trade_economics
from arbitrage.engine.types import Fill, OpportunityClosed, OpportunityOpened
from arbitrage.execution.decision import Plan
from arbitrage.execution.orders import (
    OrderRequest,
    OrderResult,
    OrderStatus,
    Side,
    TradeFill,
)
from arbitrage.fees import ExchangeFees, FeeSchedule
from arbitrage.models import (
    BookLevel,
    ConnectorEvent,
    ConnectorEventKind,
    InvalidationReason,
    MarketSpec,
    OrderBook,
    OrderBookUpdate,
    PrecisionMode,
)
from arbitrage.orderbook.store import FreshnessPolicy

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIPPED_CONFIG = REPO_ROOT / "config" / "config.yaml"
SHIPPED_FEES = REPO_ROOT / "config" / "fees.yaml"

BASE_CONFIG: dict[str, Any] = {
    "app": {"log_level": "INFO", "mode": "alert_only"},
    "http": {"host": "127.0.0.1", "port": 8100},
    "exchanges": {"binance": {"enabled": True}, "okx": {"enabled": False}},
    "assets": ["BTC", "ETH", "SOL"],
    "reference_currency": "USDC",
    "detection": {
        "order_book_depth": 20,
        "max_book_age_ms": 1500,
        "max_exchange_lag_ms": 1000,
        "min_net_profit_bps": 10,
        "min_net_profit_usdc": 5,
        "min_persistence_ms": 300,
        "close_grace_ms": 200,
        "reference_trade_size_usdc": 5000,
        "max_trade_size_usdc": 50000,
        "rebalancing_cost_bps": 2,
    },
}


def config_dict(**overrides: Any) -> dict[str, Any]:
    """BASE_CONFIG with top-level keys replaced; nested dicts are merged one level deep."""
    data = copy.deepcopy(BASE_CONFIG)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    return data


def make_config(**overrides: Any) -> AppConfig:
    return AppConfig.model_validate(config_dict(**overrides))


def write_yaml(path: Path, data: Any) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def make_fees(default_taker: str = "0.001", **takers: str) -> FeeSchedule:
    """A fee schedule covering every exchange: ``default_taker`` unless overridden."""
    entries = {}
    for exchange in ExchangeId:
        taker = Decimal(takers.get(exchange.value, default_taker))
        entries[exchange.value] = ExchangeFees(
            taker=taker,
            maker=taker,
            source="https://example.invalid/fees",
            verified=date(2026, 11, 23),
        )
    return FeeSchedule(entries)


TEST_FEES = make_fees()


def market_spec(
    exchange: str = "binance",
    symbol: str = "BTC/USDC",
    *,
    amount_step: str | None = "0.00001",
    min_amount: str | None = None,
    min_cost_usdc: str | None = None,
    mode: PrecisionMode = PrecisionMode.TICK_SIZE,
) -> MarketSpec:
    """Market constraints; ``amount_step`` is read in ``mode`` (a step, or a digit count)."""
    return MarketSpec(
        exchange=exchange,
        symbol=symbol,
        market_id=symbol.replace("/", ""),
        precision_mode=mode,
        price_precision=Decimal("0.01"),
        amount_precision=None if amount_step is None else Decimal(amount_step),
        min_amount=None if min_amount is None else Decimal(min_amount),
        min_cost_usdc=None if min_cost_usdc is None else Decimal(min_cost_usdc),
    )


# Freshness rule of the shipped configuration (max_book_age_ms, book_silence_timeout_s,
# max_exchange_lag_ms).
TEST_FRESHNESS = FreshnessPolicy(max_age_ms=1500, max_quiet_age_ms=90_000, max_lag_ms=1000)

FAST_CONNECTOR_SETTINGS = ConnectorSection(
    initial_sync_timeout_s=1.0,
    silence_timeout_s=0.2,
    book_silence_timeout_s=0.2,
    reconnect_initial_delay_s=1.0,
    reconnect_max_delay_s=8.0,
    healthy_session_s=60.0,
    max_resyncs_per_minute=2,
    rest_timeout_s=1.0,
)


def ccxt_market(symbol: str, **overrides: Any) -> dict[str, Any]:
    """A ccxt spot market structure (https://docs.ccxt.com/#/?id=market-structure)."""
    base, _, quote = symbol.partition("/")
    market: dict[str, Any] = {
        "id": f"{base}{quote}",
        "symbol": symbol,
        "base": base,
        "quote": quote,
        "type": "spot",
        "spot": True,
        "active": True,
        "precision": {"price": 0.01, "amount": 1e-05},
        "limits": {"amount": {"min": 1e-05, "max": 9000.0}, "cost": {"min": 5.0, "max": None}},
    }
    market.update(overrides)
    return market


def ccxt_book(
    bids: Sequence[tuple[Any, Any]],
    asks: Sequence[tuple[Any, Any]],
    *,
    timestamp: int | None = None,
    nonce: int | None = None,
) -> dict[str, Any]:
    """A ccxt order book structure (levels as lists, numbers as ccxt returns them)."""
    return {
        "bids": [list(level) for level in bids],
        "asks": [list(level) for level in asks],
        "timestamp": timestamp,
        "nonce": nonce,
    }


def make_book(
    bids: Sequence[tuple[str, str]],
    asks: Sequence[tuple[str, str]],
    *,
    exchange: str = "binance",
    symbol: str = "BTC/USDC",
    received_mono_ns: int = 0,
    received_utc_ns: int = 0,
    exchange_ts_ms: int | None = None,
) -> OrderBook:
    return OrderBook(
        exchange=exchange,
        symbol=symbol,
        bids=tuple(BookLevel(Decimal(p), Decimal(a)) for p, a in bids),
        asks=tuple(BookLevel(Decimal(p), Decimal(a)) for p, a in asks),
        received_mono_ns=received_mono_ns,
        received_utc_ns=received_utc_ns,
        exchange_ts_ms=exchange_ts_ms,
        sequence=None,
    )


@dataclass
class Invalidation:
    exchange: str
    symbol: str
    reason: InvalidationReason
    detail: str | None


@dataclass
class RecordingSink:
    """MarketDataSink that records everything it receives."""

    markets: list[MarketSpec] = field(default_factory=list)
    updates: list[OrderBookUpdate] = field(default_factory=list)
    invalidations: list[Invalidation] = field(default_factory=list)
    events: list[ConnectorEvent] = field(default_factory=list)
    raw: list[tuple[str, object, int]] = field(default_factory=list)

    def on_markets(self, exchange: str, specs: Sequence[MarketSpec]) -> None:
        self.markets.extend(specs)

    def on_book_update(self, update: OrderBookUpdate) -> None:
        self.updates.append(update)

    def on_book_invalidated(
        self, exchange: str, symbol: str, reason: InvalidationReason, detail: str | None
    ) -> None:
        self.invalidations.append(Invalidation(exchange, symbol, reason, detail))

    def on_connector_event(self, event: ConnectorEvent) -> None:
        self.events.append(event)

    def on_raw_message(
        self, exchange: str, message: object, connections_alive_mono_ns: int
    ) -> None:
        self.raw.append((exchange, message, connections_alive_mono_ns))

    def events_of(self, kind: ConnectorEventKind) -> list[ConnectorEvent]:
        return [e for e in self.events if e.kind is kind]

    def invalidations_of(self, reason: InvalidationReason) -> list[Invalidation]:
        return [i for i in self.invalidations if i.reason is reason]


@dataclass
class OpportunityRecorder:
    """OpportunitySink that records the events it receives."""

    opened: list[OpportunityOpened] = field(default_factory=list)
    closed: list[OpportunityClosed] = field(default_factory=list)

    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        self.opened.append(event)

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        self.closed.append(event)


TEST_SECRETS = Secrets(
    telegram_bot_token="123456:test-token-not-real",  # type: ignore[arg-type]
    telegram_chat_id="42",  # type: ignore[arg-type]
    postgres_password="test-password",  # type: ignore[arg-type]
    _env_file=None,
)


class FakeTime:
    """ManualClock plus a ``sleep`` that advances it instantly (then yields once)."""

    def __init__(self, *, start_ms: int = 1_000, start_utc_ms: int = 1_700_000_000_000) -> None:
        self.clock = ManualClock(
            start_monotonic_ns=start_ms * 1_000_000, start_time_ns=start_utc_ms * 1_000_000
        )
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance_ms(seconds * 1000)
        await asyncio.sleep(0)

    def now_ms(self) -> float:
        return self.clock.monotonic_ns() / 1_000_000


class FakeTelegram:
    """TelegramApi double: records the messages it accepts (with the clock time) and
    raises the queued ``failures`` first, one per call."""

    def __init__(self, clock: ManualClock | None = None, failures: Sequence[Exception] = ()):
        self.clock = clock
        self.failures = list(failures)
        self.sent: list[str] = []
        self.sent_at_ms: list[float] = []
        self.calls = 0
        self.closed = False

    async def send_message(self, text: str) -> None:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(text)
        if self.clock is not None:
            self.sent_at_ms.append(self.clock.monotonic_ns() / 1_000_000)

    async def aclose(self) -> None:
        self.closed = True


async def wait_until(predicate: Callable[[], bool], within_s: float = 2.0) -> None:
    """Poll ``predicate`` until it is true; fail with TimeoutError after ``within_s``."""

    async def _poll() -> None:
        while not predicate():  # noqa: ASYNC110 - polling arbitrary state is the intent
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_poll(), within_s)


async def drain(sender: TelegramSender, within_s: float = 5.0) -> None:
    """Run ``sender`` until its queue is empty (with FakeTime, its waits take no real time)."""
    task = asyncio.create_task(sender.run())
    try:
        assert await sender.flush(within_s)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def unreachable_database() -> asyncpg.Connection:
    """``StorageWriter`` connect function for tests without PostgreSQL."""
    raise OSError("connection refused")


# -- execution (phase 2) -----------------------------------------------------------------

# The shipped link (D35-D39): SOL/USDC between Bullish and Gate EU.
EXECUTION = ExecutionSection(
    symbol="SOL/USDC",
    exchanges=(ExchangeId.BULLISH, ExchangeId.GATEEU),
    allocation_usdc=Decimal(200),
    position_usdc=Decimal(50),
    min_net_profit_bps=Decimal(15),
    daily_loss_limit_usdc=Decimal(5),
    blocked_alert_after_h=Decimal(24),
    price_coherence=PriceCoherenceSection(reference_exchanges=(ExchangeId.OKX, ExchangeId.BYBITEU)),
)


def make_plan(
    buy: str = "bullish",
    sell: str = "gateeu",
    *,
    quantity: str = "0.5",
    buy_price: str = "100",
    sell_price: str = "101",
    at_utc_ns: int = 1_700_000_000 * 10**9,
) -> Plan:
    """A position decided at these prices (one level each side), fees 0.1 % per leg."""
    amount = Decimal(quantity)
    economics = trade_economics(
        Fill(amount, amount * Decimal(buy_price), 1),
        Fill(amount, amount * Decimal(sell_price), 1),
        buy_fee_rate=Decimal("0.001"),
        sell_fee_rate=Decimal("0.001"),
        rebalancing_cost_bps=Decimal(0),
    )
    mid = (Decimal(buy_price) + Decimal(sell_price)) / 2
    return Plan("SOL/USDC", buy, sell, economics, mid, 0, at_utc_ns)


class FakeGateway:
    """OrderGateway double: each order takes the next scripted status (the last one
    repeats) and fills entirely at ``price`` without fee; ``raise`` raises instead."""

    def __init__(self, exchange: str, price: str, *script: str) -> None:
        self.exchange = ExchangeId(exchange)
        self.price = Decimal(price)
        self.script = list(script) or ["filled"]
        self.requests: list[OrderRequest] = []
        self.sessions = 0
        self.closed = False

    async def place(self, request: OrderRequest, client_order_id: str) -> OrderResult:
        self.requests.append(request)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if step == "raise":
            raise RuntimeError("connection lost")
        status = OrderStatus(step)
        fills: tuple[TradeFill, ...] = ()
        if status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED):
            quantity = request.quantity if status is OrderStatus.FILLED else request.quantity / 2
            fills = (
                TradeFill(
                    trade_id=f"t{len(self.requests)}",
                    at_utc_ms=1_700_000_000_000,
                    price=self.price,
                    quantity=quantity,
                    fee=Decimal(0),
                    fee_currency="USDC",
                    is_taker=True,
                ),
            )
        return OrderResult(
            exchange=self.exchange,
            symbol="SOL/USDC",
            request=request,
            client_order_id=client_order_id,
            status=status,
            sent_utc_ns=1_700_000_000 * 10**9,
            exchange_order_id=f"o{len(self.requests)}",
            acknowledged_utc_ns=1_700_000_000 * 10**9 + 20_000_000,
            finished_utc_ns=1_700_000_000 * 10**9 + 40_000_000,
            fills=fills,
            average_price=self.price if fills else None,
            error="refused" if status is OrderStatus.REJECTED else None,
            requested_quote=request.quote if request.side is Side.BUY else None,
        )

    async def refresh_session(self) -> None:
        self.sessions += 1

    async def close(self) -> None:
        self.closed = True


class CollectedAlerts:
    """AlertQueue double: keeps every (text, kind) submitted."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def submit(self, text: str, kind: str) -> bool:
        self.sent.append((text, kind))
        return True

    @property
    def texts(self) -> list[str]:
        return [text for text, _ in self.sent]
