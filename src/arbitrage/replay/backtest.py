"""Backtest: a recording replayed through the production pipeline (``scripts/replay.py``).

The replayed connectors (``player.py``) feed the same dispatcher, book store and detection
engine as the service. Several thresholds can be compared in one pass: each one gets its
own detection engine and opportunity alerts on the shared books. The first threshold is
the primary one: only its alerts can go to Telegram (``ReplayOptions.telegram``, off by
default; each message then starts with ``REPLAY``) and only its opportunities can be
written to a database (``ReplayOptions.database``, used by the integration tests).

The result is a detection backtest: what the engine would have detected and alerted on
the recorded books, not what trades would have earned (no execution latency, liquidity
taken by others, balances or transfers).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from arbitrage.alerts.opportunities import OpportunityAlerts
from arbitrage.alerts.sender import TelegramSender
from arbitrage.alerts.telegram import PrefixedTelegram, TelegramApi
from arbitrage.config import EXCLUDED_EXCHANGES, AppConfig, ConfigError, ExchangeId
from arbitrage.connectors.factory import build_connectors
from arbitrage.dispatcher import MarketDataDispatcher
from arbitrage.engine.detector import DetectionEngine
from arbitrage.engine.evaluate import SizeSettings, evaluate_pair
from arbitrage.engine.sink import FanOutSink, OpportunitySink
from arbitrage.engine.types import (
    OpportunityClosed,
    OpportunityKey,
    OpportunityOpened,
    PairEvaluation,
    Unavailable,
)
from arbitrage.fees import FeeProvider
from arbitrage.logs import get_logger
from arbitrage.market_registry import MarketRegistry
from arbitrage.metrics import Metrics
from arbitrage.models import ConnectorEvent, MarketSpec, OrderBook
from arbitrage.orderbook.store import BookStore, FreshnessPolicy
from arbitrage.replay.ccxt_replay import ReplayMixin
from arbitrage.replay.player import (
    BookCheck,
    BookVerifier,
    FeedStats,
    Player,
    ReplayClock,
    ReplayStats,
    VerifyingSink,
    settle,
)
from arbitrage.replay.recording import (
    TOKEN_FORMAT,
    Header,
    RecordingError,
    iter_records,
    read_header,
)
from arbitrage.storage.writer import ConnectFn, StorageWriter

_log = get_logger(__name__)

REPLAY_PREFIX = "REPLAY · "
FLUSH_TIMEOUT_S = 10.0
_KEPT_ALERT_TEXTS = 200


@dataclass(frozen=True)
class ReplayOptions:
    speed: float = 0.0  # 0: as fast as possible, 1: real time
    # Net spread thresholds to compare, in bps; empty: detection.min_net_profit_bps.
    thresholds_bps: tuple[Decimal, ...] = ()
    exchanges: tuple[str, ...] = ()  # empty: every recorded exchange
    symbols: tuple[str, ...] = ()  # empty: every recorded symbol
    telegram: TelegramApi | None = None  # None: alerts are only counted
    database: ConnectFn | None = None  # None: nothing is written
    verify_books: bool = True


class AlertLog:
    """Replaces the Telegram sender: keeps the alerts that would have been sent."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.texts: list[str] = []

    def submit(self, text: str, kind: str) -> bool:
        self.counts[kind] += 1
        if len(self.texts) < _KEPT_ALERT_TEXTS:
            self.texts.append(text)
        return True


class _CountingSender:
    """Counts what the primary engine submits, then queues it for Telegram."""

    def __init__(self, sender: TelegramSender) -> None:
        self.sender = sender
        self.counts: Counter[str] = Counter()

    def submit(self, text: str, kind: str) -> bool:
        self.counts[kind] += 1
        return self.sender.submit(text, kind)


class OpportunityCollector:
    """Keeps the opportunity events of one engine for the report."""

    def __init__(self) -> None:
        self.opened: list[OpportunityOpened] = []
        self.closed: list[OpportunityClosed] = []

    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        self.opened.append(event)

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        self.closed.append(event)


