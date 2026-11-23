"""Entry point: ``python -m arbitrage``.

Exit codes: 0 on a clean stop (SIGTERM / SIGINT), 2 on a configuration error.
"""

from __future__ import annotations

import asyncio
import signal
import sys

import uvloop

from arbitrage.app import Application
from arbitrage.config import ConfigError, Settings, load_settings
from arbitrage.logs import configure_logging, get_logger

EXIT_CONFIG_ERROR = 2


async def _serve(settings: Settings) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await Application(settings).run(stop)


def main() -> int:
    configure_logging("INFO")
    log = get_logger("arbitrage")
    try:
        settings = load_settings()
        configure_logging(settings.config.app.log_level.value)
        uvloop.run(_serve(settings))
    except ConfigError as exc:
        log.error("config_invalid", error=str(exc))
        sys.stderr.write(f"\nConfiguration error — the service will not start.\n{exc}\n")
        return EXIT_CONFIG_ERROR
    return 0


if __name__ == "__main__":
    sys.exit(main())
