"""Trading fee model (specification section 6.3, ``config/fees.yaml``).

Rates are fractions (``Decimal("0.001")`` = 0.1 %). The detection engine charges the taker
rate on both legs, which are market (aggressive) orders.

The engine depends only on ``FeeProvider``. Phase 1 uses ``FeeSchedule``, the static
schedule of ``config/fees.yaml``. Phase 2 may add a provider that reads the account's
actual rates through each exchange's authenticated API. That provider is not implemented:
phase 1 uses no API key.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from arbitrage.config import REFERENCE_CURRENCY, ConfigError, ExchangeId, format_errors, read_yaml

# Sanity bounds: spot fee rates are far below 1 %; a larger value is a typo (0.1 vs 0.001).
_MAX_RATE = Decimal("0.01")


class FeeRates(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    taker: Decimal = Field(ge=0, lt=_MAX_RATE)
    maker: Decimal = Field(gt=-_MAX_RATE, lt=_MAX_RATE)  # negative = rebate
    source: str  # official page or endpoint the rate was read from
    verified: date  # when it was checked
    to_verify: bool = False  # not read on the fee schedule page itself (see note)
    note: str | None = None

    @field_validator("source")
    @classmethod
    def _https(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("must be an https:// URL")
        return value


class ExchangeFees(FeeRates):
    markets: dict[str, FeeRates] = {}  # per-market overrides, keyed by unified symbol

    @field_validator("markets")
    @classmethod
    def _usdt_symbols(cls, value: dict[str, FeeRates]) -> dict[str, FeeRates]:
        for symbol in value:
            base, _, quote = symbol.partition("/")
            if not base or quote != REFERENCE_CURRENCY:
                raise ValueError(f"{symbol!r} is not an <ASSET>/{REFERENCE_CURRENCY} symbol")
        return value


class _FeeFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    exchanges: dict[ExchangeId, ExchangeFees]


class FeeProvider(Protocol):
    def taker_fee(self, exchange: str, symbol: str) -> Decimal:
        """Taker rate charged on ``symbol`` at ``exchange`` (raises ``KeyError`` if unknown)."""
        ...


class FeeSchedule:
    """Static fee schedule (``config/fees.yaml``)."""

    def __init__(self, exchanges: Mapping[str, ExchangeFees]) -> None:
        self._exchanges = dict(exchanges)

    @classmethod
    def load(cls, path: Path) -> FeeSchedule:
        raw = read_yaml(path)
        try:
            parsed = _FeeFile.model_validate(raw)
        except ValidationError as exc:
            raise ConfigError(format_errors(f"invalid fee schedule in {path}:", exc)) from exc
        return cls({exchange.value: fees for exchange, fees in parsed.exchanges.items()})

    def rates(self, exchange: str, symbol: str) -> FeeRates:
        fees = self._exchanges[exchange]
        return fees.markets.get(symbol, fees)

    def taker_fee(self, exchange: str, symbol: str) -> Decimal:
        return self.rates(exchange, symbol).taker

    def missing(self, exchanges: Iterable[str]) -> list[str]:
        """Exchanges among ``exchanges`` that have no fee entry."""
        return [exchange for exchange in exchanges if exchange not in self._exchanges]

    def to_verify(self) -> list[str]:
        """``exchange`` or ``exchange symbol`` entries marked ``to_verify``."""
        flagged = []
        for exchange, fees in self._exchanges.items():
            if fees.to_verify:
                flagged.append(exchange)
            flagged.extend(
                f"{exchange} {symbol}" for symbol, rates in fees.markets.items() if rates.to_verify
            )
        return flagged
