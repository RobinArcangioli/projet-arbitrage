"""Account check of the execution link (milestone 2.2): read-only.

Reads both accounts of the ``execution`` section (balances, the account's own trading
fees, market rules, mid price) and checks them against the configuration:

* the account's taker fee equals the one in ``fees.yaml`` (detection uses that file);
* market orders are accepted on both markets (D37);
* the position size gives a quantity, on the common quantity step, that both markets
  accept;
* each exchange holds enough USDC and enough of the asset: at least one position for
  each direction to start (below: error), and half of the allocation each (below:
  warning, the direction blocks sooner).

``python -m arbitrage.execution check [--record]``; ``--record`` also writes the balances
to the ledger (``exec_balances``). Exit code 0: no error; 1: an error found; 2: the check
could not run (configuration, keys, exchange unreachable).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

from arbitrage.config import REFERENCE_CURRENCY, ExchangeId, ExecutionSection
from arbitrage.execution.accounts import Balance, MarketRules, TradingFee
from arbitrage.fees import FeeSchedule

_ZERO = Decimal(0)
_BPS = Decimal(10_000)


class Level(StrEnum):
    OK = "ok"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Finding:
    level: Level
    message: str


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    exchange: ExchangeId
    balances: dict[str, Balance]
    fee: TradingFee
    rules: MarketRules
    mid: Decimal

    def free(self, asset: str) -> Decimal:
        balance = self.balances.get(asset)
        return balance.free if balance is not None else _ZERO

    def locked(self, asset: str) -> Decimal:
        balance = self.balances.get(asset)
        return balance.locked if balance is not None else _ZERO


def common_quantity_step(rules: Sequence[MarketRules]) -> Decimal:
    """The coarsest quantity step; every other step must divide it."""
    step = max(r.quantity_step for r in rules)
    for r in rules:
        if step % r.quantity_step != 0:
            raise ValueError(f"quantity steps {r.quantity_step} and {step} are not compatible")
    return step


def position_quantity(position_usdc: Decimal, price: Decimal, step: Decimal) -> Decimal:
    """Asset quantity of a position at ``price``, rounded down to ``step``."""
    units = (position_usdc / price / step).to_integral_value(rounding=ROUND_DOWN)
    return (units * step).quantize(step)  # written with the step's decimals: 0.100, not 0.1


def evaluate(
    execution: ExecutionSection, fees: FeeSchedule, snapshots: Sequence[AccountSnapshot]
) -> tuple[Decimal, list[Finding]]:
    """Return the position quantity and the findings, worst first."""
    asset, symbol = execution.asset, execution.symbol
    findings: list[Finding] = []
    half = execution.allocation_usdc / 2
    for snap in snapshots:
        name = snap.exchange.value
        configured = fees.taker_fee(name, symbol)
        if snap.fee.taker != configured:
            findings.append(
                Finding(
                    Level.ERROR,
                    f"{name}: account taker fee {_bps(snap.fee.taker)} differs from "
                    f"fees.yaml {_bps(configured)}",
                )
            )
        if not snap.rules.market_orders:
            findings.append(Finding(Level.ERROR, f"{name}: market orders not accepted now"))
        holdings = (
            (REFERENCE_CURRENCY, snap.free(REFERENCE_CURRENCY), "buying"),
            (asset, snap.free(asset) * snap.mid, "selling"),
        )
        for currency, value, side in holdings:
            if value < execution.position_usdc:
                findings.append(
                    Finding(
                        Level.ERROR,
                        f"{name}: {currency} free worth {value:.2f} USDC, below one position "
                        f"({execution.position_usdc} USDC): {side} {asset} there is blocked",
                    )
                )
            elif value < half:
                findings.append(
                    Finding(
                        Level.WARNING,
                        f"{name}: {currency} free worth {value:.2f} USDC, below half of the "
                        f"allocation ({half} USDC)",
                    )
                )
        for currency in (REFERENCE_CURRENCY, asset):
            if snap.locked(currency) > 0:
                findings.append(
                    Finding(Level.WARNING, f"{name}: {snap.locked(currency)} {currency} locked")
                )
    price = sum((s.mid for s in snapshots), _ZERO) / len(snapshots)
    step = common_quantity_step([s.rules for s in snapshots])
    quantity = position_quantity(execution.position_usdc, price, step)
    for snap in snapshots:
        rules = snap.rules
        if not rules.accepts_quantity(quantity):
            relation = ">" if rules.min_quantity_exclusive else ">="
            findings.append(
                Finding(
                    Level.ERROR,
                    f"{snap.exchange.value}: position quantity {quantity} {asset} not "
                    f"{relation} the minimum {rules.min_quantity}",
                )
            )
        if rules.min_notional is not None and quantity * snap.mid < rules.min_notional:
            findings.append(
                Finding(
                    Level.ERROR,
                    f"{snap.exchange.value}: position below the minimum of "
                    f"{rules.min_notional} USDC",
                )
            )
    order = {Level.ERROR: 0, Level.WARNING: 1, Level.OK: 2}
    findings.sort(key=lambda f: order[f.level])
    return quantity, findings


def render(
    execution: ExecutionSection,
    fees: FeeSchedule,
    snapshots: Sequence[AccountSnapshot],
    quantity: Decimal,
    findings: Sequence[Finding],
) -> str:
    asset, symbol = execution.asset, execution.symbol
    lines = [f"Account check: {symbol}, {' and '.join(s.exchange.value for s in snapshots)}"]
    for snap in snapshots:
        name = snap.exchange.value
        usdc_free, asset_free = snap.free(REFERENCE_CURRENCY), snap.free(asset)
        total = usdc_free + asset_free * snap.mid
        rules = snap.rules
        lines += [
            "",
            f"{name}",
            f"  {REFERENCE_CURRENCY:<5} free {usdc_free:f}, locked"
            f" {snap.locked(REFERENCE_CURRENCY):f}",
            f"  {asset:<5} free {asset_free:f}, locked {snap.locked(asset):f}"
            f" (about {asset_free * snap.mid:.2f} USDC at mid {snap.mid})",
            f"  total free about {total:.2f} USDC (allocation {execution.allocation_usdc})",
            f"  taker fee {_bps(snap.fee.taker)} (fees.yaml {_bps(fees.taker_fee(name, symbol))}),"
            f" maker {_bps(snap.fee.maker)}",
            f"  rules: min {rules.min_quantity:f} {asset}"
            f"{' (exclusive)' if rules.min_quantity_exclusive else ''}, step"
            f" {rules.quantity_step:f}, price step {rules.price_step:f}, min notional"
            f" {rules.min_notional if rules.min_notional is not None else 'none'}, market"
            f" orders {'yes' if rules.market_orders else 'NO'}",
        ]
    lines += [
        "",
        f"Position: {execution.position_usdc} USDC = {quantity} {asset} on both legs;"
        f" threshold {execution.min_net_profit_bps} bps net",
        "",
    ]
    if findings:
        lines += [f"{f.level.value.upper()}: {f.message}" for f in findings]
    else:
        lines.append("OK: no problem found")
    return "\n".join(lines)


def _bps(rate: Decimal) -> str:
    return f"{(rate * _BPS).normalize():f} bps"
