"""``python -m arbitrage.execution check [--record]``: account check of the execution link.

Run on the server by ``make vps-account-check`` (scripts/remote.sh), with the keys file
passed to the container. See ``arbitrage.execution.check``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from arbitrage.config import (
    CONFIG_PATH_ENV,
    DEFAULT_CONFIG_PATH,
    AppConfig,
    ConfigError,
    load_config,
    load_fees,
)
from arbitrage.execution.accounts import READERS, AccountError, AccountReader
from arbitrage.execution.check import AccountSnapshot, Level, evaluate, render
from arbitrage.execution.credentials import CredentialsError, load_credentials, private_exchange
from arbitrage.logs import configure_logging, redact
from arbitrage.storage.ledger import record_balances
from arbitrage.storage.migrate import apply_migrations
from arbitrage.storage.writer import postgres_connector

EXIT_OK, EXIT_FINDINGS, EXIT_CANNOT_RUN = 0, 1, 2


async def _snapshot(reader: AccountReader, symbol: str) -> AccountSnapshot:
    try:
        return AccountSnapshot(
            exchange=reader.exchange,
            balances=await reader.balances(),
            fee=await reader.trading_fee(symbol),
            rules=await reader.market_rules(symbol),
            mid=await reader.mid_price(symbol),
        )
    finally:
        await reader.close()


async def _record(config: AppConfig, snapshots: list[AccountSnapshot]) -> int:
    password = os.environ.get("POSTGRES_PASSWORD", "")
    if not password:
        raise ConfigError("--record needs POSTGRES_PASSWORD")
    conn = await postgres_connector(config.storage.postgres, password)()
    try:
        await apply_migrations(conn)
        read_at = datetime.now(UTC)
        count = 0
        for snap in snapshots:
            count += await record_balances(
                conn, snap.exchange.value, snap.balances.values(), read_at=read_at, source="check"
            )
        return count
    finally:
        await conn.close()


async def check(config: AppConfig, config_path: Path, record: bool) -> int:
    execution = config.execution
    if execution is None:
        raise ConfigError("no execution section in the configuration")
    fees = load_fees(config, config_path)
    timeout_s = config.connectors.rest_timeout_s
    credentials = [load_credentials(exchange) for exchange in execution.exchanges]
    readers = [READERS[c.exchange](private_exchange(c, timeout_s=timeout_s)) for c in credentials]
    snapshots = [await _snapshot(reader, execution.symbol) for reader in readers]
    quantity, findings = evaluate(execution, fees, snapshots)
    print(render(execution, fees, snapshots, quantity, findings))
    if record:
        print(f"\nRecorded {await _record(config, snapshots)} balance rows (exec_balances).")
    return EXIT_FINDINGS if any(f.level is Level.ERROR for f in findings) else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m arbitrage.execution")
    sub = parser.add_subparsers(dest="command", required=True)
    check_parser = sub.add_parser("check", help="read-only check of the execution accounts")
    check_parser.add_argument(
        "--record", action="store_true", help="also write the balances to the ledger"
    )
    args = parser.parse_args(argv)
    configure_logging("WARNING")
    path = Path(os.environ.get(CONFIG_PATH_ENV, str(DEFAULT_CONFIG_PATH)))
    try:
        config = load_config(path)
        return asyncio.run(check(config, path, args.record))
    except (ConfigError, CredentialsError, AccountError) as exc:
        sys.stderr.write(redact(f"Account check cannot run: {exc}\n"))
        return EXIT_CANNOT_RUN
    except Exception as exc:  # exchange unreachable, authentication refused, ...
        sys.stderr.write(redact(f"Account check failed: {type(exc).__name__}: {exc}\n"))
        return EXIT_CANNOT_RUN


if __name__ == "__main__":
    sys.exit(main())
