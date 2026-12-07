"""Account check of the execution link (milestone 2.2) and the keys it reads."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from arbitrage.config import ExchangeId, ExecutionSection, PriceCoherenceSection
from arbitrage.execution import credentials as credentials_module
from arbitrage.execution.accounts import Balance, MarketRules, TradingFee
from arbitrage.execution.check import (
    AccountSnapshot,
    Level,
    common_quantity_step,
    evaluate,
    position_quantity,
    render,
)
from arbitrage.execution.credentials import CredentialsError, load_credentials
from arbitrage.logs import redact
from tests.helpers import make_fees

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
FEES = make_fees(bullish="0.00005", gateeu="0.001")
BULLISH_RULES = MarketRules(
    "SOL/USDC", Decimal("0.1"), True, Decimal("0.0000001"), Decimal("0.001"), None, True
)
GATE_RULES = MarketRules(
    "SOL/USDC", Decimal("0.001"), False, Decimal("0.001"), Decimal("0.01"), Decimal(1), True
)


def _snapshot(
    exchange: ExchangeId,
    *,
    usdc: str = "106",
    sol: str = "1.7652",
    taker: str | None = None,
    rules: MarketRules | None = None,
    mid: str = "61",
    locked_usdc: str = "0",
) -> AccountSnapshot:
    default_taker = "0.00005" if exchange is ExchangeId.BULLISH else "0.001"
    return AccountSnapshot(
        exchange=exchange,
        balances={
            "USDC": Balance("USDC", Decimal(usdc), Decimal(locked_usdc)),
            "SOL": Balance("SOL", Decimal(sol), Decimal(0)),
        },
        fee=TradingFee(Decimal(taker or default_taker), Decimal(0)),
        rules=rules or (BULLISH_RULES if exchange is ExchangeId.BULLISH else GATE_RULES),
        mid=Decimal(mid),
    )


def _messages(findings: Any, level: Level) -> list[str]:
    return [f.message for f in findings if f.level is level]


def test_position_quantity_and_common_step() -> None:
    assert common_quantity_step([BULLISH_RULES, GATE_RULES]) == Decimal("0.001")
    assert position_quantity(Decimal(50), Decimal(61), Decimal("0.001")) == Decimal("0.819")
    step_2 = MarketRules("X", Decimal(0), False, Decimal("0.002"), Decimal(1), None, True)
    step_3 = MarketRules("X", Decimal(0), False, Decimal("0.003"), Decimal(1), None, True)
    with pytest.raises(ValueError, match="not compatible"):
        common_quantity_step([step_2, step_3])


def test_funded_accounts_pass() -> None:
    snapshots = [_snapshot(ExchangeId.BULLISH), _snapshot(ExchangeId.GATEEU, usdc="108.46")]
    quantity, findings = evaluate(EXECUTION, FEES, snapshots)
    assert quantity == Decimal("0.819")
    assert findings == []
    text = render(EXECUTION, FEES, snapshots, quantity, findings)
    assert "Position: 50 USDC = 0.819 SOL on both legs; threshold 15 bps net" in text
    assert "taker fee 0.5 bps (fees.yaml 0.5 bps)" in text
    assert "OK: no problem found" in text
    assert "step 0.0000001, price step 0.001" in text  # plain notation, never 1E-7


def test_fee_differing_from_fees_yaml_is_an_error() -> None:
    snapshots = [_snapshot(ExchangeId.BULLISH), _snapshot(ExchangeId.GATEEU, taker="0.002")]
    _, findings = evaluate(EXECUTION, FEES, snapshots)
    assert _messages(findings, Level.ERROR) == [
        "gateeu: account taker fee 20 bps differs from fees.yaml 10 bps"
    ]


def test_holdings_below_half_and_below_one_position() -> None:
    snapshots = [
        _snapshot(ExchangeId.BULLISH, usdc="80"),  # below half of 200: warning
        _snapshot(ExchangeId.GATEEU, sol="0.5"),  # 30.5 USDC of SOL: below one position
    ]
    _, findings = evaluate(EXECUTION, FEES, snapshots)
    assert findings[0].level is Level.ERROR  # worst first
    assert _messages(findings, Level.ERROR) == [
        "gateeu: SOL free worth 30.50 USDC, below one position (50 USDC): selling SOL "
        "there is blocked"
    ]
    assert _messages(findings, Level.WARNING) == [
        "bullish: USDC free worth 80.00 USDC, below half of the allocation (100 USDC)"
    ]


def test_locked_funds_and_closed_market_orders() -> None:
    closed = MarketRules(
        "SOL/USDC", Decimal("0.1"), True, Decimal("0.0000001"), Decimal("0.001"), None, False
    )
    snapshots = [
        _snapshot(ExchangeId.BULLISH, rules=closed),
        _snapshot(ExchangeId.GATEEU, locked_usdc="3"),
    ]
    _, findings = evaluate(EXECUTION, FEES, snapshots)
    assert "bullish: market orders not accepted now" in _messages(findings, Level.ERROR)
    assert "gateeu: 3 USDC locked" in _messages(findings, Level.WARNING)


def test_position_below_an_exclusive_minimum() -> None:
    # 50 USDC at 500 USDC per SOL = 0.1 SOL: not > Bullish's minimum of 0.1.
    snapshots = [
        _snapshot(ExchangeId.BULLISH, mid="500", sol="1"),
        _snapshot(ExchangeId.GATEEU, mid="500", sol="1"),
    ]
    quantity, findings = evaluate(EXECUTION, FEES, snapshots)
    assert quantity == Decimal("0.100")
    assert _messages(findings, Level.ERROR) == [
        "bullish: position quantity 0.100 SOL not > the minimum 0.1"
    ]


def test_credentials_come_from_the_environment_only() -> None:
    env = {"GATEEU_API_KEY": "gate-key-0123456789", "GATEEU_API_SECRET": "gate-secret-0123456789"}
    credentials = load_credentials(ExchangeId.GATEEU, env)
    assert credentials.key.get_secret_value() == "gate-key-0123456789"
    assert "gate-secret" not in repr(credentials)
    # Registered with the log redaction.
    assert "gate-secret-0123456789" not in redact("error with gate-secret-0123456789")


def test_missing_credentials_name_the_variables_only() -> None:
    with pytest.raises(CredentialsError, match="BULLISH_HMAC_SECRET") as error:
        load_credentials(ExchangeId.BULLISH, {"BULLISH_HMAC_PUBLIC_KEY": "public-key-123456"})
    assert "public-key-123456" not in str(error.value)
    with pytest.raises(CredentialsError, match="no private API support for okx"):
        load_credentials(ExchangeId.OKX, {})


def test_private_exchange_holds_the_key() -> None:
    env = {"GATEEU_API_KEY": "k" * 32, "GATEEU_API_SECRET": "s" * 64}
    exchange = credentials_module.private_exchange(
        load_credentials(ExchangeId.GATEEU, env), timeout_s=10
    )
    assert exchange.id == "gateeu"
    assert exchange.apiKey == "k" * 32
    assert exchange.timeout == 10_000
