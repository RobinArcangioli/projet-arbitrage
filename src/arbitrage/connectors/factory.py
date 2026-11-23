"""Builds the connectors of the enabled exchanges."""

from __future__ import annotations

from arbitrage.clock import Clock
from arbitrage.config import AppConfig, ConfigError
from arbitrage.connectors.base import MarketDataConnector, MarketDataSink
from arbitrage.connectors.ccxt_connector import CcxtConnector, make_ccxt_factory
from arbitrage.connectors.exchanges import PROFILES


def build_connectors(
    config: AppConfig, sink: MarketDataSink, clock: Clock
) -> list[MarketDataConnector]:
    connectors: list[MarketDataConnector] = []
    for exchange_id in config.enabled_exchanges:
        profile = PROFILES.get(exchange_id)
        if profile is None:
            raise ConfigError(
                f"exchange '{exchange_id.value}' is enabled but has no connector yet; "
                "disable it in the configuration"
            )
        connectors.append(
            CcxtConnector(
                exchange=exchange_id.value,
                symbols=config.symbols,
                depth=config.detection.order_book_depth,
                settings=config.connectors,
                factory=make_ccxt_factory(
                    profile.ccxt_id,
                    profile.ccxt_options,
                    rest_timeout_s=config.connectors.rest_timeout_s,
                    mixins=profile.ccxt_mixins,
                ),
                sink=sink,
                clock=clock,
                watch_limit=profile.watch_limit,
                gap_recovery=profile.gap_recovery,
                guard=profile.guard,
            )
        )
    return connectors
