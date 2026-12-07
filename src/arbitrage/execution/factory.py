"""Builds the execution engine in ``live`` mode: the only place where the exchange keys
are read by the running service (D39)."""

from __future__ import annotations

from arbitrage.alerts.sender import AlertQueue
from arbitrage.clock import Clock
from arbitrage.config import Settings
from arbitrage.execution.accounts import READERS, AccountReader
from arbitrage.execution.credentials import load_credentials, private_exchange
from arbitrage.execution.engine import ExecutionEngine
from arbitrage.execution.orders import GATEWAYS, OrderGateway
from arbitrage.market_registry import MarketRegistry
from arbitrage.orderbook.store import BookStore
from arbitrage.storage.writer import ConnectFn


def build_execution(
    settings: Settings,
    *,
    store: BookStore,
    markets: MarketRegistry,
    clock: Clock,
    alerts: AlertQueue,
    connect: ConnectFn,
) -> ExecutionEngine:
    """One ccxt instance per exchange, shared by its account reader and its order
    gateway. Raises ``CredentialsError`` when a key is missing: the service stops at once."""
    config = settings.config
    execution = config.execution
    if execution is None:  # refused by the configuration in live mode
        raise RuntimeError("live mode without an execution section")
    gateways: dict[str, OrderGateway] = {}
    readers: dict[str, AccountReader] = {}
    for exchange in execution.exchanges:
        instance = private_exchange(
            load_credentials(exchange), timeout_s=config.connectors.rest_timeout_s
        )
        readers[exchange.value] = READERS[exchange](instance)
        gateways[exchange.value] = GATEWAYS[exchange](
            instance, execution.symbol, clock, timeout_s=float(execution.order_timeout_s)
        )
    return ExecutionEngine(
        execution,
        store=store,
        markets=markets,
        fees=settings.fees,
        clock=clock,
        alerts=alerts,
        gateways=gateways,
        readers=readers,
        connect=connect,
    )
