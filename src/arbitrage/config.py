"""Configuration loading and validation.

Non-secret settings come from a YAML file (``config/config.yaml`` by default, overridable
with the ``ARB_CONFIG_PATH`` environment variable). Secrets come from the environment only
(optionally a local ``.env`` file) and never from the YAML file.

Everything is validated at startup: any error stops the service with a clear message.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from arbitrage.fees import FeeSchedule

CONFIG_PATH_ENV = "ARB_CONFIG_PATH"
DEFAULT_CONFIG_PATH = Path("config/config.yaml")
DEFAULT_ENV_FILE = Path(".env")

# USDT is the single reference currency of the project (docs/DECISIONS.md, D1):
# only identical <ASSET>/USDT markets are compared and every amount is expressed in USDT.
REFERENCE_CURRENCY = "USDT"


class ConfigError(Exception):
    """The configuration cannot be loaded or is invalid."""


class RunMode(StrEnum):
    ALERT_ONLY = "alert_only"
    PAPER = "paper"  # phase 2, not available yet
    LIVE = "live"  # phase 3, not available yet


class ExchangeId(StrEnum):
    BINANCE = "binance"
    OKX = "okx"
    BYBIT = "bybit"
    PHEMEX = "phemex"
    MEXC = "mexc"
    BITFINEX = "bitfinex"
    KUCOIN = "kucoin"


# Exchanges that cannot be enabled, with the reason (docs/EXCLUDED_EXCHANGES.md, D19).
EXCLUDED_EXCHANGES: Mapping[ExchangeId, str] = MappingProxyType(
    {
        ExchangeId.BITFINEX: (
            "its order book messages carry no exchange timestamp, so the mandatory "
            "stream lag check (detection.max_exchange_lag_ms) cannot be made"
        ),
    }
)


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AppSection(_Section):
    log_level: LogLevel = LogLevel.INFO
    mode: RunMode = RunMode.ALERT_ONLY

    @field_validator("mode")
    @classmethod
    def _phase1_mode_only(cls, value: RunMode) -> RunMode:
        if value is not RunMode.ALERT_ONLY:
            raise ValueError("only 'alert_only' is allowed in phase 1 (no order execution)")
        return value


class HttpSection(_Section):
    """Embedded HTTP server exposing /health and /metrics (port inside the container)."""

    host: str = "0.0.0.0"  # noqa: S104 - bound inside the container; published on 127.0.0.1
    port: int = Field(default=8100, ge=1, le=65535)


class ExchangeSettings(_Section):
    enabled: bool = False


class ConnectorSection(_Section):
    """Market-data connection behaviour shared by all connectors."""

    initial_sync_timeout_s: float = Field(default=30, gt=0)
    # No message at all (data, heartbeat, pong) from an exchange for this long -> reconnect.
    # Must exceed the quietest keep-alive cadence: Bitfinex heartbeats every 15 s, ccxt
    # pings Bybit every 18 s.
    silence_timeout_s: float = Field(default=20, gt=0)
    # No update of one book for this long while the exchange is otherwise alive -> reconnect.
    # OKX confirms an unchanged book with an empty update about every 60 s.
    book_silence_timeout_s: float = Field(default=90, gt=0)
    reconnect_initial_delay_s: float = Field(default=1, gt=0)
    reconnect_max_delay_s: float = Field(default=60, gt=0)
    healthy_session_s: float = Field(default=60, gt=0)
    max_resyncs_per_minute: int = Field(default=5, ge=1)
    rest_timeout_s: float = Field(default=10, gt=0)

    @model_validator(mode="after")
    def _delays_consistent(self) -> Self:
        if self.reconnect_initial_delay_s > self.reconnect_max_delay_s:
            raise ValueError("reconnect_initial_delay_s must be <= reconnect_max_delay_s")
        if self.book_silence_timeout_s < self.silence_timeout_s:
            raise ValueError("book_silence_timeout_s must be >= silence_timeout_s")
        return self


class DetectionSection(_Section):
    """Opportunity detection parameters. All amounts are in USDT."""

    order_book_depth: int = Field(ge=1, le=1000)
    max_book_age_ms: int = Field(gt=0)
    # A book whose last update arrived this long after its exchange timestamp, or whose
    # exchange delivered such a late update within max_book_age_ms, is excluded (D18).
    max_exchange_lag_ms: int = Field(gt=0)
    min_net_profit_bps: Decimal = Field(ge=0)
    min_net_profit_usdt: Decimal = Field(ge=0)
    min_persistence_ms: int = Field(ge=0)
    close_grace_ms: int = Field(ge=0)
    reference_trade_size_usdt: Decimal = Field(gt=0)
    max_trade_size_usdt: Decimal = Field(gt=0)
    rebalancing_cost_bps: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def _sizes_consistent(self) -> Self:
        if self.max_trade_size_usdt < self.reference_trade_size_usdt:
            raise ValueError("max_trade_size_usdt must be >= reference_trade_size_usdt")
        return self


class TelegramSection(_Section):
    """Telegram alerts (specification section 6.5). Token and chat id come from ``.env``."""

    send_on_open: bool = True
    send_on_close: bool = True
    # No new opening alert for the same (asset, buy, sell) during this delay after a close.
    cooldown_s: int = Field(default=60, ge=0)
    # Telegram allows about 20 messages per minute in a group and one per second in a chat
    # (https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this).
    max_messages_per_minute: int = Field(default=20, ge=1, le=60)
    # System alert when an exchange stays disconnected for this long.
    disconnect_alert_after_s: int = Field(default=30, gt=0)
    # System alert when a book of a connected exchange stays unusable for this long.
    book_invalid_alert_after_s: int = Field(default=60, gt=0)
    # System changes found within this window go into one message (a network outage seen by
    # six exchanges a few seconds apart: one message, not six).
    system_alert_group_s: int = Field(default=15, ge=0, le=300)
    # Messages waiting to be sent; beyond this, new messages are dropped (and counted).
    queue_max_size: int = Field(default=500, ge=10)
    # A message that could not be sent within this delay (Telegram unreachable) is dropped.
    max_message_age_s: int = Field(default=600, gt=0)


class AlertsSection(_Section):
    telegram: TelegramSection = TelegramSection()


class PostgresSection(_Section):
    """PostgreSQL connection; the password is the POSTGRES_PASSWORD secret."""

    host: str = "postgres"  # compose service name
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = "arbitrage"
    user: str = "arbitrage"
    connect_timeout_s: float = Field(default=10, gt=0)


class StorageSection(_Section):
    """History in PostgreSQL (specification section 6.6)."""

    postgres: PostgresSection = PostgresSection()
    spread_sample_hz: Decimal = Field(default=Decimal(1), gt=0, le=10)
    spread_samples_retention_days: int = Field(default=30, ge=1)
    # Rows kept in memory while the database is unreachable; older ones are dropped.
    max_buffered_spread_samples: int = Field(default=100_000, ge=1000)
    max_buffered_records: int = Field(default=10_000, ge=100)


class AppConfig(_Section):
    """Validated content of ``config.yaml``."""

    app: AppSection = AppSection()
    http: HttpSection = HttpSection()
    exchanges: dict[ExchangeId, ExchangeSettings]
    assets: list[str] = Field(min_length=1)
    reference_currency: str = REFERENCE_CURRENCY
    # Trading fees (specification section 6.3), relative to this configuration file.
    fees_file: str = "fees.yaml"
    connectors: ConnectorSection = ConnectorSection()
    detection: DetectionSection
    alerts: AlertsSection = AlertsSection()
    storage: StorageSection = StorageSection()

    @field_validator("assets")
    @classmethod
    def _assets_valid(cls, value: list[str]) -> list[str]:
        for asset in value:
            if not asset.isalnum() or asset != asset.upper():
                raise ValueError(f"asset {asset!r} must be an upper-case alphanumeric code")
            if asset == REFERENCE_CURRENCY:
                raise ValueError(f"{REFERENCE_CURRENCY} is the reference currency, not an asset")
        if len(set(value)) != len(value):
            raise ValueError("assets must be unique")
        return value

    @field_validator("reference_currency")
    @classmethod
    def _usdt_only(cls, value: str) -> str:
        if value != REFERENCE_CURRENCY:
            raise ValueError(
                f"{REFERENCE_CURRENCY} is the only supported reference currency "
                "(see docs/DECISIONS.md)"
            )
        return value

    @model_validator(mode="after")
    def _at_least_one_exchange(self) -> Self:
        if not self.enabled_exchanges:
            raise ValueError("at least one exchange must be enabled")
        return self

    @model_validator(mode="after")
    def _no_excluded_exchange(self) -> Self:
        for exchange in self.enabled_exchanges:
            reason = EXCLUDED_EXCHANGES.get(exchange)
            if reason is not None:
                raise ValueError(
                    f"exchange '{exchange.value}' cannot be enabled: {reason} "
                    "(docs/EXCLUDED_EXCHANGES.md)"
                )
        return self

    @model_validator(mode="after")
    def _freshness_consistent(self) -> Self:
        # A quiet book stays usable up to book_silence_timeout_s (docs/DECISIONS.md D11).
        if self.detection.max_book_age_ms > self.connectors.book_silence_timeout_s * 1000:
            raise ValueError(
                "detection.max_book_age_ms must not exceed connectors.book_silence_timeout_s"
            )
        return self

    @property
    def enabled_exchanges(self) -> list[ExchangeId]:
        return [ex for ex, settings in self.exchanges.items() if settings.enabled]

    @property
    def symbols(self) -> list[str]:
        """Unified symbols monitored on every exchange, e.g. ``["BTC/USDT", ...]``."""
        return [f"{asset}/{self.reference_currency}" for asset in self.assets]


class Secrets(BaseSettings):
    """Secrets read from the environment (or a local ``.env`` file), never from YAML."""

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    telegram_bot_token: SecretStr  # TELEGRAM_BOT_TOKEN
    telegram_chat_id: SecretStr  # TELEGRAM_CHAT_ID
    postgres_password: SecretStr  # POSTGRES_PASSWORD

    @field_validator("telegram_bot_token", "telegram_chat_id", "postgres_password")
    @classmethod
    def _not_blank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be empty")
        return value


@dataclass(frozen=True)
class Settings:
    config: AppConfig
    secrets: Secrets
    config_path: Path
    fees: FeeSchedule


class _DecimalSafeLoader(yaml.SafeLoader):
    """YAML loader that parses floating-point scalars as exact ``Decimal`` values."""


def _construct_decimal(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> Decimal | float:
    text = str(loader.construct_scalar(node))
    try:
        return Decimal(text.replace("_", ""))
    except InvalidOperation:
        # Special YAML floats such as .inf / .nan: let validation reject them.
        return float(loader.construct_yaml_float(node))


_DecimalSafeLoader.add_constructor("tag:yaml.org,2002:float", _construct_decimal)


def format_errors(title: str, exc: ValidationError, *, env_names: bool = False) -> str:
    lines = [title]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        if env_names:
            loc = f"{loc.upper()} (environment variable)"
        lines.append(f"  - {loc}: {err['msg']}")
    return "\n".join(lines)


def read_yaml(path: Path) -> dict[str, Any]:
    """Read a YAML mapping, with floating-point scalars parsed as exact ``Decimal``."""
    try:
        raw: Any = yaml.load(path.read_text(encoding="utf-8"), Loader=_DecimalSafeLoader)  # noqa: S506 - SafeLoader subclass
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level")
    return raw


def load_config(path: Path) -> AppConfig:
    raw = read_yaml(path)
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(format_errors(f"invalid configuration in {path}:", exc)) from exc


def load_secrets(env_file: Path | None = DEFAULT_ENV_FILE) -> Secrets:
    try:
        return Secrets(_env_file=env_file)
    except ValidationError as exc:
        raise ConfigError(
            format_errors("invalid or missing secrets:", exc, env_names=True)
        ) from exc


def load_settings(
    config_path: Path | None = None, *, env_file: Path | None = DEFAULT_ENV_FILE
) -> Settings:
    path = config_path or Path(os.environ.get(CONFIG_PATH_ENV, str(DEFAULT_CONFIG_PATH)))
    config = load_config(path)
    fees = load_fees(config, path)
    secrets = load_secrets(env_file)
    return Settings(config=config, secrets=secrets, config_path=path, fees=fees)


def load_fees(config: AppConfig, config_path: Path) -> FeeSchedule:
    """Load the fee schedule; every enabled exchange must have fees (section 6.3)."""
    from arbitrage.fees import FeeSchedule

    path = config_path.parent / config.fees_file
    fees = FeeSchedule.load(path)
    missing = fees.missing(exchange.value for exchange in config.enabled_exchanges)
    if missing:
        names = ", ".join(missing)
        raise ConfigError(f"no trading fees in {path} for enabled exchange(s): {names}")
    return fees
