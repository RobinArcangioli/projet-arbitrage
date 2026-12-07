from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbitrage.config import (
    CONFIG_PATH_ENV,
    EXCLUDED_EXCHANGES,
    ConfigError,
    ExchangeId,
    RunMode,
    load_config,
    load_secrets,
    load_settings,
)
from tests.helpers import SHIPPED_CONFIG, SHIPPED_FEES, config_dict, write_yaml


@pytest.fixture
def secrets_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-db-password")


def _load(tmp_path: Path, data: Any) -> Any:
    return load_config(write_yaml(tmp_path / "config.yaml", data))


def test_shipped_config_is_valid() -> None:
    config = load_config(SHIPPED_CONFIG)
    assert config.app.mode is RunMode.ALERT_ONLY
    assert config.reference_currency == "USDC"
    assert config.server is None  # no ARB_SERVER: every enabled exchange
    assert set(config.enabled_exchanges) == set(config.all_enabled_exchanges)
    # Every exchange but the excluded ones (docs/EXCLUDED_EXCHANGES.md) and the two
    # suspended ones (docs/DECISIONS.md D29).
    suspended = {ExchangeId.PHEMEX, ExchangeId.KUCOIN}
    assert set(config.all_enabled_exchanges) == set(ExchangeId) - suspended - set(
        EXCLUDED_EXCHANGES
    )
    assert set(EXCLUDED_EXCHANGES) == {
        ExchangeId.BITFINEX,
        ExchangeId.BITSTAMP,
        ExchangeId.KRAKEN,
        ExchangeId.COINBASE,
        ExchangeId.WHITEBIT,
    }
    assert config.detection.max_exchange_lag_ms == 1000
    assert config.assets == [
        *("BTC", "ETH", "SOL", "XRP", "BNB", "LINK"),
        *("TAO", "SUI", "NEAR", "ADA", "AVAX", "ARB"),
    ]
    # TRX is monitored nowhere (docs/DECISIONS.md D34).
    assert "TRX" not in config.assets
    assert config.symbols == [f"{asset}/USDC" for asset in config.assets]
    # 0.5 USDC on 500 USDC: the same 10 bps as min_net_profit_bps (docs/DECISIONS.md D33).
    assert config.detection.reference_trade_size_usdc == Decimal(500)
    assert config.detection.min_net_profit_usdc == Decimal("0.5")
    assert config.detection.min_net_profit_bps == Decimal(10)


def test_shipped_config_splits_exchanges_between_servers() -> None:
    strasbourg = load_config(SHIPPED_CONFIG, server="ovh")
    assert strasbourg.server_label == "Strasbourg"
    # Authorised under MiCA (docs/DECISIONS.md D30, D31, D32).
    assert strasbourg.enabled_exchanges == [
        ExchangeId.OKX,
        ExchangeId.BULLISH,
        ExchangeId.GATEEU,
        ExchangeId.BYBITEU,
    ]
    # Empty books (LINK, NEAR) and an inactive market (ADA) on Bullish on 2026-12-05 (D31).
    assert strasbourg.skipped_symbols(ExchangeId.BULLISH) == [
        "LINK/USDC",
        "NEAR/USDC",
        "ADA/USDC",
    ]
    assert strasbourg.skipped_symbols(ExchangeId.GATEEU) == []
    assert strasbourg.skipped_symbols(ExchangeId.BYBITEU) == []
    singapore = load_config(SHIPPED_CONFIG, server="sg")
    assert singapore.server_label == "Singapore"
    # Not authorised under MiCA: monitored from Singapore only (docs/DECISIONS.md D30).
    assert singapore.enabled_exchanges == [ExchangeId.BINANCE, ExchangeId.MEXC, ExchangeId.BYBIT]


def test_server_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARB_SERVER", "sg")
    assert load_config(SHIPPED_CONFIG).enabled_exchanges == [
        ExchangeId.BINANCE,
        ExchangeId.MEXC,
        ExchangeId.BYBIT,
    ]


def test_unknown_server_is_rejected() -> None:
    with pytest.raises(ConfigError, match=r"server 'paris' \(ARB_SERVER\) is not in servers"):
        load_config(SHIPPED_CONFIG, server="paris")


