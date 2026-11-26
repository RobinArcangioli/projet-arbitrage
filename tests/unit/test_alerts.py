"""Telegram send queue (rate limit, 429, retries), anti-spam cooldown and system alerts.

Time is simulated: the sender's ``sleep`` advances a ManualClock instantly.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from arbitrage.alerts.opportunities import OpportunityAlerts
from arbitrage.alerts.sender import TelegramSender
from arbitrage.alerts.system import SystemAlerts
from arbitrage.alerts.telegram import (
    TelegramPermanentError,
    TelegramRetryAfterError,
    TelegramTransientError,
)
from arbitrage.clock import NS_PER_MS
from arbitrage.config import TelegramSection
from arbitrage.engine.types import (
    CloseReason,
    OpportunityClosed,
    OpportunityKey,
    OpportunityOpened,
)
from arbitrage.metrics import Metrics
from arbitrage.models import ConnectorHealth, ConnectorState, InvalidationReason
from arbitrage.orderbook.store import BookStore
from tests.helpers import TEST_FRESHNESS, FakeTelegram, FakeTime, drain, make_book
from tests.unit.test_health import StaticConnector
from tests.unit.test_telegram import sample_evaluation

KEY = OpportunityKey(symbol="BTC/USDT", buy_exchange="binance", sell_exchange="okx")
OTHER = OpportunityKey(symbol="ETH/USDT", buy_exchange="mexc", sell_exchange="bybit")


def _sender(
    time: FakeTime,
    api: FakeTelegram,
    *,
    max_per_minute: int = 20,
    queue_max_size: int = 500,
    max_message_age_s: float = 600,
    metrics: Metrics | None = None,
) -> TelegramSender:
    return TelegramSender(
        api,
        clock=time.clock,
        max_per_minute=max_per_minute,
        queue_max_size=queue_max_size,
        max_message_age_s=max_message_age_s,
        metrics=metrics,
        sleep=time.sleep,
    )


def _count(metrics: Metrics, name: str, **labels: str) -> float:
    return metrics.registry.get_sample_value(name, labels) or 0.0


# -- send queue -----------------------------------------------------------------------------


async def test_rate_limit_per_minute_and_per_second() -> None:
    time = FakeTime()
    api = FakeTelegram(time.clock)
    sender = _sender(time, api, max_per_minute=3)
    for i in range(5):
        assert sender.submit(f"m{i}", "system")
    await drain(sender)
    assert api.sent == ["m0", "m1", "m2", "m3", "m4"]
    # One per second; the 4th waits for the first to leave the 60 s window.
    assert api.sent_at_ms == [1_000, 2_000, 3_000, 61_000, 62_000]


async def test_flood_control_waits_retry_after_then_sends() -> None:
    time = FakeTime()
    metrics = Metrics()
    api = FakeTelegram(time.clock, failures=[TelegramRetryAfterError(7, "Too Many Requests")])
    sender = _sender(time, api, metrics=metrics)
    sender.submit("hello", "opportunity_open")
    await drain(sender)
    assert api.sent == ["hello"]
    assert api.sent_at_ms == [8_000]
    assert _count(metrics, "arb_telegram_retries_total", reason="rate_limited") == 1
    assert _count(metrics, "arb_telegram_messages_total", kind="opportunity_open", outcome="sent")


async def test_transient_errors_are_retried_with_backoff() -> None:
    time = FakeTime()
    metrics = Metrics()
    failures = [TelegramTransientError("ConnectError"), TelegramTransientError("HTTP 502")]
    api = FakeTelegram(time.clock, failures=failures)
    sender = _sender(time, api, metrics=metrics)
    sender.submit("hello", "system")
    await drain(sender)
    assert api.sent_at_ms == [1_000 + 1_000 + 2_000]  # backoff 1 s then 2 s
    assert _count(metrics, "arb_telegram_retries_total", reason="transient") == 2


async def test_rejected_message_is_dropped_and_the_next_one_sent() -> None:
    time = FakeTime()
    metrics = Metrics()
    api = FakeTelegram(time.clock, failures=[TelegramPermanentError(400, "chat not found")])
    sender = _sender(time, api, metrics=metrics)
    sender.submit("first", "system")
    sender.submit("second", "system")
    await drain(sender)
    assert api.sent == ["second"]
    assert _count(metrics, "arb_telegram_messages_total", kind="system", outcome="rejected") == 1
    assert sender.state()["dropped"] == 1


async def test_message_older_than_its_maximum_age_is_dropped() -> None:
    time = FakeTime()
    metrics = Metrics()
    failures: Sequence[Exception] = [TelegramTransientError("down")] * 10
    api = FakeTelegram(time.clock, failures=failures)
    sender = _sender(time, api, max_message_age_s=10, metrics=metrics)
    sender.submit("late", "system")
    await drain(sender)
    assert api.sent == []
    assert api.calls == 4  # after 1 + 2 + 4 + 8 s of backoff it is 15 s old
    assert _count(metrics, "arb_telegram_messages_total", kind="system", outcome="expired") == 1


async def test_full_queue_drops_new_messages_without_blocking() -> None:
    time = FakeTime()
    metrics = Metrics()
    sender = _sender(time, FakeTelegram(), queue_max_size=2, metrics=metrics)
    assert sender.submit("a", "system")
    assert sender.submit("b", "system")
    assert not sender.submit("c", "system")
    assert _count(metrics, "arb_telegram_messages_total", kind="system", outcome="queue_full") == 1
    assert _count(metrics, "arb_telegram_queue_size") == 2
    assert sender.abandon() == 2
    assert _count(metrics, "arb_telegram_messages_total", kind="system", outcome="shutdown") == 2
    assert sender.queue_size == 0


# -- opportunity alerts and cooldown ----------------------------------------------------------


def _opened(key: OpportunityKey) -> OpportunityOpened:
    return OpportunityOpened(
        key=key,
        threshold_bps=Decimal(10),
        min_net_profit_usdt=Decimal(5),
        reference_size_usdt=Decimal(5000),
        started_utc_ns=0,
        opened_utc_ns=0,
        evaluation=sample_evaluation(),
    )


def _closed(
    key: OpportunityKey, reason: CloseReason = CloseReason.BELOW_THRESHOLD
) -> OpportunityClosed:
    return OpportunityClosed(
        key=key,
        threshold_bps=Decimal(10),
        min_net_profit_usdt=Decimal(5),
        reference_size_usdt=Decimal(5000),
        started_utc_ns=0,
        ended_utc_ns=0,
        duration_ms=500.0,
        peak=sample_evaluation(),
        reason=reason,
    )


async def test_cooldown_after_a_close_suppresses_openings_of_the_same_pair() -> None:
    time = FakeTime()
    metrics = Metrics()
    api = FakeTelegram()
    sender = _sender(time, api)
    alerts = OpportunityAlerts(sender, TelegramSection(cooldown_s=60), time.clock, metrics)

    def at(seconds: float) -> None:
        time.clock.advance_ms(seconds * 1000 + 1000 - time.now_ms())

    at(0)
    alerts.on_opportunity_opened(_opened(KEY))  # alerted
    at(1)
    alerts.on_opportunity_closed(_closed(KEY))  # alerted; cooldown until 61 s
    at(30)
    alerts.on_opportunity_opened(_opened(KEY))  # cooldown: not alerted...
    alerts.on_opportunity_opened(_opened(OTHER))  # ...but another pair is
    at(31)
    alerts.on_opportunity_closed(_closed(KEY))  # not alerted either; cooldown until 91 s
    alerts.on_opportunity_closed(_closed(OTHER))
    at(80)
    alerts.on_opportunity_opened(_opened(KEY))  # 49 s after the last close: not alerted
    at(85)
    alerts.on_opportunity_closed(_closed(KEY))
    at(150)
    alerts.on_opportunity_opened(_opened(KEY))  # calm for 65 s: alerted
    at(151)
    alerts.on_opportunity_closed(_closed(KEY))
    await drain(sender)

    kinds = [text.splitlines()[0].split(" | ")[0] for text in api.sent]
    assert kinds == [
        "🟢 ARB OPEN BTC",
        "⚪ ARB CLOSED BTC",
        "🟢 ARB OPEN ETH",
        "⚪ ARB CLOSED ETH",
        "🟢 ARB OPEN BTC",
        "⚪ ARB CLOSED BTC",
    ]
    assert api.sent[4].endswith("Not alerted during the cooldown: 2 opportunities on this pair")
    assert _count(metrics, "arb_opportunity_alerts_total", outcome="alerted") == 3
    assert _count(metrics, "arb_opportunity_alerts_total", outcome="cooldown") == 2


async def test_open_and_close_alerts_can_be_turned_off() -> None:
    time = FakeTime()
    api = FakeTelegram()
    sender = _sender(time, api)
    alerts = OpportunityAlerts(
        sender, TelegramSection(send_on_open=False, cooldown_s=0), time.clock
    )
    alerts.on_opportunity_opened(_opened(KEY))
    alerts.on_opportunity_closed(_closed(KEY, CloseReason.SHUTDOWN))
    await drain(sender)
    assert [t.splitlines()[0][:14] for t in api.sent] == ["⚪ ARB CLOSED B"]
    assert alerts.closed_at_shutdown == 1


# -- system alerts ----------------------------------------------------------------------------


class SwitchableConnector(StaticConnector):
    def __init__(self, exchange: str, symbols: Sequence[str]) -> None:
        super().__init__(exchange, symbols)
        self.state = ConnectorState.CONNECTED
        self.last_error: str | None = None

    def health(self) -> ConnectorHealth:
        health = super().health()
        return ConnectorHealth(
            exchange=health.exchange,
            state=self.state,
            symbols=health.symbols,
            reconnects=0,
            session_started_utc_ns=None,
            last_message_mono_ns=None,
            last_error=self.last_error,
        )


class SystemSetup:
    def __init__(self, group_s: float = 0) -> None:
        self.time = FakeTime()
        self.api = FakeTelegram()
        self.sender = _sender(self.time, self.api)
        self.store = BookStore(self.time.clock, TEST_FRESHNESS)
        self.binance = SwitchableConnector("binance", ["BTC/USDT", "ETH/USDT"])
        self.okx = SwitchableConnector("okx", ["BTC/USDT"])
        for connector in (self.binance, self.okx):
            for symbol in connector.symbols:
                self.store.register(connector.exchange, symbol)
        self.monitor = SystemAlerts(
            self.sender,
            connectors=[self.binance, self.okx],
            store=self.store,
            clock=self.time.clock,
            disconnect_after_s=30,
            book_invalid_after_s=60,
            group_s=group_s,
        )
        self.t0_ms = self.time.now_ms()

    def feed(self, exchange: str, symbol: str, lag_ms: int | None = None) -> None:
        """A book received now, ``lag_ms`` after its exchange timestamp (None: none)."""
        received_utc_ns = 1_700_000_000_000 * NS_PER_MS + self.time.clock.monotonic_ns()
        self.store.apply(
            make_book(
                [("100", "1")],
                [("101", "1")],
                exchange=exchange,
                symbol=symbol,
                received_mono_ns=self.time.clock.monotonic_ns(),
                received_utc_ns=received_utc_ns,
                exchange_ts_ms=None if lag_ms is None else received_utc_ns // NS_PER_MS - lag_ms,
            )
        )

    def feed_all_valid(self) -> None:
        for exchange, symbol in (("binance", "BTC/USDT"), ("okx", "BTC/USDT")):
            self.feed(exchange, symbol)

    def check_at(self, seconds: float) -> list[str]:
        self.time.clock.advance_ms(self.t0_ms + seconds * 1000 - self.time.now_ms())
        return [type(change).__name__ for change in self.monitor.check()]


async def test_exchange_outage_alert_and_recovery() -> None:
    s = SystemSetup()
    s.okx.state = ConnectorState.BACKOFF
    s.okx.last_error = "NetworkError: connection reset"
    s.feed("binance", "ETH/USDT")
    s.store.invalidate("okx", "BTC/USDT", InvalidationReason.DISCONNECTED)
    for seconds in (0, 10, 29.9):
        s.feed_all_valid()
        s.feed("binance", "ETH/USDT")
        assert s.check_at(seconds) == []
    s.feed("binance", "BTC/USDT")
    s.feed("binance", "ETH/USDT")
    assert s.check_at(30) == ["ExchangeDown"]
    s.feed("binance", "BTC/USDT")
    s.feed("binance", "ETH/USDT")
    assert s.check_at(70) == []  # its book is covered by the exchange alert
    s.okx.state = ConnectorState.CONNECTED
    s.feed_all_valid()
    s.feed("binance", "ETH/USDT")
    assert s.check_at(75) == ["ExchangeUp"]
    await drain(s.sender)
    assert s.api.sent == [
        "🔴 SYSTEM | OKX disconnected for 30.0 s: its books are excluded"
        " | last error: NetworkError: connection reset",
        "🟢 SYSTEM | OKX reconnected after 1 min 15 s",
    ]


async def test_prolonged_unusable_book_alert_and_recovery_in_one_message() -> None:
    s = SystemSetup()
    s.feed_all_valid()
    s.store.invalidate("binance", "ETH/USDT", InvalidationReason.SEQUENCE_GAP)
    assert s.check_at(0) == []
    s.feed_all_valid()
    assert s.check_at(59) == []
    s.feed_all_valid()
    assert s.check_at(60) == ["BookUnusable"]
    s.feed_all_valid()
    s.feed("binance", "ETH/USDT")
    s.okx.state = ConnectorState.CONNECTING  # changes found by one check: one message
    assert s.check_at(61) == ["BookUsable"]
    assert s.check_at(91) == ["ExchangeDown"]
    await drain(s.sender)
    assert s.api.sent[0] == (
        "🟠 SYSTEM | Binance ETH/USDT book unusable for 1 min 00 s (sequence_gap): excluded"
    )
    assert s.api.sent[1] == "🟢 SYSTEM | Binance ETH/USDT book usable again after 1 min 01 s"


async def test_changes_found_together_are_sent_as_one_message() -> None:
    s = SystemSetup()
    s.binance.state = ConnectorState.CONNECTING
    s.okx.state = ConnectorState.CONNECTING
    assert s.check_at(0) == []
    assert s.check_at(30) == ["ExchangeDown", "ExchangeDown"]
    await drain(s.sender)
    [message] = s.api.sent
    assert message.splitlines() == [
        "🔴 SYSTEM | Binance disconnected for 30.0 s: its books are excluded",
        "🔴 SYSTEM | OKX disconnected for 30.0 s: its books are excluded",
    ]


async def test_stale_book_is_reported_as_stale() -> None:
    s = SystemSetup()
    s.feed_all_valid()
    s.feed("binance", "ETH/USDT")
    assert s.check_at(1) == []  # 1 s old: still fresh (max_age_ms 1500)
    # BTC keeps updating; ETH stays unchanged and no connection-alive mark arrives, so it
    # is stale from 1.5 s. The outage starts at the first check that sees it (2 s).
    for seconds in (2, 30, 61.9):
        s.feed_all_valid()
        assert s.check_at(seconds) == []
    s.feed_all_valid()
    assert s.check_at(62) == ["BookUnusable"]
    await drain(s.sender)
    assert s.api.sent == [
        "🟠 SYSTEM | Binance ETH/USDT book unusable for 1 min 00 s (stale): excluded"
    ]


async def test_market_not_listed_is_never_reported() -> None:
    s = SystemSetup()
    s.store.invalidate("binance", "ETH/USDT", InvalidationReason.NOT_LISTED)
    for seconds in (0, 61, 3600):
        s.check_at(seconds)  # move the clock, then keep the listed books fresh
        s.feed_all_valid()
        assert s.check_at(seconds) == []
    await drain(s.sender)
    assert s.api.sent == []


async def test_books_of_a_late_stream_are_reported_as_late() -> None:
    s = SystemSetup()
    for seconds in (0, 30, 59.9, 60):
        s.feed("okx", "BTC/USDT")
        s.feed("binance", "BTC/USDT", lag_ms=4000)  # received 4 s after the exchange event
        s.feed("binance", "ETH/USDT")  # no timestamp, but on the same late connection
        assert s.check_at(seconds) == ([] if seconds < 60 else ["BookUnusable"] * 2)
    await drain(s.sender)
    [message] = s.api.sent
    assert message.splitlines() == [
        "🟠 SYSTEM | Binance BTC/USDT book unusable for 1 min 00 s (stream late): excluded",
        "🟠 SYSTEM | Binance ETH/USDT book unusable for 1 min 00 s (stream late): excluded",
    ]


async def test_changes_within_the_group_window_share_one_message() -> None:
    s = SystemSetup(group_s=15)
    s.binance.state = ConnectorState.BACKOFF
    assert s.check_at(0) == []
    s.okx.state = ConnectorState.BACKOFF
    assert s.check_at(10) == []
    assert s.check_at(30) == ["ExchangeDown"]  # opens the group: sent at 45 s
    assert s.check_at(40) == ["ExchangeDown"]
    assert s.check_at(44.9) == []
    assert s.sender.queue_size == 0
    assert s.check_at(45) == []
    assert s.sender.queue_size == 1
    s.binance.state = ConnectorState.CONNECTED
    assert s.check_at(50) == ["ExchangeUp"]
    s.monitor.flush()  # at shutdown: the pending group is sent at once
    await drain(s.sender)
    assert [m.splitlines() for m in s.api.sent] == [
        [
            "🔴 SYSTEM | Binance disconnected for 30.0 s: its books are excluded",
            "🔴 SYSTEM | OKX disconnected for 30.0 s: its books are excluded",
        ],
        ["🟢 SYSTEM | Binance reconnected after 50.0 s"],
    ]
