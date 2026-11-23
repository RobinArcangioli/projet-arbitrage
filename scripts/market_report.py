#!/usr/bin/env python3
"""Summarise the engine's Prometheus metrics per exchange: latency, book update intervals,
reconnections and resynchronisations.

Usage: curl -s http://127.0.0.1:8100/metrics | python3 scripts/market_report.py
       (or: make vps-report). Standard library only.

Percentiles are interpolated within histogram buckets, so they are approximate.
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict

_SAMPLE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})? (?P<value>\S+)"
)
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
QUIET_AFTER_S = 1.5  # detection.max_book_age_ms in the shipped configuration


def parse(text: str) -> list[tuple[str, dict[str, str], float]]:
    samples = []
    for line in text.splitlines():
        match = _SAMPLE.match(line)
        if match is None or line.startswith("#"):
            continue
        labels = dict(_LABEL.findall(match.group("labels") or ""))
        samples.append((match.group("name"), labels, float(match.group("value"))))
    return samples


def quantile(buckets: list[tuple[float, float]], q: float) -> float | None:
    """``buckets``: sorted (upper bound, cumulative count) including +Inf."""
    total = buckets[-1][1] if buckets else 0
    if total == 0:
        return None
    rank = q * total
    lower_bound, lower_count = 0.0, 0.0
    for bound, count in buckets:
        if count >= rank:
            if bound == float("inf"):
                return lower_bound
            share = (rank - lower_count) / (count - lower_count) if count > lower_count else 1
            return lower_bound + (bound - lower_bound) * share
        lower_bound, lower_count = bound, count
    return None


def longest_bucket(buckets: list[tuple[float, float]]) -> str:
    """Upper bound of the bucket holding the longest observation, e.g. "<=30s"."""
    total = buckets[-1][1] if buckets else 0
    if total == 0:
        return "-"
    finite = [bound for bound, _ in buckets if bound != float("inf")]
    for bound, count in buckets:
        if count >= total:
            return f">{finite[-1]:g}s" if bound == float("inf") else f"<={bound:g}s"
    return "-"


def histograms(samples, name: str, keys: tuple[str, ...]):
    result: dict[tuple[str, ...], list[tuple[float, float]]] = defaultdict(list)
    for sample_name, labels, value in samples:
        if sample_name == f"{name}_bucket":
            result[tuple(labels.get(k, "") for k in keys)].append((float(labels["le"]), value))
    return {key: sorted(b) for key, b in result.items()}


def counter(samples, name: str, key: str) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for sample_name, labels, value in samples:
        if sample_name == name:
            totals[labels.get(key, "")] += value
    return totals


def fmt_ms(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds * 1000:.0f} ms"


def main() -> int:
    samples = parse(sys.stdin.read())
    if not samples:
        print("no metrics on stdin", file=sys.stderr)
        return 1
    latency = histograms(samples, "arb_exchange_latency_seconds", ("exchange",))
    intervals = histograms(samples, "arb_book_update_interval_seconds", ("exchange", "symbol"))
    messages = counter(samples, "arb_ws_messages_total", "exchange")
    reconnects = counter(samples, "arb_connector_reconnects_total", "exchange")
    resyncs = counter(samples, "arb_book_resyncs_total", "exchange")
    negative = counter(samples, "arb_exchange_negative_latency_total", "exchange")
    exchanges = sorted(set(messages) | {k[0] for k in latency} | {k[0] for k in intervals})

    print("Exchange event time -> local receipt (approximate percentiles)")
    print(
        f"  {'exchange':<10} {'p50':>8} {'p95':>8} {'p99':>8} {'samples':>9} {'neg':>5}"
        f" {'frames':>9} {'reconn':>7} {'resyncs':>8}"
    )
    for ex in exchanges:
        b = latency.get((ex,), [])
        n = int(b[-1][1]) if b else 0
        print(
            f"  {ex:<10} {fmt_ms(quantile(b, 0.5)):>8} {fmt_ms(quantile(b, 0.95)):>8}"
            f" {fmt_ms(quantile(b, 0.99)):>8} {n:>9} {int(negative.get(ex, 0)):>5}"
            f" {int(messages.get(ex, 0)):>9} {int(reconnects.get(ex, 0)):>7}"
            f" {int(resyncs.get(ex, 0)):>8}"
        )
    print()
    print(
        f"Time between two updates of a book; 'quiet' = share of intervals > {QUIET_AFTER_S} s"
        " (book kept only while its connection is alive), 'max' = longest interval bucket"
    )
    print(
        f"  {'exchange':<10} {'symbol':<10} {'p50':>8} {'p95':>8} {'quiet':>7} {'max':>7}"
        f" {'updates':>9}"
    )
    for (ex, symbol), b in sorted(intervals.items()):
        total = b[-1][1] if b else 0
        updated = next((c for le, c in b if le >= QUIET_AFTER_S), total)
        quiet = (total - updated) / total if total else 0
        print(
            f"  {ex:<10} {symbol:<10} {fmt_ms(quantile(b, 0.5)):>8} {fmt_ms(quantile(b, 0.95)):>8}"
            f" {quiet:>6.1%} {longest_bucket(b):>7} {int(total):>9}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
