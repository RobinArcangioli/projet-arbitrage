#!/usr/bin/env python3
"""Measure the detection engine's time per book update (target: < 1 ms on average).

Usage: uv run python scripts/engine_benchmark.py [--updates N] [--levels L]
       (or: make bench, make vps-bench to run it on the server).

The enabled exchanges of the shipped configuration (six), BTC/ETH/SOL against USDC, books
of ``--levels`` levels per side (the shipped ``order_book_depth`` is 20) and the shipped
detection settings. Each update replaces one random book and calls
``DetectionEngine.on_book_changed``, which evaluates the 10 ordered pairs involving it.
The time per update does not depend on the number of assets: only the pairs of the
updated book are evaluated. Two scenarios:

* ``aligned``: every exchange quotes within 1 bps of the others, as usual: no pair is
  profitable after fees, so the walk for the maximum size stops at the first level;
* ``dislocated``: one exchange is 60 bps above the others, so 5 pairs per symbol are
  profitable and the maximum size walks deep into the books (the costly case).

Books are built before timing; the time measured is the engine's own, as exposed by
``arb_engine_update_seconds``.
"""

from __future__ import annotations

import argparse
import random
import statistics
import time
from decimal import Decimal
from pathlib import Path

from arbitrage.clock import SystemClock
from arbitrage.config import load_config
from arbitrage.engine.detector import DetectionEngine
from arbitrage.engine.types import OpportunityClosed, OpportunityOpened
from arbitrage.fees import FeeSchedule
from arbitrage.market_registry import MarketRegistry
from arbitrage.models import BookLevel, MarketSpec, OrderBook, PrecisionMode
from arbitrage.orderbook.store import BookStore, FreshnessPolicy

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "config.yaml"
FEES = ROOT / "config" / "fees.yaml"
# symbol: (mid price, price tick, amount step), close to the real markets.
MARKETS = {
    "BTC/USDC": (Decimal(90_000), Decimal("0.01"), Decimal("0.00001")),
    "ETH/USDC": (Decimal(3_000), Decimal("0.01"), Decimal("0.0001")),
    "SOL/USDC": (Decimal(140), Decimal("0.01"), Decimal("0.001")),
}
LEVEL_NOTIONAL_USDC = Decimal(2_500)  # per level: 5000 USDC takes 2 levels, 50000 takes 20


class NullSink:
    def on_opportunity_opened(self, event: OpportunityOpened) -> None:
        return None

    def on_opportunity_closed(self, event: OpportunityClosed) -> None:
        return None


def make_book(
    rng: random.Random, exchange: str, symbol: str, offset_bps: float, levels: int, now: int
) -> OrderBook:
    mid, tick, step = MARKETS[symbol]
    mid = mid * (1 + Decimal(offset_bps + rng.uniform(-1, 1)) / 10_000)
    amount = (LEVEL_NOTIONAL_USDC / mid).quantize(step)
    half_spread = max(tick, (mid / 20_000).quantize(tick))  # 0.5 bps
    bid0, ask0 = (mid - half_spread).quantize(tick), (mid + half_spread).quantize(tick)
    return OrderBook(
        exchange=exchange,
        symbol=symbol,
        bids=tuple(BookLevel(bid0 - i * tick * 10, amount) for i in range(levels)),
        asks=tuple(BookLevel(ask0 + i * tick * 10, amount) for i in range(levels)),
        received_mono_ns=now,
        received_utc_ns=now,
        exchange_ts_ms=None,
        sequence=None,
    )


def run(scenario: str, updates: int, levels: int, seed: int) -> list[int]:
    config = load_config(CONFIG)
    clock = SystemClock()
    store = BookStore(
        clock,
        FreshnessPolicy(max_age_ms=3_600_000, max_quiet_age_ms=3_600_000, max_lag_ms=3_600_000),
    )
    exchanges = [e.value for e in config.enabled_exchanges]
    symbols = list(MARKETS)
    markets = MarketRegistry()
    markets.update(
        MarketSpec(
            exchange=exchange,
            symbol=symbol,
            market_id=symbol.replace("/", ""),
            precision_mode=PrecisionMode.TICK_SIZE,
            price_precision=tick,
            amount_precision=step,
            min_amount=step,
            min_cost_usdc=Decimal(5),
        )
        for exchange in exchanges
        for symbol, (_, tick, step) in MARKETS.items()
    )
    engine = DetectionEngine(
        store=store,
        markets=markets,
        fees=FeeSchedule.load(FEES),
        settings=config.detection,
        exchanges=exchanges,
        symbols=symbols,
        clock=clock,
        sink=NullSink(),
    )
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security

    def offset(exchange: str) -> float:
        return 60.0 if scenario == "dislocated" and exchange == exchanges[0] else 0.0

    now = clock.monotonic_ns()
    for exchange in exchanges:
        for symbol in symbols:
            store.apply(make_book(rng, exchange, symbol, offset(exchange), levels, now))
    plan = []
    for _ in range(updates):
        exchange, symbol = rng.choice(exchanges), rng.choice(symbols)
        plan.append(make_book(rng, exchange, symbol, offset(exchange), levels, now))

    timings = []
    for book in plan:
        store.apply(book)
        started = time.perf_counter_ns()
        engine.on_book_changed(book.exchange, book.symbol)
        timings.append(time.perf_counter_ns() - started)
    return timings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--updates", type=int, default=20_000)
    parser.add_argument("--levels", type=int, default=20)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    exchanges = len(load_config(CONFIG).enabled_exchanges)
    print(
        f"{args.updates} updates, {exchanges} exchanges x {len(MARKETS)} symbols,"
        f" {args.levels} levels per side"
    )
    print(f"{'scenario':<12}{'mean':>10}{'p50':>10}{'p99':>10}{'max':>10}   (microseconds)")
    for scenario in ("aligned", "dislocated"):
        run(scenario, 500, args.levels, args.seed)  # warm-up
        timings = run(scenario, args.updates, args.levels, args.seed)
        q = statistics.quantiles(timings, n=100)
        print(
            f"{scenario:<12}{statistics.fmean(timings) / 1e3:>10.1f}{q[49] / 1e3:>10.1f}"
            f"{q[98] / 1e3:>10.1f}{max(timings) / 1e3:>10.1f}"
        )


if __name__ == "__main__":
    main()
