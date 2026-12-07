"""Holdings of the execution link and balance reconciliation (milestone 2.3, D39).

Two figures per exchange, both moved by the fills of the engine's own orders:

* the **expected balances**: what the account should hold. Each reconciliation compares
  them with the balances read; a gap above the tolerance (USDC, the asset valued at the
  mid price) stops the link (kill switch), otherwise the read balances become the new
  expectation;
* the **holdings**: what the engine may trade. At each baseline (start, resume by the
  owner) they are the free balances capped at half of the allocation each, USDC and the
  asset's value (the engine never uses more than ``allocation_usdc`` per exchange, D37);
  they never exceed the free balances read.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from arbitrage.config import REFERENCE_CURRENCY
from arbitrage.execution.accounts import Balance
from arbitrage.execution.decision import Holdings
from arbitrage.execution.orders import OrderResult

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class BalanceGap:
    exchange: str
    usdc_expected: Decimal
    usdc_read: Decimal
    asset_expected: Decimal
    asset_read: Decimal
    value_usdc: Decimal  # |USDC gap| + |asset gap| x mid

    def describe(self, asset: str) -> str:
        return (
            f"{self.exchange}: USDC {self.usdc_read:f} read, {self.usdc_expected:f} expected;"
            f" {asset} {self.asset_read:f} read, {self.asset_expected:f} expected"
            f" (gap worth {self.value_usdc:.2f} USDC)"
        )


def free_of(balances: Mapping[str, Balance], asset: str) -> tuple[Decimal, Decimal]:
    """(free USDC, free asset) of a balance read."""
    usdc = balances.get(REFERENCE_CURRENCY)
    held = balances.get(asset)
    return (
        usdc.free if usdc is not None else _ZERO,
        held.free if held is not None else _ZERO,
    )


class Inventory:
    def __init__(self, exchanges: Iterable[str], asset: str, allocation_usdc: Decimal) -> None:
        self._exchanges = tuple(exchanges)
        self._asset = asset
        self._half = allocation_usdc / 2
        self._expected: dict[str, list[Decimal]] = {}
        self._holdings: dict[str, list[Decimal]] = {}

    @property
    def ready(self) -> bool:
        return bool(self._holdings)

    def baseline(self, read: Mapping[str, tuple[Decimal, Decimal]], mid: Decimal) -> None:
        """New expectation and holdings from free balances (USDC, asset) read now."""
        for exchange in self._exchanges:
            usdc, asset = read[exchange]
            self._expected[exchange] = [usdc, asset]
            self._holdings[exchange] = [min(usdc, self._half), min(asset, self._half / mid)]

    def apply(self, result: OrderResult) -> None:
        """Account for the fills of one of the engine's orders."""
        asset_delta, usdc_delta = result.deltas()
        exchange = result.exchange.value
        for figures in (self._expected[exchange], self._holdings[exchange]):
            figures[0] += usdc_delta
            figures[1] += asset_delta

    def reconcile(
        self,
        read: Mapping[str, tuple[Decimal, Decimal]],
        mid: Decimal,
        tolerance_usdc: Decimal,
    ) -> list[BalanceGap]:
        """Compare with the free balances read; adopt them when every gap is tolerated."""
        gaps = []
        for exchange in self._exchanges:
            usdc, asset = read[exchange]
            usdc_expected, asset_expected = self._expected[exchange]
            value = abs(usdc - usdc_expected) + abs(asset - asset_expected) * mid
            if value > tolerance_usdc:
                gaps.append(BalanceGap(exchange, usdc_expected, usdc, asset_expected, asset, value))
        if gaps:
            return gaps
        for exchange in self._exchanges:
            usdc, asset = read[exchange]
            self._expected[exchange] = [usdc, asset]
            holdings = self._holdings[exchange]
            holdings[0] = max(min(holdings[0], usdc), _ZERO)
            holdings[1] = max(min(holdings[1], asset), _ZERO)
        return []

    def holdings(self) -> dict[str, Holdings]:
        return {ex: Holdings(usdc=h[0], asset=h[1]) for ex, h in self._holdings.items()}

    def expected(self) -> dict[str, tuple[Decimal, Decimal]]:
        return {ex: (e[0], e[1]) for ex, e in self._expected.items()}
