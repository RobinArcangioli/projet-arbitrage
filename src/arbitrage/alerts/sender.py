"""Rate-limited Telegram send queue (specification sections 5.3 and 6.5).

Callers ``submit`` messages without waiting: the engine is never slowed by Telegram. One
task sends them in order:

* rate limit: at most ``max_per_minute`` messages in any 60 s window and at least
  ``min_interval_s`` between two messages ("In a single chat, avoid sending more than one
  message per second"; "In a group, bots are not be able to send more than 20 messages per
  minute": https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this);
* HTTP 429: wait ``retry_after`` seconds, as the API asks, then repeat the request
  (https://core.telegram.org/bots/api#responseparameters);
* network or server errors: retry with exponential backoff (1 s to 30 s);
* rejected requests (bad token, unknown chat): dropped, since repeating cannot succeed;
* a message not sent within ``max_message_age_s`` is dropped; when the queue is full, new
  messages are dropped. Every drop is logged and counted.

A Telegram outage therefore never stops the monitor; alerts are only delayed or lost.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from arbitrage.alerts.telegram import (
    TelegramApi,
    TelegramPermanentError,
    TelegramRetryAfterError,
)
from arbitrage.clock import NS_PER_S, Clock
from arbitrage.logs import get_logger, redact
from arbitrage.metrics import Metrics

_log = get_logger(__name__)

WINDOW_NS = 60 * NS_PER_S
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 30.0

Sleep = Callable[[float], Awaitable[None]]


@dataclass(slots=True)
class _Message:
    text: str
    kind: str  # opportunity_open, opportunity_close, system, test
    enqueued_mono_ns: int


class AlertQueue(Protocol):
    """Where alert texts are submitted: the Telegram sender, or a replay's collector."""

    def submit(self, text: str, kind: str) -> bool: ...


class TelegramSender:
    def __init__(
        self,
        api: TelegramApi,
        *,
        clock: Clock,
        max_per_minute: int,
        queue_max_size: int = 500,
        max_message_age_s: float = 600,
        min_interval_s: float = 1.0,
        metrics: Metrics | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._api = api
        self._clock = clock
        self._max_per_minute = max_per_minute
        self._max_age_ns = int(max_message_age_s * NS_PER_S)
        self._min_interval_ns = int(min_interval_s * NS_PER_S)
        self._metrics = metrics
        self._sleep = sleep
        self._queue: asyncio.Queue[_Message] = asyncio.Queue(maxsize=queue_max_size)
        self._sent_mono_ns: deque[int] = deque()
        self._sent = 0
        self._dropped = 0
        self._last_error: str | None = None

    # -- producers (synchronous, never block) ---------------------------------------------

    def submit(self, text: str, kind: str) -> bool:
        """Queue ``text`` for sending; False if it was dropped because the queue is full."""
        try:
            self._queue.put_nowait(_Message(text, kind, self._clock.monotonic_ns()))
        except asyncio.QueueFull:
            self._drop(kind, "queue_full")
            _log.error("telegram_queue_full", kind=kind, size=self._queue.qsize())
            return False
        self._set_queue_gauge()
        return True

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    def state(self) -> dict[str, Any]:
        """For /health."""
        return {
            "queued": self._queue.qsize(),
            "sent": self._sent,
            "dropped": self._dropped,
            "last_error": self._last_error,
        }

    # -- consumer -------------------------------------------------------------------------

    async def run(self) -> None:
        """Send queued messages until cancelled."""
        while True:
            message = await self._queue.get()
            try:
                await self._deliver(message)
            finally:
                self._queue.task_done()
                self._set_queue_gauge()

    async def flush(self, timeout_s: float) -> bool:
        """Wait until every queued message is handled (``run`` must be running)."""
        try:
            await asyncio.wait_for(self._queue.join(), timeout_s)
        except TimeoutError:
            _log.warning("telegram_flush_incomplete", pending=self._queue.qsize())
            return False
        return True

    def abandon(self) -> int:
        """Drop the messages still queued (at shutdown, after ``flush``)."""
        count = 0
        while not self._queue.empty():
            message = self._queue.get_nowait()
            self._queue.task_done()
            self._drop(message.kind, "shutdown")
            count += 1
        self._set_queue_gauge()
        if count:
            _log.warning("telegram_messages_abandoned", count=count)
        return count

    # -- internals ------------------------------------------------------------------------

    async def _deliver(self, message: _Message) -> None:
        backoff_s = BACKOFF_INITIAL_S
        while True:
            await self._respect_rate_limit()
            age_ns = self._clock.monotonic_ns() - message.enqueued_mono_ns
            if age_ns > self._max_age_ns:
                self._drop(message.kind, "expired")
                _log.error("telegram_message_expired", kind=message.kind, age_s=age_ns // NS_PER_S)
                return
            try:
                await self._api.send_message(message.text)
            except TelegramRetryAfterError as exc:
                self._retry("rate_limited", exc)
                await self._sleep(exc.retry_after_s)
            except TelegramPermanentError as exc:
                self._last_error = str(exc)
                self._drop(message.kind, "rejected")
                _log.error("telegram_message_rejected", kind=message.kind, error=str(exc))
                return
            except Exception as exc:  # TelegramTransientError, or anything unexpected
                self._retry("transient", exc)
                await self._sleep(backoff_s)
                backoff_s = min(backoff_s * 2, BACKOFF_MAX_S)
            else:
                self._sent_mono_ns.append(self._clock.monotonic_ns())
                self._sent += 1
                self._last_error = None
                if self._metrics is not None:
                    self._metrics.telegram_messages.labels(kind=message.kind, outcome="sent").inc()
                return

    async def _respect_rate_limit(self) -> None:
        while True:
            now = self._clock.monotonic_ns()
            sent = self._sent_mono_ns
            while sent and now - sent[0] >= WINDOW_NS:
                sent.popleft()
            wait_ns = 0
            if sent:
                wait_ns = max(wait_ns, sent[-1] + self._min_interval_ns - now)
            if len(sent) >= self._max_per_minute:
                wait_ns = max(wait_ns, sent[0] + WINDOW_NS - now)
            if wait_ns <= 0:
                return
            await self._sleep(wait_ns / NS_PER_S)

    def _retry(self, reason: str, exc: BaseException) -> None:
        self._last_error = redact(f"{type(exc).__name__}: {exc}")
        if self._metrics is not None:
            self._metrics.telegram_retries.labels(reason=reason).inc()
        _log.warning("telegram_send_retry", reason=reason, error=self._last_error)

    def _drop(self, kind: str, outcome: str) -> None:
        self._dropped += 1
        if self._metrics is not None:
            self._metrics.telegram_messages.labels(kind=kind, outcome=outcome).inc()

    def _set_queue_gauge(self) -> None:
        if self._metrics is not None:
            self._metrics.telegram_queue.set(self._queue.qsize())
