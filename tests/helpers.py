"""Shared test helpers."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from arbitrage.config import AppConfig, ConnectorSection, ExchangeId
from arbitrage.engine.types import OpportunityClosed, OpportunityOpened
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
    "reference_currency": "USDT",
    "detection": {
        "order_book_depth": 20,
        "max_book_age_ms": 1500,
        "min_net_profit_bps": 10,
        "min_net_profit_usdt": 5,
        "min_persistence_ms": 300,
        "close_grace_ms": 200,
        "reference_trade_size_usdt": 5000,
        "max_trade_size_usdt": 50000,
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
    symbol: str = "BTC/USDT",
    *,
    amount_step: str | None = "0.00001",
    min_amount: str | None = None,
    min_cost_usdt: str | None = None,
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
        min_cost_usdt=None if min_cost_usdt is None else Decimal(min_cost_usdt),
    )


# Freshness rule of the shipped configuration (max_book_age_ms, book_silence_timeout_s).
TEST_FRESHNESS = FreshnessPolicy(max_age_ms=1500, max_quiet_age_ms=90_000)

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
    symbol: str = "BTC/USDT",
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


async def wait_until(predicate: Callable[[], bool], within_s: float = 2.0) -> None:
    """Poll ``predicate`` until it is true; fail with TimeoutError after ``within_s``."""

    async def _poll() -> None:
        while not predicate():  # noqa: ASYNC110 - polling arbitrary state is the intent
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_poll(), within_s)