class SharedEvaluations:
    """``evaluate_pair`` shared by engines that differ only by their threshold.

    The engines evaluate the same pairs at the same replay instant on the same books, and
    an evaluation does not depend on the threshold (it only decides the lifecycle), so the
    first engine computes it and the others reuse it. A result is reused only for the same
    book objects (kept referenced, so their ids stay unique), the same instant and equal
    market, fee and size inputs.

    Every evaluation goes through it, so it also keeps the best net spread of each pair,
    whatever the threshold.
    """

    def __init__(self) -> None:
        self._at_mono_ns: int | None = None
        self._cache: dict[
            tuple[int, int], tuple[OrderBook, OrderBook, tuple[object, ...], Any]
        ] = {}
        self._best: dict[tuple[str, str, str], PairEvaluation] = {}
        self.computed = 0
        self.reused = 0

    def best_by_pair(self) -> dict[OpportunityKey, PairEvaluation]:
        """Evaluation with the highest net spread at the reference size, per pair."""
        return {OpportunityKey(*key): evaluation for key, evaluation in self._best.items()}

    def __call__(
        self,
        *,
        buy_book: OrderBook,
        sell_book: OrderBook,
        buy_spec: MarketSpec,
        sell_spec: MarketSpec,
        buy_fee_rate: Decimal,
        sell_fee_rate: Decimal,
        sizes: SizeSettings,
        now_mono_ns: int,
        now_utc_ns: int,
    ) -> PairEvaluation | Unavailable:
        if now_mono_ns != self._at_mono_ns:
            self._cache.clear()
            self._at_mono_ns = now_mono_ns
        key = (id(buy_book), id(sell_book))
        inputs = (buy_spec, sell_spec, buy_fee_rate, sell_fee_rate, sizes, now_utc_ns)
        cached = self._cache.get(key)
        if (
            cached is not None
            and cached[0] is buy_book
            and cached[1] is sell_book
            and cached[2] == inputs
        ):
            self.reused += 1
            result: PairEvaluation | Unavailable = cached[3]
            return result
        self.computed += 1
        result = evaluate_pair(
            buy_book=buy_book,
            sell_book=sell_book,
            buy_spec=buy_spec,
            sell_spec=sell_spec,
            buy_fee_rate=buy_fee_rate,
            sell_fee_rate=sell_fee_rate,
            sizes=sizes,
            now_mono_ns=now_mono_ns,
            now_utc_ns=now_utc_ns,
        )
        self._cache[key] = (buy_book, sell_book, inputs, result)
        if isinstance(result, PairEvaluation):
            pair = (result.symbol, result.buy_exchange, result.sell_exchange)
            best = self._best.get(pair)
            if best is None or result.net_bps > best.net_bps:
                self._best[pair] = result
        return result


class _Engines:
    """Book listener: every engine evaluates the pairs of a changed book."""

    def __init__(self, engines: Sequence[DetectionEngine]) -> None:
        self._engines = engines

    def on_book_changed(self, exchange: str, symbol: str) -> None:
        for engine in self._engines:
            engine.on_book_changed(exchange, symbol)

    def tick(self) -> None:
        for engine in self._engines:
            engine.tick()


class _Events:
    def __init__(self, storage: StorageWriter | None) -> None:
        self._storage = storage

    def on_connector_event(self, event: ConnectorEvent) -> None:
        if self._storage is not None:
            self._storage.on_connector_event(event)


@dataclass
class ThresholdRun:
    threshold_bps: Decimal
    collector: OpportunityCollector
    alerts: Counter[str]  # alert kind -> messages that would have been (or were) sent


