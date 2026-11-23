"""Structured JSON logging (structlog), one JSON object per line on stdout, UTC timestamps.

Logs from third-party libraries going through the standard ``logging`` module (aiohttp,
asyncio, ccxt) are rendered with the same JSON format.

Secrets registered with ``register_secret`` (the Telegram bot token, which is part of every
Bot API URL) are replaced by ``<redacted>`` in every rendered line, exception text included.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

import orjson
import structlog

_SECRETS: set[str] = set()
REDACTED = "<redacted>"


def register_secret(value: str) -> None:
    """Never write ``value`` to the logs (values shorter than 8 characters are ignored)."""
    if len(value) >= 8:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in _SECRETS:
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


def _json_dumps(obj: Any, **_: Any) -> str:
    return redact(orjson.dumps(obj, default=str).decode())


def configure_logging(level: str = "INFO") -> None:
    shared: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(serializer=_json_dumps),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Access logs would add one line per Prometheus scrape; they carry no useful signal.
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    # httpx logs every request URL at INFO; Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger
