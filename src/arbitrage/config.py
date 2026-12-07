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
# Name of the server this process runs on (servers/<name>.env, passed by scripts/remote.sh).
# It selects the exchanges tagged with that server (docs/DECISIONS.md D29).
SERVER_ENV = "ARB_SERVER"
DEFAULT_CONFIG_PATH = Path("config/config.yaml")
DEFAULT_ENV_FILE = Path(".env")

# USDC is the single reference currency of the project (docs/DECISIONS.md, D1 and D28):
# only identical <ASSET>/USDC markets are compared and every amount is expressed in USDC.
REFERENCE_CURRENCY = "USDC"


class ConfigError(Exception):
    """The configuration cannot be loaded or is invalid."""


class RunMode(StrEnum):
    ALERT_ONLY = "alert_only"
    # Real orders on the link of the ``execution`` section (phase 2; no paper mode, D27).
    # Switched on by the project owner only (docs/PHASE2_ROADMAP.md, D39).
    LIVE = "live"


class ExchangeId(StrEnum):
    BINANCE = "binance"
    OKX = "okx"
    BYBIT = "bybit"
    PHEMEX = "phemex"
    MEXC = "mexc"
    BITFINEX = "bitfinex"
    KUCOIN = "kucoin"
    BITSTAMP = "bitstamp"
    KRAKEN = "kraken"
    COINBASE = "coinbase"
    WHITEBIT = "whitebit"
    BULLISH = "bullish"
    GATEEU = "gateeu"
    BYBITEU = "bybiteu"


