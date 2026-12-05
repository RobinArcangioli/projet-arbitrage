from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from arbitrage.config import ConfigError, ExchangeId, load_config, load_fees
from arbitrage.fees import FeeSchedule
from tests.helpers import SHIPPED_CONFIG, SHIPPED_FEES, config_dict, write_yaml


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "taker": "0.001",
        "maker": "0.0008",
        "source": "https://example.invalid/fees",
        "verified": "2026-11-23",
    }
    entry.update(overrides)
    return entry


def _schedule(tmp_path: Path, exchanges: dict[str, Any]) -> FeeSchedule:
    path = tmp_path / "fees.yaml"
    path.write_text(yaml.safe_dump({"exchanges": exchanges}), encoding="utf-8")
    return FeeSchedule.load(path)


def test_shipped_fees_cover_every_exchange_with_sources() -> None:
    fees = FeeSchedule.load(SHIPPED_FEES)
    config = load_config(SHIPPED_CONFIG)
    assert fees.missing(config.all_enabled_exchanges) == []
    # Suspended exchanges have no USDC rates yet (docs/DECISIONS.md D29).
    assert fees.missing(ExchangeId) == ["phemex", "kucoin"]
    for exchange in config.all_enabled_exchanges:
        rates = fees.rates(exchange.value, "BTC/USDC")
        assert rates.source.startswith("https://")
        expected = {
            ExchangeId.BYBIT: "2026-11-26",
            ExchangeId.BULLISH: "2026-12-05",
            ExchangeId.GATEEU: "2026-12-05",
            ExchangeId.BYBITEU: "2026-12-05",
        }.get(exchange, "2026-12-04")
        assert rates.verified.isoformat() == expected
    # Lowest tiers of the official schedules for the USDC pairs (see config/fees.yaml).
    assert {e.value: fees.taker_fee(e.value, "BTC/USDC") for e in config.all_enabled_exchanges} == {
        "binance": Decimal("0.00095"),
        "okx": Decimal("0.001"),
        "bybit": Decimal("0.001"),
        "mexc": Decimal(0),
        "bullish": Decimal("0.00005"),  # "Standard markets", 0.5 bps
        "gateeu": Decimal("0.001"),
        "bybiteu": Decimal("0.0025"),  # one rate for maker and taker orders
    }
    assert fees.rates("bybiteu", "BTC/USDC").maker == Decimal("0.0025")
    # Bullish "Token markets": 2 bps taker, a maker rebate of 1.5 bps.
    for symbol in ("LINK/USDC", "SUI/USDC", "NEAR/USDC", "AVAX/USDC"):
        assert fees.taker_fee("bullish", symbol) == Decimal("0.0002")
        assert fees.rates("bullish", symbol).maker == Decimal("-0.00015")
    assert fees.taker_fee("bullish", "TRX/USDC") == Decimal("0.00005")
    # Excluded exchanges keep their entry: their rates are the reason of three exclusions
    # (docs/EXCLUDED_EXCHANGES.md).
    assert fees.taker_fee("bitstamp", "BTC/USDC") == Decimal("0.004")
    assert fees.taker_fee("kraken", "BTC/USDC") == Decimal("0.008")
    assert fees.taker_fee("coinbase", "BTC/USDC") == Decimal("0.005")
    assert fees.taker_fee("whitebit", "BTC/USDC") == Decimal("0.001")
    assert fees.to_verify() == ["mexc", "bybit"]


def test_shipped_config_and_fees_load_together() -> None:
    config = load_config(SHIPPED_CONFIG)
    fees = load_fees(config, SHIPPED_CONFIG)
    assert fees.taker_fee("okx", "SOL/USDC") == Decimal("0.001")


def test_market_override_wins(tmp_path: Path) -> None:
    fees = _schedule(
        tmp_path,
        {"mexc": _entry(markets={"BTC/USDC": _entry(taker="0", maker="0", to_verify=True)})},
    )
    assert fees.taker_fee("mexc", "BTC/USDC") == Decimal(0)
    assert fees.taker_fee("mexc", "ETH/USDC") == Decimal("0.001")
    assert fees.to_verify() == ["mexc BTC/USDC"]
    with pytest.raises(KeyError):
        fees.taker_fee("okx", "BTC/USDC")


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (_entry(taker="0.1"), "less than 0.01"),  # 10 %: a typo for 0.1 %
        (_entry(taker="-0.001"), "greater than or equal to 0"),
        (_entry(source="http://example.invalid"), "must be an https:// URL"),
        (_entry(verified="yesterday"), "verified"),
        (_entry(markets={"BTC/USD": _entry()}), "not an <ASSET>/USDC symbol"),
        (_entry(unknown=1), "Extra inputs are not permitted"),
    ],
)
def test_invalid_entries_are_rejected(tmp_path: Path, entry: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        _schedule(tmp_path, {"binance": entry})


def test_unknown_exchange_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"exchanges\.bitvavo"):
        _schedule(tmp_path, {"bitvavo": _entry()})


def test_service_refuses_to_start_without_fees_for_an_enabled_exchange(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "config.yaml", config_dict(exchanges={"okx": {"enabled": True}})
    )
    write_yaml(tmp_path / "fees.yaml", {"exchanges": {"binance": _entry()}})
    config = load_config(config_path)
    with pytest.raises(ConfigError, match=r"no trading fees .* for enabled exchange\(s\): okx"):
        load_fees(config, config_path)


def test_missing_fee_file_is_a_configuration_error(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "config.yaml", config_dict(fees_file="nope.yaml"))
    with pytest.raises(ConfigError, match=r"cannot read configuration file .*nope\.yaml"):
        load_fees(load_config(config_path), config_path)