@dataclass
class BacktestResult:
    recording: Path
    header: Header
    config: AppConfig  # as replayed (recorded exchanges and symbols, recorded depth)
    runs: list[ThresholdRun]
    stats: ReplayStats
    feeds: dict[str, FeedStats]
    books: dict[tuple[str, str], BookCheck]
    replay_events: Counter[tuple[str, str, str]]
    telegram_sent: int | None = None  # with ReplayOptions.telegram
    # Highest net spread at the reference size of every pair evaluated, any threshold.
    best_spreads: dict[OpportunityKey, PairEvaluation] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def replay_config(
    config: AppConfig, header: Header, exchanges: Sequence[str], symbols: Sequence[str]
) -> AppConfig:
    """``config`` restricted to what was recorded (and asked for), at the recorded depth.

    Exchanges that can no longer be enabled (``EXCLUDED_EXCHANGES``) are left out of older
    recordings, unless asked for explicitly (then the configuration refuses them). So are
    exchanges whose connection token the recording does not hold (``Header.can_replay``:
    KuCoin in a format 1 recording); asked for explicitly, they are refused.
    """
    unknown_exchanges = sorted(set(exchanges) - set(header.exchanges))
    unknown_symbols = sorted(set(symbols) - set(header.symbols))
    if unknown_exchanges or unknown_symbols:
        raise RecordingError(
            "not in the recording: "
            + ", ".join(unknown_exchanges + unknown_symbols)
            + f" (recorded: {', '.join(header.exchanges)}; {', '.join(header.symbols)})"
        )
    if exchanges:
        chosen_exchanges = [x for x in header.exchanges if x in exchanges]
    else:
        excluded = {exchange.value for exchange in EXCLUDED_EXCHANGES}
        chosen_exchanges = [x for x in header.exchanges if x not in excluded]
        if skipped := [x for x in header.exchanges if x in excluded]:
            _log.warning("replay_exchanges_excluded", exchanges=skipped)
    if no_token := [x for x in chosen_exchanges if not header.can_replay(x)]:
        chosen_exchanges = [x for x in chosen_exchanges if x not in no_token]
        if exchanges or not chosen_exchanges:
            raise RecordingError(
                f"cannot replay {', '.join(no_token)} from this recording: format "
                f"{header.format} does not hold the connection token (recorded from format "
                f"{TOKEN_FORMAT} on)"
            )
        _log.warning("replay_exchanges_without_token", exchanges=no_token, format=header.format)
    chosen_symbols = [s for s in header.symbols if not symbols or s in symbols]
    assets = [symbol.partition("/")[0] for symbol in chosen_symbols]
    data: dict[str, Any] = config.model_dump()
    # The recording decides the exchanges, whichever server recorded them (D29). The assets
    # an exchange skips (D31) were not recorded there: they stay skipped in the replay.
    data["exchanges"] = {
        exchange: {"enabled": True, "skip_assets": _skipped(config, exchange, assets)}
        for exchange in chosen_exchanges
    }
    data["servers"], data["server"] = {}, None
    # A replay detects only: the execution link of phase 2 (D37) plays no part in it.
    data["execution"] = None
    data["assets"] = assets
    data["detection"]["order_book_depth"] = header.depth
    try:
        return AppConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"cannot replay this recording with the configuration: {exc}") from exc


def _skipped(config: AppConfig, exchange: str, assets: Sequence[str]) -> list[str]:
    settings = config.exchanges.get(ExchangeId(exchange))
    return [a for a in settings.skip_assets if a in assets] if settings is not None else []


