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
    assert fees.missing(ExchangeId) == []
    for exchange in ExchangeId:
        rates = fees.rates(exchange.value, "BTC/USDT")
        assert rates.source.startswith("https://")
        expected = "2026-11-23" if exchange is ExchangeId.BITFINEX else "2026-11-26"
        assert rates.verified.isoformat() == expected
    # Lowest tiers of the official schedules (see config/fees.yaml).
    assert {e.value: fees.taker_fee(e.value, "BTC/USDT") for e in ExchangeId} == {
        "binance": Decimal("0.001"),
        "okx": Decimal("0.001"),
        "bybit": Decimal("0.001"),
        "phemex": Decimal("0.001"),
        "mexc": Decimal("0.0005"),
        "bitfinex": Decimal(0),
        "kucoin": Decimal("0.001"),
    }
    assert fees.to_verify() == ["phemex", "mexc", "mexc XRP/USDT"]
    # MEXC charges no fee on XRP/USDT (exchangeInfo, 2026-11-26).
    assert fees.taker_fee("mexc", "XRP/USDT") == Decimal(0)
    assert fees.taker_fee("mexc", "TAO/USDT") == Decimal("0.0005")


def test_shipped_config_and_fees_load_together() -> None:
    config = load_config(SHIPPED_CONFIG)
    fees = load_fees(config, SHIPPED_CONFIG)
    assert fees.taker_fee("okx", "SOL/USDT") == Decimal("0.001")


def test_market_override_wins(tmp_path: Path) -> None:
    fees = _schedule(
        tmp_path,
        {"mexc": _entry(markets={"BTC/USDT": _entry(taker="0", maker="0", to_verify=True)})},
    )
    assert fees.taker_fee("mexc", "BTC/USDT") == Decimal(0)
    assert fees.taker_fee("mexc", "ETH/USDT") == Decimal("0.001")
    assert fees.to_verify() == ["mexc BTC/USDT"]
    with pytest.raises(KeyError):
        fees.taker_fee("okx", "BTC/USDT")


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (_entry(taker="0.1"), "less than 0.01"),  # 10 %: a typo for 0.1 %
        (_entry(taker="-0.001"), "greater than or equal to 0"),
        (_entry(source="http://example.invalid"), "must be an https:// URL"),
        (_entry(verified="yesterday"), "verified"),
        (_entry(markets={"BTC/USD": _entry()}), "not an <ASSET>/USDT symbol"),
        (_entry(unknown=1), "Extra inputs are not permitted"),
    ],
)
def test_invalid_entries_are_rejected(tmp_path: Path, entry: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        _schedule(tmp_path, {"binance": entry})


def test_unknown_exchange_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"exchanges\.bitstamp"):
        _schedule(tmp_path, {"bitstamp": _entry()})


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
