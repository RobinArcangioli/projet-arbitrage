"""The owner's Telegram commands in ``live`` mode (milestone 2.3, D39).

Long polling of getUpdates (https://core.telegram.org/bots/api#getupdates). Only messages
of the owner's chat (``TELEGRAM_CHAT_ID``) starting with ``/`` are commands; anything
else is ignored and logged. Commands sent while the engine was not running are dropped at
start (negative offset: "All previous updates will be forgotten"), so that an old
``/resume`` is never applied. Answers go through the alert queue, like every message.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable

from arbitrage.alerts.sender import AlertQueue
from arbitrage.alerts.telegram import TelegramError, TelegramRetryAfterError
from arbitrage.logs import get_logger, redact

_log = get_logger(__name__)

POLL_TIMEOUT_S = 25
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 60.0

Handler = Callable[[str], Awaitable[str]]
Sleep = Callable[[float], Awaitable[None]]


@runtime_checkable
class UpdatesApi(Protocol):
    async def get_updates(
        self, *, offset: int | None = None, timeout_s: int = 0
    ) -> list[dict[str, Any]]: ...


class TelegramCommands:
    def __init__(
        self,
        api: UpdatesApi,
        owner_chat_id: str,
        handler: Handler,
        replies: AlertQueue,
        *,
        sleep: Sleep = asyncio.sleep,
        poll_timeout_s: int = POLL_TIMEOUT_S,
    ) -> None:
        self._api = api
        self._owner = str(owner_chat_id)
        self._handler = handler
        self._replies = replies
        self._sleep = sleep
        self._timeout = poll_timeout_s
        self._offset: int | None = None

    async def run(self) -> None:
        backoff = BACKOFF_INITIAL_S
        dropped = False
        while True:
            try:
                if not dropped:
                    await self._drop_pending()
                    dropped = True
                updates = await self._api.get_updates(offset=self._offset, timeout_s=self._timeout)
                backoff = BACKOFF_INITIAL_S
            except TelegramRetryAfterError as exc:
                await self._sleep(exc.retry_after_s)
                continue
            except TelegramError as exc:
                _log.warning("telegram_commands_failed", error=redact(str(exc)))
                await self._sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue
            for update in updates:
                await self.handle(update)

    async def _drop_pending(self) -> None:
        pending = await self._api.get_updates(offset=-1, timeout_s=0)
        if pending:
            self._offset = int(pending[-1]["update_id"]) + 1
            # Confirms them: the next call starts after the last one.
            await self._api.get_updates(offset=self._offset, timeout_s=0)
            _log.info("telegram_commands_dropped_at_start", last_update_id=self._offset - 1)

    async def handle(self, update: dict[str, Any]) -> None:
        self._offset = int(update["update_id"]) + 1
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        text = str(message.get("text") or "")
        if str(chat.get("id")) != self._owner:
            _log.warning("telegram_command_ignored", reason="not the owner's chat")
            return
        if not text.startswith("/"):
            return
        command = text.split()[0]
        _log.info("telegram_command", command=command)
        try:
            reply = await self._handler(text)
        except Exception as exc:
            _log.exception("telegram_command_failed", command=command)
            reply = redact(f"{command} failed: {type(exc).__name__}: {exc}")[:500]
        self._replies.submit(reply, "command")
