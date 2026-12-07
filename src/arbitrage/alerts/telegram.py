"""Telegram Bot API client: only the methods the monitor needs.

Official reference (Bot API, https://core.telegram.org/bots/api):

* requests are ``https://api.telegram.org/bot<token>/METHOD_NAME`` over HTTPS, with JSON
  bodies accepted (#making-requests). The token is part of the URL: URLs are never logged
  (see ``arbitrage.logs``: httpx request logs are silenced and the token is redacted);
* the response is a JSON object that always has a Boolean ``ok``; ``result`` on success,
  otherwise ``description``, ``error_code`` (contents subject to change) and optionally
  ``parameters`` (ResponseParameters, #responseparameters);
* ``parameters.retry_after``: "In case of exceeding flood control, the number of seconds
  left to wait before the request can be repeated" (HTTP 429, see the bots FAQ);
* sendMessage (#sendmessage): ``chat_id`` and ``text``, 1-4096 characters after entities
  parsing. Messages are sent as plain text (no ``parse_mode``): nothing needs escaping;
* getMe (#getme) and getUpdates (#getupdates, does not work while a webhook is set;
  updates are kept up to 24 hours) are used by the ``chat-id`` helper; getUpdates also
  reads the owner's commands in ``live`` mode (``execution/commands.py``): ``offset``
  "Must be greater by one than the highest among the identifiers of previously received
  updates", a negative offset retrieves the last updates and "All previous updates will
  be forgotten", ``timeout`` "Timeout in seconds for long polling", ``allowed_updates``.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx
import orjson

from arbitrage.logs import redact, register_secret

API_URL = "https://api.telegram.org"
MAX_TEXT_LENGTH = 4096  # sendMessage: 1-4096 characters


class TelegramError(Exception):
    """A request failed. Messages never contain the bot token."""


class TelegramRetryAfterError(TelegramError):
    """Flood control (HTTP 429): the request can be repeated after ``retry_after_s``."""

    def __init__(self, retry_after_s: float, description: str) -> None:
        super().__init__(f"rate limited, retry after {retry_after_s:g} s: {description}")
        self.retry_after_s = retry_after_s


class TelegramPermanentError(TelegramError):
    """Rejected request (bad token, unknown chat, bot blocked, invalid text): retrying the
    same request cannot succeed."""

    def __init__(self, status: int, description: str) -> None:
        super().__init__(f"HTTP {status}: {description}")
        self.status = status


class TelegramTransientError(TelegramError):
    """Network failure, timeout or server error: the request may succeed later."""


class TelegramApi(Protocol):
    async def send_message(self, text: str) -> None: ...

    async def aclose(self) -> None: ...


class PrefixedTelegram:
    """Puts ``prefix`` at the head of every message: the server label (D29) or the replay
    mark."""

    def __init__(self, api: TelegramApi, prefix: str) -> None:
        self._api = api
        self._prefix = prefix

    async def send_message(self, text: str) -> None:
        await self._api.send_message(self._prefix + text)

    async def aclose(self) -> None:
        await self._api.aclose()


def server_prefix(label: str | None) -> str:
    """Head of the messages sent from the server labelled ``label`` (none without one)."""
    return f"[{label}] " if label else ""


class TelegramClient:
    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        timeout_s: float = 10.0,
        base_url: str = API_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        register_secret(token)
        self._chat_id = chat_id
        self._http = httpx.AsyncClient(
            base_url=f"{base_url}/bot{token}/",
            timeout=timeout_s,
            transport=transport,
            headers={"User-Agent": "arbitrage-monitor"},
        )

    async def send_message(self, text: str) -> None:
        if len(text) > MAX_TEXT_LENGTH:
            text = text[: MAX_TEXT_LENGTH - 1] + "…"
        await self._call("sendMessage", {"chat_id": self._chat_id, "text": text})

    async def get_me(self) -> dict[str, Any]:
        result: dict[str, Any] = await self._call("getMe", {})
        return result

    async def get_updates(
        self, *, offset: int | None = None, timeout_s: int = 0
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": timeout_s, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        # Long polling: the request lasts up to timeout_s.
        result: list[dict[str, Any]] = await self._call(
            "getUpdates", payload, timeout_s=timeout_s + 10
        )
        return result

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(
        self, method: str, payload: dict[str, Any], *, timeout_s: float | None = None
    ) -> Any:
        try:
            if timeout_s is None:
                response = await self._http.post(method, json=payload)
            else:
                response = await self._http.post(method, json=payload, timeout=timeout_s)
        except httpx.HTTPError as exc:
            # The exception text may contain the request URL, hence the token.
            raise TelegramTransientError(
                f"{type(exc).__name__}: {redact(str(exc)) or 'no detail'}"
            ) from None
        try:
            body: Any = orjson.loads(response.content)
        except orjson.JSONDecodeError:
            body = None
        if isinstance(body, dict) and body.get("ok") is True:
            return body.get("result")
        description = "no description"
        retry_after: Any = None
        if isinstance(body, dict):
            description = str(body.get("description") or description)
            parameters = body.get("parameters")
            if isinstance(parameters, dict):
                retry_after = parameters.get("retry_after")
        status = response.status_code
        if status == 429 or isinstance(retry_after, int | float):
            wait = float(retry_after) if isinstance(retry_after, int | float) else 5.0
            raise TelegramRetryAfterError(max(wait, 1.0), redact(description))
        if 400 <= status < 500:
            raise TelegramPermanentError(status, redact(description))
        raise TelegramTransientError(f"HTTP {status}: {redact(description)}")