class Backtest:
    def __init__(
        self,
        config: AppConfig,
        fees: FeeProvider,
        recording: Path,
        options: ReplayOptions | None = None,
    ) -> None:
        self._options = options or ReplayOptions()
        self.recording = recording
        self.header = read_header(recording)
        self.config = replay_config(
            config, self.header, self._options.exchanges, self._options.symbols
        )
        self._fees = fees
        if self.config.detection.order_book_depth != config.detection.order_book_depth:
            _log.warning(
                "replay_depth_differs",
                recorded=self.header.depth,
                configured=config.detection.order_book_depth,
            )

    async def run(self) -> BacktestResult:
        options, config = self._options, self.config
        clock = ReplayClock(self.header.start_mono_ns, self.header.start_utc_ns)
        store = BookStore(
            clock,
            FreshnessPolicy(
                max_age_ms=config.detection.max_book_age_ms,
                max_quiet_age_ms=config.connectors.book_silence_timeout_s * 1000,
                max_lag_ms=config.detection.max_exchange_lag_ms,
            ),
        )
        metrics = Metrics()
        markets = MarketRegistry()
        telegram = config.alerts.telegram

        storage: StorageWriter | None = None
        if options.database is not None:
            storage = StorageWriter(
                options.database,
                clock=clock,
                retention_days=config.storage.spread_samples_retention_days,
                max_buffered_samples=config.storage.max_buffered_spread_samples,
                max_buffered_records=config.storage.max_buffered_records,
            )
        sender: TelegramSender | None = None
        if options.telegram is not None:
            sender = TelegramSender(
                PrefixedTelegram(options.telegram, REPLAY_PREFIX),
                clock=clock,
                max_per_minute=telegram.max_messages_per_minute,
                queue_max_size=telegram.queue_max_size,
                max_message_age_s=telegram.max_message_age_s,
            )

        thresholds = options.thresholds_bps or (config.detection.min_net_profit_bps,)
        runs: list[ThresholdRun] = []
        engines: list[DetectionEngine] = []
        exchanges = [exchange.value for exchange in config.enabled_exchanges]
        shared = SharedEvaluations()
        for index, threshold in enumerate(thresholds):
            collector = OpportunityCollector()
            queue: AlertLog | _CountingSender
            queue = _CountingSender(sender) if index == 0 and sender is not None else AlertLog()
            sinks: list[OpportunitySink] = [
                OpportunityAlerts(queue, telegram, clock),
                collector,
            ]
            if index == 0 and storage is not None:
                sinks.append(storage)
            engines.append(
                DetectionEngine(
                    store=store,
                    markets=markets,
                    fees=self._fees,
                    settings=config.detection.model_copy(update={"min_net_profit_bps": threshold}),
                    exchanges=exchanges,
                    symbols=config.symbols,
                    clock=clock,
                    sink=FanOutSink(sinks),
                    metrics=metrics if index == 0 else None,
                    evaluate=shared,
                )
            )
            runs.append(ThresholdRun(threshold, collector, queue.counts))

        listener = _Engines(engines)
        dispatcher = MarketDataDispatcher(
            store, metrics, markets, listener=listener, events=_Events(storage)
        )
        verifier = BookVerifier()
        player = Player(
            self.header,
            clock,
            exchanges=exchanges,
            verifier=verifier if options.verify_books else None,
            tick=listener.tick,
            speed=options.speed,
        )
        sink = VerifyingSink(dispatcher, verifier)
        connectors = build_connectors(
            config,
            sink,
            clock,
            extra_mixins=(ReplayMixin,),
            wrap_factory=lambda exchange, factory: player.feed(exchange).wrap_factory(factory),
            sleep=lambda exchange: player.feed(exchange).sleep,
        )
        for connector in connectors:
            for symbol in connector.symbols:
                store.register(connector.exchange, symbol)
                verifier.register(connector.exchange, symbol)

        tasks: list[asyncio.Task[None]] = []
        if sender is not None:
            tasks.append(asyncio.create_task(sender.run(), name="replay-telegram"))
        if storage is not None:
            tasks.append(asyncio.create_task(storage.run(), name="replay-storage"))
        _log.info(
            "replay_started",
            recording=str(self.recording),
            exchanges=exchanges,
            symbols=config.symbols,
            thresholds_bps=[str(t) for t in thresholds],
            speed=options.speed,
        )
        try:
            for connector in connectors:
                await connector.start()
            await settle()
            stats = await player.run(iter_records(self.recording))
        finally:
            for engine in engines:
                engine.shutdown()  # opportunities still open end with the recording
            await asyncio.gather(*(c.stop() for c in connectors), return_exceptions=True)
            flushes = []
            if sender is not None:
                flushes.append(sender.flush(FLUSH_TIMEOUT_S))
            if storage is not None:
                flushes.append(storage.flush(FLUSH_TIMEOUT_S))
            await asyncio.gather(*flushes)
            if sender is not None:
                sender.abandon()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if storage is not None:
                await storage.close()
        _log.info(
            "replay_finished",
            records=stats.records,
            replayed_s=round(stats.replayed_seconds, 1),
            real_s=round(stats.real_seconds, 1),
        )
        return BacktestResult(
            recording=self.recording,
            header=self.header,
            config=config,
            runs=runs,
            stats=stats,
            feeds={exchange: feed.stats for exchange, feed in player.feeds.items()},
            books=dict(verifier.books) if options.verify_books else {},
            replay_events=sink.events,
            telegram_sent=sender.state()["sent"] if sender is not None else None,
            best_spreads=shared.best_by_pair(),
        )