def test_exchange_tag_must_name_a_server(tmp_path: Path) -> None:
    data = config_dict(
        servers={"ovh": "Strasbourg"},
        exchanges={"binance": {"enabled": True, "server": "sg"}},
    )
    with pytest.raises(ConfigError, match=r"exchanges\.binance\.server: unknown server 'sg'"):
        _load(tmp_path, data)


def test_enabled_exchange_needs_a_server_when_servers_are_listed(tmp_path: Path) -> None:
    data = config_dict(servers={"ovh": "Strasbourg"})
    with pytest.raises(
        ConfigError, match=r"exchanges\.binance: an enabled exchange needs a server"
    ):
        _load(tmp_path, data)


def test_server_without_any_exchange_is_rejected(tmp_path: Path) -> None:
    data = config_dict(
        servers={"ovh": "Strasbourg", "sg": "Singapore"},
        exchanges={"binance": {"enabled": True, "server": "sg"}},
    )
    path = write_yaml(tmp_path / "config.yaml", data)
    assert load_config(path, server="sg").enabled_exchanges == [ExchangeId.BINANCE]
    with pytest.raises(ConfigError, match="at least one exchange must be enabled"):
        load_config(path, server="ovh")


def test_skipped_assets_must_be_monitored_assets(tmp_path: Path) -> None:
    data = config_dict(exchanges={"binance": {"enabled": True, "skip_assets": ["DOGE"]}})
    with pytest.raises(ConfigError, match=r"exchanges\.binance\.skip_assets: DOGE not in assets"):
        _load(tmp_path, data)
    data["exchanges"]["binance"]["skip_assets"] = ["ETH"]
    assert _load(tmp_path, data).skipped_symbols(ExchangeId.BINANCE) == ["ETH/USDC"]


def test_book_silence_cannot_be_shorter_than_exchange_silence(tmp_path: Path) -> None:
    data = config_dict(connectors={"silence_timeout_s": 30, "book_silence_timeout_s": 10})
    with pytest.raises(ConfigError, match="book_silence_timeout_s must be >= silence_timeout_s"):
        _load(tmp_path, data)


def test_book_age_cannot_exceed_the_quiet_book_limit(tmp_path: Path) -> None:
    data = config_dict(
        connectors={"silence_timeout_s": 1, "book_silence_timeout_s": 1},
        detection={"max_book_age_ms": 1001},
    )
    with pytest.raises(ConfigError, match="max_book_age_ms must not exceed"):
        _load(tmp_path, data)


def test_an_excluded_exchange_cannot_be_enabled(tmp_path: Path) -> None:
    data = config_dict(exchanges={"binance": {"enabled": True}, "bitfinex": {"enabled": True}})
    with pytest.raises(ConfigError, match=r"'bitfinex' cannot be enabled: .* no exchange time"):
        _load(tmp_path, data)
    data["exchanges"]["bitfinex"] = {"enabled": False}
    assert _load(tmp_path, data).enabled_exchanges == [ExchangeId.BINANCE]


@pytest.mark.parametrize("lag", [0, -1, None])
def test_the_exchange_lag_bound_is_required_and_positive(tmp_path: Path, lag: int | None) -> None:
    data = config_dict(detection={"max_exchange_lag_ms": lag})
    if lag is None:
        del data["detection"]["max_exchange_lag_ms"]
    with pytest.raises(ConfigError, match="max_exchange_lag_ms"):
        _load(tmp_path, data)


def test_symbols_are_identical_usdc_pairs(tmp_path: Path) -> None:
    config = _load(tmp_path, config_dict(assets=["BTC", "XRP"]))
    assert config.symbols == ["BTC/USDC", "XRP/USDC"]


