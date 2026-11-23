"""Trading constraints of every watched market, as discovered at each session start."""

from __future__ import annotations

from collections.abc import Iterable

from arbitrage.models import MarketSpec


class MarketRegistry:
    """Latest ``MarketSpec`` per (exchange, symbol). Used by the detection engine
    (milestone 3) for minimum amounts and precision, and shown in ``/health``."""

    def __init__(self) -> None:
        self._specs: dict[tuple[str, str], MarketSpec] = {}

    def update(self, specs: Iterable[MarketSpec]) -> list[MarketSpec]:
        """Store ``specs``; return those that are new or changed."""
        changed: list[MarketSpec] = []
        for spec in specs:
            key = (spec.exchange, spec.symbol)
            if self._specs.get(key) != spec:
                self._specs[key] = spec
                changed.append(spec)
        return changed

    def get(self, exchange: str, symbol: str) -> MarketSpec | None:
        return self._specs.get((exchange, symbol))

    def __len__(self) -> int:
        return len(self._specs)