# Exchanges that cannot be enabled, with the reason (docs/EXCLUDED_EXCHANGES.md, D19, D30,
# D32).
EXCLUDED_EXCHANGES: Mapping[ExchangeId, str] = MappingProxyType(
    {
        ExchangeId.BITFINEX: (
            "its order book messages carry no exchange timestamp, so the mandatory "
            "stream lag check (detection.max_exchange_lag_ms) cannot be made"
        ),
        ExchangeId.BITSTAMP: "its trading fees are too high (0.40 % taker)",
        ExchangeId.KRAKEN: "its trading fees are far too high (0.80 % taker)",
        ExchangeId.COINBASE: "its trading fees are far too high (0.50 % taker)",
        ExchangeId.WHITEBIT: (
            "its stream is unstable (105 update_id gaps, 15 silences and 7 HTTP 502 "
            "in the 15-hour run of 2026-12-04)"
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


class HttpSection(_Section):
    """Embedded HTTP server exposing /health and /metrics (port inside the container)."""

    host: str = "0.0.0.0"  # noqa: S104 - bound inside the container; published on 127.0.0.1
    port: int = Field(default=8100, ge=1, le=65535)


class ExchangeSettings(_Section):
    enabled: bool = False
    # Server that monitors the exchange: a name of the ``servers`` section (D29).
    server: str | None = None
    # Assets whose <asset>/USDC market the exchange lists but that are not monitored there
    # (an empty order book or an inactive market, docs/DECISIONS.md D31): handled like a
    # market the exchange does not list (D21), so no arbitrage of these assets involves the
    # exchange.
    skip_assets: tuple[str, ...] = ()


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
    """Opportunity detection parameters. All amounts are in USDC."""

    order_book_depth: int = Field(ge=1, le=1000)
    max_book_age_ms: int = Field(gt=0)
    # A book whose last update arrived this long after its exchange timestamp, or whose
    # exchange delivered such a late update within max_book_age_ms, is excluded (D18).
    max_exchange_lag_ms: int = Field(gt=0)
    min_net_profit_bps: Decimal = Field(ge=0)
    min_net_profit_usdc: Decimal = Field(ge=0)
    min_persistence_ms: int = Field(ge=0)
    close_grace_ms: int = Field(ge=0)
    reference_trade_size_usdc: Decimal = Field(gt=0)
    max_trade_size_usdc: Decimal = Field(gt=0)
    rebalancing_cost_bps: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def _sizes_consistent(self) -> Self:
        if self.max_trade_size_usdc < self.reference_trade_size_usdc:
            raise ValueError("max_trade_size_usdc must be >= reference_trade_size_usdc")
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


class LegAloneSection(_Section):
    """Legs left alone (one leg filled, the other not; D27, D37): each one pauses the link
    for ``pause_min``; ``max_events`` within ``window_h`` trigger the kill switch."""

    max_events: int = Field(default=2, ge=1)
    window_h: Decimal = Field(default=Decimal(24), gt=0)
    pause_min: Decimal = Field(default=Decimal(30), ge=0)


class ApiErrorsSection(_Section):
    """A burst of API errors (orders rejected or unanswered) triggers the kill switch."""

    max_errors: int = Field(default=5, ge=1)
    window_min: Decimal = Field(default=Decimal(10), gt=0)


class PriceCoherenceSection(_Section):
    """Both legs' prices stay within ``max_deviation_bps`` of the median mid price of the
    reference exchanges (monitored on the same server, not part of the link)."""

    reference_exchanges: tuple[ExchangeId, ...] = Field(default=(), min_length=1)
    max_deviation_bps: Decimal = Field(default=Decimal(100), gt=0)


class ExecutionSection(_Section):
    """Phase 2: real execution on one link (docs/PHASE2_ROADMAP.md, D37). Amounts in USDC.

    Read by the account check from milestone 2.2; orders are sent only in ``app.mode``
    ``live`` (milestone 2.3).
    """

    symbol: str  # <asset>/USDC, monitored on both exchanges
    exchanges: tuple[ExchangeId, ExchangeId]
    # At most this much per exchange, USDC and asset value together, whatever the balance.
    allocation_usdc: Decimal = Field(gt=0)
    position_usdc: Decimal = Field(gt=0)
    # Net spread at the position size, trading fees included.
    min_net_profit_bps: Decimal = Field(ge=0)
    # Realised loss per UTC day (revaluation of the asset excluded) that stops trading.
    daily_loss_limit_usdc: Decimal = Field(gt=0)
    # A direction blocked by the inventory this long raises a Telegram alert.
    blocked_alert_after_h: Decimal = Field(gt=0)
    leg_alone_kill_switch: LegAloneSection = LegAloneSection()
    api_errors_kill_switch: ApiErrorsSection = ApiErrorsSection()
    # Freshness for execution (stricter than detection's max_exchange_lag_ms): the last
    # update of both books arrived at most this long after its exchange timestamp.
    max_lag_ms: Decimal = Field(default=Decimal(500), gt=0)
    price_coherence: PriceCoherenceSection
    # Expected and read balances may differ by this much (USDC, asset valued at mid) before
    # the kill switch is triggered.
    balance_tolerance_usdc: Decimal = Field(default=Decimal("0.5"), gt=0)
    # Balances are read after each position and at this interval.
    reconcile_interval_s: Decimal = Field(default=Decimal(60), gt=0)
    # An order whose final state is not known within this is "unknown" (kill switch).
    order_timeout_s: Decimal = Field(default=Decimal(10), gt=0)
    # Daily Telegram report on the previous UTC day, at this UTC hour.
    daily_report_hour_utc: int = Field(default=7, ge=0, le=23)

    @field_validator("symbol")
    @classmethod
    def _usdc_symbol(cls, value: str) -> str:
        asset, _, quote = value.partition("/")
        if quote != REFERENCE_CURRENCY or not asset.isalnum() or asset != asset.upper():
            raise ValueError(f"must be <ASSET>/{REFERENCE_CURRENCY}, e.g. SOL/USDC")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.exchanges[0] == self.exchanges[1]:
            raise ValueError("exchanges must be two different exchanges")
        # Half of the allocation is held in USDC and half in the asset (D37).
        if self.position_usdc * 2 > self.allocation_usdc:
            raise ValueError("position_usdc must be at most half of allocation_usdc")
        return self

    @property
    def asset(self) -> str:
        return self.symbol.partition("/")[0]


class AppConfig(_Section):
    """Validated content of ``config.yaml``."""

    app: AppSection = AppSection()
    http: HttpSection = HttpSection()
    # Servers that monitor exchanges: name (servers/<name>.env) -> label shown at the head of
    # every Telegram message sent from that server (docs/DECISIONS.md D29).
    servers: dict[str, str] = {}
    # The server this process runs on (environment variable ARB_SERVER, set by load_config).
    # None: every enabled exchange, whatever its server (tests, replays).
    server: str | None = None
    exchanges: dict[ExchangeId, ExchangeSettings]
    assets: list[str] = Field(min_length=1)
    reference_currency: str = REFERENCE_CURRENCY
    # Trading fees (specification section 6.3), relative to this configuration file.
    fees_file: str = "fees.yaml"
    connectors: ConnectorSection = ConnectorSection()
    detection: DetectionSection
    alerts: AlertsSection = AlertsSection()
    storage: StorageSection = StorageSection()
    # Phase 2 execution (None: monitoring only).
    execution: ExecutionSection | None = None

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
    def _usdc_only(cls, value: str) -> str:
        if value != REFERENCE_CURRENCY:
            raise ValueError(
                f"{REFERENCE_CURRENCY} is the only supported reference currency "
                "(see docs/DECISIONS.md)"
            )
        return value

    @model_validator(mode="after")
    def _servers_known(self) -> Self:
        names = set(self.servers)
        for name, label in self.servers.items():
            if not name or not name.replace("-", "").isalnum() or not label.strip():
                raise ValueError(f"servers: invalid entry {name!r}: {label!r}")
        if self.server is not None and self.server not in names:
            raise ValueError(
                f"server {self.server!r} ({SERVER_ENV}) is not in servers: "
                f"{', '.join(sorted(names)) or 'none'}"
            )
        for exchange, settings in self.exchanges.items():
            if settings.server is not None and settings.server not in names:
                raise ValueError(
                    f"exchanges.{exchange.value}.server: unknown server {settings.server!r}"
                )
            if names and settings.enabled and settings.server is None:
                raise ValueError(
                    f"exchanges.{exchange.value}: an enabled exchange needs a server "
                    f"({', '.join(sorted(names))})"
                )
        return self

    @model_validator(mode="after")
    def _skipped_assets_known(self) -> Self:
        for exchange, settings in self.exchanges.items():
            unknown = [asset for asset in settings.skip_assets if asset not in self.assets]
            if unknown:
                raise ValueError(
                    f"exchanges.{exchange.value}.skip_assets: {', '.join(unknown)} not in assets"
                )
        return self

    @model_validator(mode="after")
    def _at_least_one_exchange(self) -> Self:
        if not self.enabled_exchanges:
            raise ValueError("at least one exchange must be enabled")
        return self

    @model_validator(mode="after")
    def _no_excluded_exchange(self) -> Self:
        for exchange, settings in self.exchanges.items():
            if not settings.enabled:
                continue
            reason = EXCLUDED_EXCHANGES.get(exchange)
            if reason is not None:
                raise ValueError(
                    f"exchange '{exchange.value}' cannot be enabled: {reason} "
                    "(docs/EXCLUDED_EXCHANGES.md)"
                )
        return self

    @model_validator(mode="after")
    def _execution_link_monitored(self) -> Self:
        execution = self.execution
        if execution is None:
            return self
        if execution.asset not in self.assets:
            raise ValueError(f"execution.symbol: {execution.asset} is not in assets")
        servers = set()
        for exchange in execution.exchanges:
            settings = self.exchanges.get(exchange)
            if settings is None or not settings.enabled:
                raise ValueError(f"execution.exchanges: {exchange.value} is not enabled")
            if execution.asset in settings.skip_assets:
                raise ValueError(
                    f"execution.symbol: {execution.symbol} is skipped on {exchange.value}"
                )
            servers.add(settings.server)
        # Both legs are sent by the server that monitors both exchanges (D36).
        if len(servers) != 1:
            raise ValueError("execution.exchanges must be monitored by the same server")
        # Only detected opportunities are candidates for execution.
        if execution.min_net_profit_bps < self.detection.min_net_profit_bps:
            raise ValueError("execution.min_net_profit_bps must be >= detection.min_net_profit_bps")
        for exchange in execution.price_coherence.reference_exchanges:
            settings = self.exchanges.get(exchange)
            if exchange in execution.exchanges:
                raise ValueError(
                    f"execution.price_coherence: {exchange.value} is one of the link's exchanges"
                )
            if (
                settings is None
                or not settings.enabled
                or settings.server not in servers
                or execution.asset in settings.skip_assets
            ):
                raise ValueError(
                    f"execution.price_coherence: {exchange.value} must be enabled on the "
                    f"link's server and monitor {execution.symbol}"
                )
        return self

    @model_validator(mode="after")
    def _live_needs_execution(self) -> Self:
        if self.app.mode is RunMode.LIVE and self.execution is None:
            raise ValueError("app.mode 'live' needs an execution section")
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
        """Exchanges monitored by this process: enabled, and tagged with its server when
        the server is known."""
        return [
            ex
            for ex, settings in self.exchanges.items()
            if settings.enabled and (self.server is None or settings.server == self.server)
        ]

    @property
    def all_enabled_exchanges(self) -> list[ExchangeId]:
        """Exchanges enabled on any server."""
        return [ex for ex, settings in self.exchanges.items() if settings.enabled]

    @property
    def server_label(self) -> str | None:
        """Label of this process's server, put at the head of its Telegram messages."""
        return self.servers.get(self.server) if self.server is not None else None

    @property
    def execution_server(self) -> str | None:
        """Server that monitors both exchanges of the execution link, and sends its orders."""
        if self.execution is None:
            return None
        return self.exchanges[self.execution.exchanges[0]].server

    @property
    def executes(self) -> bool:
        """This process sends real orders: ``live`` mode, on the link's server (or in a
        process that monitors every enabled exchange). The other servers only alert."""
        return (
            self.app.mode is RunMode.LIVE
            and self.execution is not None
            and self.server in (None, self.execution_server)
        )

    @property
    def symbols(self) -> list[str]:
        """Unified symbols monitored on every exchange, e.g. ``["BTC/USDC", ...]``."""
        return [f"{asset}/{self.reference_currency}" for asset in self.assets]

    def skipped_symbols(self, exchange: ExchangeId) -> list[str]:
        """Symbols not monitored on ``exchange`` (``exchanges.<id>.skip_assets``, D31)."""
        settings = self.exchanges.get(exchange)
        skipped = settings.skip_assets if settings is not None else ()
        return [f"{asset}/{self.reference_currency}" for asset in skipped]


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


def load_config(path: Path, *, server: str | None = None) -> AppConfig:
    """Load ``path``. ``server`` (default: the ARB_SERVER environment variable, if not
    empty) is the server this process runs on: only the exchanges tagged with it are
    monitored."""
    raw = read_yaml(path)
    server = server or os.environ.get(SERVER_ENV, "").strip() or None
    if server is not None:
        raw = {**raw, "server": server}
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
    missing = fees.missing(exchange.value for exchange in config.all_enabled_exchanges)
    if missing:
        names = ", ".join(missing)
        raise ConfigError(f"no trading fees in {path} for enabled exchange(s): {names}")
    return fees