def test_yaml_floats_are_parsed_as_exact_decimals(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    text = write_yaml(path, config_dict()).read_text(encoding="utf-8")
    path.write_text(text.replace("rebalancing_cost_bps: 2", "rebalancing_cost_bps: 0.1"))
    config = load_config(path)
    assert config.detection.rebalancing_cost_bps == Decimal("0.1")  # not 0.1000000000000000055


def test_live_mode_needs_the_execution_section(tmp_path: Path) -> None:
    # D39: real orders only on the execution link.
    with pytest.raises(ConfigError, match=r"'live' needs an execution section"):
        _load(tmp_path, config_dict(app={"mode": "live"}))
    config = _load(tmp_path, {**_execution_config(), "app": {"mode": "live"}})
    assert config.app.mode is RunMode.LIVE


def test_there_is_no_paper_mode(tmp_path: Path) -> None:
    # D27: real orders directly, no paper mode.
    with pytest.raises(ConfigError, match=r"app\.mode"):
        _load(tmp_path, config_dict(app={"mode": "paper"}))


EXECUTION = {
    "symbol": "SOL/USDC",
    "exchanges": ["bullish", "gateeu"],
    "allocation_usdc": 200,
    "position_usdc": 50,
    "min_net_profit_bps": 15,
    "daily_loss_limit_usdc": 5,
    "blocked_alert_after_h": 24,
    "price_coherence": {"reference_exchanges": ["okx"]},
}
EXECUTION_EXCHANGES = {
    "binance": {"enabled": True, "server": "sg"},
    "bullish": {"enabled": True, "server": "ovh"},
    "gateeu": {"enabled": True, "server": "ovh"},
    "okx": {"enabled": True, "server": "ovh"},
}


def _execution_config(**execution: Any) -> dict[str, Any]:
    return config_dict(
        servers={"ovh": "Strasbourg", "sg": "Singapore"},
        exchanges=EXECUTION_EXCHANGES,
        execution={**EXECUTION, **execution},
    )


def test_shipped_execution_section() -> None:
    config = load_config(SHIPPED_CONFIG)
    execution = config.execution
    assert execution is not None
    assert execution.symbol == "SOL/USDC"
    assert execution.asset == "SOL"
    assert execution.exchanges == (ExchangeId.BULLISH, ExchangeId.GATEEU)
    assert execution.min_net_profit_bps == Decimal(15)  # D37
    assert execution.allocation_usdc == Decimal(200)
    assert execution.position_usdc == Decimal(50)
    assert config.execution_server == "ovh"  # D36
    # D39: execution guards.
    assert execution.max_lag_ms == Decimal(500)
    assert execution.price_coherence.reference_exchanges == (ExchangeId.OKX, ExchangeId.BYBITEU)
    assert execution.price_coherence.max_deviation_bps == Decimal(100)
    assert execution.leg_alone_kill_switch.pause_min == Decimal(30)
    assert (execution.api_errors_kill_switch.max_errors, execution.daily_report_hour_utc) == (5, 7)
    # The section is valid on every server, though only Strasbourg executes.
    assert load_config(SHIPPED_CONFIG, server="sg").execution_server == "ovh"


def test_execution_section_is_optional(tmp_path: Path) -> None:
    config = _load(tmp_path, config_dict())
    assert config.execution is None
    assert config.execution_server is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"symbol": "SOL/USDT"}, r"execution\.symbol: .*SOL/USDC"),
        ({"symbol": "DOGE/USDC"}, r"DOGE is not in assets"),
        ({"exchanges": ["bullish", "bullish"]}, r"two different exchanges"),
        ({"exchanges": ["bullish", "bybiteu"]}, r"bybiteu is not enabled"),
        ({"exchanges": ["bullish", "binance"]}, r"monitored by the same server"),
        ({"position_usdc": 101}, r"at most half of allocation_usdc"),
        ({"min_net_profit_bps": 5}, r"must be >= detection\.min_net_profit_bps"),
        ({"allocation_usdc": 0}, r"execution\.allocation_usdc"),
        ({"price_coherence": {"reference_exchanges": []}}, r"at least 1 item"),
        ({"price_coherence": {"reference_exchanges": ["gateeu"]}}, r"one of the link's"),
        ({"price_coherence": {"reference_exchanges": ["binance"]}}, r"enabled on the link's"),
        ({"price_coherence": {"reference_exchanges": ["coinbase"]}}, r"price_coherence"),
        ({"daily_report_hour_utc": 24}, r"daily_report_hour_utc"),
        ({"max_lag_ms": 0}, r"max_lag_ms"),
    ],
)
def test_invalid_execution_section(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        _load(tmp_path, _execution_config(**change))


def test_execution_symbol_skipped_on_an_exchange(tmp_path: Path) -> None:
    data = _execution_config()
    data["exchanges"]["bullish"] = {"enabled": True, "server": "ovh", "skip_assets": ["SOL"]}
    with pytest.raises(ConfigError, match=r"SOL/USDC is skipped on bullish"):
        _load(tmp_path, data)


@pytest.mark.parametrize("currency", ["USDT", "USD", "EUR"])
def test_usdc_is_the_only_reference_currency(tmp_path: Path, currency: str) -> None:
    with pytest.raises(ConfigError, match=r"reference_currency: .*USDC is the only"):
        _load(tmp_path, config_dict(reference_currency=currency))


def test_unknown_exchange_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"exchanges\.bitvavo"):
        _load(tmp_path, config_dict(exchanges={"bitvavo": {"enabled": True}}))


