"""Command line of the recording and replay tools.

    python -m arbitrage.replay record [--duration 10m] [--output FILE]
                                      [--exchanges ...] [--assets ...]
    python -m arbitrage.replay replay FILE [--thresholds 10 30 0.3%] [--speed 0]
                                      [--telegram] [--json FILE]

``scripts/record.py`` and ``scripts/replay.py`` run the same commands. Exit codes: 0 on
success, 1 when a replay did not rebuild the live books identically, 2 on a configuration
or recording error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from arbitrage.alerts.telegram import TelegramClient
from arbitrage.config import (
    CONFIG_PATH_ENV,
    DEFAULT_CONFIG_PATH,
    AppConfig,
    ConfigError,
    load_config,
    load_fees,
    load_secrets,
)
from arbitrage.logs import configure_logging
from arbitrage.replay.backtest import Backtest, ReplayOptions
from arbitrage.replay.recorder import record
from arbitrage.replay.recording import SUFFIX, RecordingError
from arbitrage.replay.report import BacktestReport

EXIT_BOOKS_DIFFER = 1
EXIT_ERROR = 2
RECORDINGS_DIR = Path("data/recordings")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|m|h)?$")
_UNIT_S = {"s": 1, "m": 60, "h": 3600, None: 1}


def duration_arg(text: str) -> float:
    """Seconds, or a number followed by s, m or h (``90``, ``10m``, ``1h``)."""
    match = _DURATION.match(text.strip())
    if not match or float(match[1]) <= 0:
        raise argparse.ArgumentTypeError(f"invalid duration {text!r} (e.g. 90, 10m, 1h)")
    return float(match[1]) * _UNIT_S[match[2]]


def threshold_arg(text: str) -> Decimal:
    """A net spread threshold in bps (``30``) or in percent (``0.3%``; a decimal comma is
    accepted: ``0,3%``)."""
    value = text.strip().replace(",", ".")
    percent = value.endswith("%")
    try:
        number = Decimal(value.removesuffix("%").strip())
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            f"invalid threshold {text!r} (bps such as 30, or percent such as 0.3%)"
        ) from None
    bps = number * 100 if percent else number
    if not bps.is_finite() or bps < 0:
        raise argparse.ArgumentTypeError(f"invalid threshold {text!r}")
    return bps.normalize() if bps == bps.to_integral() else bps


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"configuration file (default: ${CONFIG_PATH_ENV} or {DEFAULT_CONFIG_PATH})",
    )
    common.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING or ERROR")
    parser = argparse.ArgumentParser(
        prog="python -m arbitrage.replay",
        description="Record raw market data, and replay it through the detection engine.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    rec = commands.add_parser(
        "record", parents=[common], help="record the configured exchanges for a while"
    )
    rec.add_argument("--duration", type=duration_arg, default=60.0, help="90, 10m, 1h")
    rec.add_argument("--output", type=Path, default=None, help=f"default: {RECORDINGS_DIR}/")
    rec.add_argument("--exchanges", nargs="+", default=(), help="subset of the enabled ones")
    rec.add_argument("--assets", nargs="+", default=(), help="subset, e.g. BTC ETH")

    rep = commands.add_parser(
        "replay", parents=[common], help="backtest a recording and print the report"
    )
    rep.add_argument("recording", type=Path)
    rep.add_argument(
        "--thresholds",
        nargs="+",
        type=threshold_arg,
        default=(),
        help="net spread thresholds to compare, in bps (30) or percent (0.3%%); "
        "default: detection.min_net_profit_bps",
    )
    rep.add_argument(
        "--speed", type=float, default=0.0, help="0: as fast as possible (default), 1: real time"
    )
    rep.add_argument("--exchanges", nargs="+", default=(), help="subset of the recorded ones")
    rep.add_argument("--symbols", nargs="+", default=(), help="subset, e.g. BTC/USDC")
    rep.add_argument(
        "--telegram",
        action="store_true",
        help="send the alerts of the first threshold to Telegram (marked REPLAY); "
        "needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID",
    )
    rep.add_argument("--json", type=Path, default=None, help="also write the report as JSON")
    rep.add_argument("--pairs", type=int, default=10, help="pairs listed per threshold")
    return parser


def restrict(config: AppConfig, exchanges: Sequence[str], assets: Sequence[str]) -> AppConfig:
    """``config`` with only some of its enabled exchanges and assets."""
    enabled = [exchange.value for exchange in config.enabled_exchanges]
    unknown = sorted(set(exchanges) - set(enabled)) + sorted(
        {a.upper() for a in assets} - set(config.assets)
    )
    if unknown:
        raise ConfigError(f"not enabled in the configuration: {', '.join(unknown)}")
    data: dict[str, Any] = config.model_dump()
    kept = [a for a in config.assets if not assets or a in {x.upper() for x in assets}]
    data["assets"] = kept
    # The chosen exchanges keep their settings; their skipped assets (D31) are restricted
    # to the chosen ones.
    data["exchanges"] = {
        exchange.value: {
            **settings.model_dump(),
            "skip_assets": [a for a in settings.skip_assets if a in kept],
        }
        for exchange, settings in config.exchanges.items()
        if not exchanges or exchange.value in exchanges
    }
    return AppConfig.model_validate(data)


def _config_path(args: argparse.Namespace) -> Path:
    import os

    return args.config or Path(os.environ.get(CONFIG_PATH_ENV, str(DEFAULT_CONFIG_PATH)))


async def _record(args: argparse.Namespace, config: AppConfig) -> int:
    output = args.output or RECORDINGS_DIR / (
        datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ") + SUFFIX
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    summary = await record(config, output, duration_s=args.duration, stop=stop)
    counts = summary.counts
    print(
        f"Recorded {summary.duration_s:.0f} s to {summary.path} "
        f"({summary.size_bytes / 1e6:.1f} MB): {counts.get('ws', 0)} frames, "
        f"{counts.get('rest', 0)} REST snapshots, {counts.get('book', 0)} books, "
        f"{summary.sessions} connector session(s)"
    )
    return 0


async def _replay(args: argparse.Namespace, config: AppConfig, config_path: Path) -> int:
    fees = load_fees(config, config_path)
    telegram = None
    if args.telegram:
        secrets = load_secrets()
        telegram = TelegramClient(
            secrets.telegram_bot_token.get_secret_value(),
            secrets.telegram_chat_id.get_secret_value(),
        )
    options = ReplayOptions(
        speed=args.speed,
        thresholds_bps=tuple(dict.fromkeys(args.thresholds)),
        exchanges=tuple(args.exchanges),
        symbols=tuple(s.upper() for s in args.symbols),
        telegram=telegram,
    )
    try:
        result = await Backtest(config, fees, args.recording, options).run()
    finally:
        if telegram is not None:
            await telegram.aclose()
    report = BacktestReport.build(result)
    print(report.to_text(pairs=args.pairs))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")
        print(f"\nJSON report: {args.json}")
    identical, checked = report.books_identical
    return 0 if identical == checked else EXIT_BOOKS_DIFFER


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    default_level = "INFO" if args.command == "record" else "WARNING"
    configure_logging((args.log_level or default_level).upper())
    try:
        config_path = _config_path(args)
        config = load_config(config_path)
        if args.command == "record":
            config = restrict(config, args.exchanges, args.assets)
            return asyncio.run(_record(args, config))
        return asyncio.run(_replay(args, config, config_path))
    except (ConfigError, RecordingError, FileNotFoundError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_ERROR
