"""Builds the connectors of the enabled exchanges."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from arbitrage.clock import Clock
from arbitrage.config import AppConfig, ConfigError
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.ccxt_connector import CcxtConnector, ExchangeFactory, make_ccxt_factory
from arbitrage.connectors.exchanges import PROFILES

Sleep = Callable[[float], Awaitable[None]]
# (exchange, factory of ccxt instances) -> factory used by the connector instead.
FactoryWrapper = Callable[[str, ExchangeFactory], ExchangeFactory]


def build_connectors(
    config: AppConfig,
    sink: MarketDataSink,
    clock: Clock,
    *,
    extra_mixins: Sequence[type] = (),
    wrap_factory: FactoryWrapper | None = None,
    sleep: Callable[[str], Sleep] | None = None,
) -> list[MarketDataConnector]:
    """One connector per enabled exchange, for every configured symbol.

    The keyword arguments are for the recording and replay tools (``arbitrage.replay``):
    ``extra_mixins`` go before the exchange's own ccxt mixins, ``wrap_factory`` wraps the
    factory of ccxt instances, and ``sleep`` gives the connector's backoff sleep per
    exchange.
    """
    connectors: list[MarketDataConnector] = []
    for exchange_id in config.enabled_exchanges:
        profile = PROFILES.get(exchange_id)
        if profile is None:
            raise ConfigError(
                f"exchange '{exchange_id.value}' is enabled but has no connector yet; "
                "disable it in the configuration"
            )
        factory = make_ccxt_factory(
            profile.ccxt_id,
            profile.ccxt_options,
            rest_timeout_s=config.connectors.rest_timeout_s,
            mixins=(*extra_mixins, *profile.ccxt_mixins),
        )
        if wrap_factory is not None:
            factory = wrap_factory(exchange_id.value, factory)
        connectors.append(
            CcxtConnector(
                exchange=exchange_id.value,
                symbols=config.symbols,
                depth=config.detection.order_book_depth,
                settings=config.connectors,
                factory=factory,
                sink=sink,
                clock=clock,
                watch_limit=profile.watch_limit,
                gap_recovery=profile.gap_recovery,
                guard=profile.guard,
                crossed_book_self_corrects=profile.crossed_book_self_corrects,
                skipped_symbols=config.skipped_symbols(exchange_id),
                sleep=sleep(exchange_id.value) if sleep is not None else asyncio.sleep,
            )
        )
    return connectors