def test_unknown_key_is_rejected(tmp_path: Path) -> None:
    data = config_dict()
    data["detection"]["min_net_profit_bsp"] = 10  # typo
    with pytest.raises(ConfigError, match=r"detection\.min_net_profit_bsp: Extra inputs"):
        _load(tmp_path, data)


def test_legacy_quote_settings_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="quote_families"):
        _load(tmp_path, config_dict(quote_families={"USD_LIKE": {"members": ["USDC"]}}))


def test_at_least_one_exchange_must_be_enabled(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="at least one exchange must be enabled"):
        _load(tmp_path, config_dict(exchanges={"binance": {"enabled": False}}))


def test_max_trade_size_must_cover_reference_size(tmp_path: Path) -> None:
    data = config_dict()
    data["detection"]["max_trade_size_usdc"] = 1000
    with pytest.raises(ConfigError, match="max_trade_size_usdc must be >="):
        _load(tmp_path, data)


@pytest.mark.parametrize(
    ("assets", "message"),
    [
        (["btc"], "upper-case"),
        (["BTC", "BTC"], "unique"),
        (["USDC"], "reference currency, not an asset"),
        ([], "at least 1 item"),
    ],
)
def test_assets_are_validated(tmp_path: Path, assets: list[str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        _load(tmp_path, config_dict(assets=assets))


def test_negative_threshold_is_rejected(tmp_path: Path) -> None:
    data = config_dict()
    data["detection"]["min_net_profit_bps"] = -1
    with pytest.raises(ConfigError, match=r"detection\.min_net_profit_bps"):
        _load(tmp_path, data)


def test_backoff_bounds_must_be_consistent(tmp_path: Path) -> None:
    data = config_dict(connectors={"reconnect_initial_delay_s": 10, "reconnect_max_delay_s": 5})
    with pytest.raises(ConfigError, match="reconnect_initial_delay_s must be <="):
        _load(tmp_path, data)


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read configuration file"):
        load_config(tmp_path / "missing.yaml")


def test_invalid_yaml_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("app: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(path)


def test_non_mapping_yaml_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML mapping"):
        load_config(path)


def test_missing_secrets_are_reported_with_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    with pytest.raises(ConfigError) as info:
        load_secrets(env_file=None)
    assert "TELEGRAM_BOT_TOKEN (environment variable)" in str(info.value)
    assert "TELEGRAM_CHAT_ID (environment variable)" in str(info.value)
    assert "POSTGRES_PASSWORD (environment variable)" in str(info.value)


def test_blank_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "  ")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-db-password")
    with pytest.raises(ConfigError, match=r"TELEGRAM_BOT_TOKEN .*must not be empty"):
        load_secrets(env_file=None)


def test_secrets_can_come_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=abc:def\nTELEGRAM_CHAT_ID=-100123\nPOSTGRES_PASSWORD=pw-from-file\n",
        encoding="utf-8",
    )
    secrets = load_secrets(env_file=env_file)
    assert secrets.telegram_chat_id.get_secret_value() == "-100123"
    assert secrets.postgres_password.get_secret_value() == "pw-from-file"


@pytest.mark.usefixtures("secrets_env")
def test_secrets_are_masked_in_repr() -> None:
    secrets = load_secrets(env_file=None)
    assert "test-token" not in repr(secrets)
    assert "test-token" not in str(secrets)
    assert "test-db-password" not in repr(secrets)


@pytest.mark.usefixtures("secrets_env")
def test_load_settings_honours_config_path_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_yaml(tmp_path / "custom.yaml", config_dict(assets=["ETH"]))
    (tmp_path / "fees.yaml").write_text(SHIPPED_FEES.read_text(encoding="utf-8"), "utf-8")
    monkeypatch.setenv(CONFIG_PATH_ENV, str(path))
    settings = load_settings(env_file=None)
    assert settings.config_path == path
    assert settings.config.symbols == ["ETH/USDC"]
    assert settings.fees.taker_fee("binance", "ETH/USDC") == Decimal("0.00095")
