#!/usr/bin/env python3
"""Report on a live run of the engine over a time window (milestone 6, specification §13).

Per exchange: time connected, reconnections, WebSocket message rate, exchange-to-server
latency, book update rate, validity, age and resynchronisations. Also the detection engine
time per update, the opportunities, the best net spread per pair, connector events, warnings
and rate-limit messages in the engine logs, storage and Telegram counts.

Sources, read on the Docker host from the project directory (standard library only):
- Prometheus (the engine is scraped every 5 s): rates, latencies, book state, counters;
- PostgreSQL (`docker compose exec postgres psql`): opportunities, net spread samples and
  connector events;
- the engine logs (`docker compose logs engine`): warnings, errors, rate limits.

Usage:
    make vps-run-report START=2026-11-25T17:41:38Z [END=2026-11-26T05:41:38Z]
    make vps-run-report START=12h                  (the last 12 hours)
    python3 scripts/run_report.py --start ... [--end ...] [--docker-prefix sudo]

Counters are summed from their raw samples. A labelled series created during the window
(e.g. the first opportunity of a pair) therefore counts in full, which `increase()` would
miss. Engine restarts, seen as resets of a counter the engine always exposes, are reported;
every series counts from 0 again after one, even one already past its old value by its
first scrape. Percentiles of histograms are interpolated within buckets (approximate).

API references:
- Prometheus instant queries (GET /api/v1/query with `time`; a range vector selector
  returns the raw samples, result type "matrix"):
  https://prometheus.io/docs/prometheus/latest/querying/api/#instant-queries
- increase(), histogram_quantile(), *_over_time():
  https://prometheus.io/docs/prometheus/latest/querying/functions/
- psql --csv, -v NAME=VALUE and :'NAME' interpolation:
  https://www.postgresql.org/docs/16/app-psql.html
- docker compose logs --since/--until/--no-log-prefix:
  https://docs.docker.com/reference/cli/docker/compose/logs/
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

Labels = tuple[tuple[str, str], ...]
Row = dict[str, str]

SCRAPE_INTERVAL_S = 5  # monitoring/prometheus.yml
TIMEOUT_S = 120
# Last value of a counter before the window: looked for this far back.
BASELINE_LOOKBACK = "10m"
# Rate limits and bans as ccxt and the exchanges word them: HTTP status and reason (429 Too
# Many Requests, 418 I'm a teapot), ccxt RateLimitExceeded and DDoSProtection, OKX "Rate
# limit reached", Bitfinex ERR_RATE_LIMIT, Bybit "Too many visits".
RATE_LIMIT = re.compile(
    r"(?i)\b(429|418) [a-z]|rate.?limit|too.many.(requests|visits)|ddos|\bbanned\b"
)
DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd])$")
UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400}
IGNORED_LABELS = {"__name__", "job", "instance"}
# Created with the engine's metrics and incremented on every book update: it resets to 0
# exactly when the engine restarts.
RESTART_COUNTER = "arb_engine_update_seconds_count"
NUMBER = re.compile(r"^[-+]?(\d[\d,]*(\.\d+)?|\.\d+)( ?(%|ms|µs|s|/s|bps))?$")


# -- time window ----------------------------------------------------------------------


def parse_moment(text: str, reference: datetime) -> datetime:
    """An ISO 8601 time with a zone, `now` (the reference), or a duration before it (12h)."""
    text = text.strip()
    if text == "now":
        return reference
    match = DURATION.match(text)
    if match:
        return reference - timedelta(seconds=float(match[1]) * UNIT_S[match[2]])
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"not a time: {text!r} (e.g. 2026-11-25T17:41:38Z, now, 12h)") from None
    if moment.tzinfo is None:
        raise ValueError(f"{text!r} has no time zone: add Z for UTC")
    return moment.astimezone(UTC)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    @classmethod
    def parse(cls, start: str, end: str, now: datetime) -> Window:
        end_at = parse_moment(end, now).replace(microsecond=0)
        start_at = parse_moment(start, end_at).replace(microsecond=0)
        if end_at <= start_at:
            raise ValueError(f"the window is empty: {iso(start_at)} -> {iso(end_at)}")
        return cls(start_at, end_at)

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    @property
    def range(self) -> str:
        """PromQL range covering (start, end] when evaluated at `end`."""
        return f"[{self.seconds}s]"


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- counters -------------------------------------------------------------------------


def counter_increase(
    points: Sequence[tuple[float, float]],
    baseline: float | None,
    restarts: Sequence[float] = (),
) -> tuple[float, list[int]]:
    """Increase of a counter over its raw (time, value) samples, and the indexes of resets.

    `baseline` is the series' last value before the window, None if it did not exist then:
    a series created during the window started from 0. A sample is a reset (the process
    started again from 0, so its whole value counts) when it is lower than the previous one,
    or when an engine restart time falls after the previous sample and up to this one: that
    catches the series a restart recreates, which may already be past their old value.
    """
    total, resets = 0.0, []
    previous, previous_at = (0.0 if baseline is None else baseline), -math.inf
    for index, (at, value) in enumerate(points):
        restarted = any(previous_at < restart <= at for restart in restarts)
        if value >= previous and not restarted:
            total += value - previous
        else:
            total += value
            resets.append(index)
        previous, previous_at = value, at
    return total, resets


def labels_key(metric: dict[str, str]) -> Labels:
    return tuple(sorted((k, v) for k, v in metric.items() if k not in IGNORED_LABELS))


def group(values: dict[Labels, float], *keys: str) -> dict[tuple[str, ...], float]:
    """Sum of the values per combination of the given labels."""
    sums: dict[tuple[str, ...], float] = defaultdict(float)
    for labels, value in values.items():
        named = dict(labels)
        sums[tuple(named.get(key, "") for key in keys)] += value
    return dict(sums)


def number(text: str) -> float | None:
    """A Prometheus sample value; None for NaN and infinities (no data)."""
    value = float(text)
    return value if math.isfinite(value) else None


# -- formatting -----------------------------------------------------------------------


def fmt_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} s"
    whole = round(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def fmt_ms(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds * 1000:.0f} ms"


def fmt_us(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds * 1e6:.0f} µs"


def fmt_pct(share: float | None, digits: int = 2) -> str:
    return "-" if share is None else f"{share * 100:.{digits}f} %"


def fmt_count(value: float | None) -> str:
    return "-" if value is None else f"{round(value):,}"


def fmt_rate(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}/s"


def fmt_bps(text: str) -> str:
    return "-" if text == "" else f"{float(text):+.2f}"


def fmt_time(text: str) -> str:
    """A PostgreSQL timestamptz (psql output) as MM-DD HH:MM:SS UTC."""
    if not text:
        return "-"
    return datetime.fromisoformat(text).astimezone(UTC).strftime("%m-%d %H:%M:%S")


def table(headers: Sequence[str], rows: Iterable[Sequence[str]], indent: str = "  ") -> str:
    """Aligned columns; cells that look like numbers are right-aligned."""
    body = [list(row) for row in rows]
    if not body:
        return f"{indent}(none)"
    widths = [max(len(str(cell)) for cell in column) for column in zip(headers, *body, strict=True)]
    numeric = [
        all(NUMBER.match(row[i]) or row[i] == "-" for row in body) for i in range(len(headers))
    ]

    def line(cells: Sequence[str]) -> str:
        parts = [
            cell.rjust(width) if right else cell.ljust(width)
            for cell, width, right in zip(cells, widths, numeric, strict=True)
        ]
        return (indent + "  ".join(parts)).rstrip()

    return "\n".join([line(headers), *(line(row) for row in body)])


def section(title: str) -> None:
    print(f"\n== {title}")


# -- Prometheus -----------------------------------------------------------------------


class Prometheus:
    def __init__(self, base_url: str, window: Window) -> None:
        if urllib.parse.urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError(f"unsupported URL {base_url!r}")
        self.base_url = base_url.rstrip("/")
        self.window = window
        self._restarts: tuple[bool, list[float]] | None = None

    def _query(self, expr: str, at: datetime) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({"query": expr, "time": f"{at.timestamp():.3f}"})
        url = f"{self.base_url}/api/v1/query?{query}"
        try:
            with urllib.request.urlopen(url, timeout=TIMEOUT_S) as response:  # noqa: S310
                body = json.loads(response.read())
        except urllib.error.HTTPError as error:
            body = json.loads(error.read() or b"{}")
        except (urllib.error.URLError, TimeoutError) as error:
            raise RuntimeError(f"Prometheus unreachable: {error}") from None
        if body.get("status") != "success":
            raise RuntimeError(f"Prometheus: {expr}: {body.get('error', body)}")
        result: list[dict[str, Any]] = body["data"]["result"]
        return result

    def vector(self, expr: str, at: datetime | None = None) -> dict[Labels, float | None]:
        """An instant vector, evaluated at the end of the window by default."""
        results = self._query(expr, at or self.window.end)
        return {labels_key(r["metric"]): number(r["value"][1]) for r in results}

    def scalar(self, expr: str) -> float | None:
        values = list(self.vector(expr).values())
        return values[0] if values else None

    def by(self, expr: str, *keys: str) -> dict[tuple[str, ...], float | None]:
        return {
            tuple(dict(labels).get(key, "") for key in keys): value
            for labels, value in self.vector(expr).items()
        }

    def samples(self, metric: str) -> dict[Labels, list[tuple[float, float]]]:
        """Raw samples of every series of `metric` in the window."""
        results = self._query(f"{metric}{self.window.range}", self.window.end)
        return {
            labels_key(r["metric"]): [(float(t), float(v)) for t, v in r["values"]] for r in results
        }

    def baseline(self, metric: str) -> dict[Labels, float | None]:
        return self.vector(f"last_over_time({metric}[{BASELINE_LOOKBACK}])", self.window.start)

    def restarts(self) -> tuple[bool, list[float]]:
        """Whether the engine (re)started just before its first sample of the window, and the
        times of its restarts inside the window (first sample after each one)."""
        at_start, times = self._engine_resets()
        return at_start, times[1:] if at_start else times

    def _engine_resets(self) -> tuple[bool, list[float]]:
        """Resets of a counter the engine always exposes: (one at the first sample, times)."""
        if self._restarts is None:
            base = self.baseline(RESTART_COUNTER)
            times: list[float] = []
            at_start = False
            for labels, points in self.samples(RESTART_COUNTER).items():
                for index in counter_increase(points, base.get(labels))[1]:
                    at_start = at_start or index == 0
                    times.append(points[index][0])
            self._restarts = (at_start, sorted(times))
        return self._restarts

    def counter(self, metric: str) -> dict[Labels, float]:
        """Increase of each series of a counter over the window (see counter_increase)."""
        restart_times = self._engine_resets()[1]
        base = self.baseline(metric)
        return {
            labels: counter_increase(points, base.get(labels), restart_times)[0]
            for labels, points in self.samples(metric).items()
        }

    def counter_by(self, metric: str, *keys: str) -> dict[tuple[str, ...], float]:
        return group(self.counter(metric), *keys)

    def quantiles(
        self, histogram: str, qs: Sequence[float], *keys: str
    ) -> dict[float, dict[tuple[str, ...], float | None]]:
        by = ", ".join(("le", *keys))
        return {
            q: self.by(
                f"histogram_quantile({q}, sum by ({by}) "
                f"(increase({histogram}_bucket{self.window.range})))",
                *keys,
            )
            for q in qs
        }

    def mean(self, histogram: str, *keys: str) -> dict[tuple[str, ...], float | None]:
        by = ", ".join(keys)
        r = self.window.range
        return self.by(
            f"sum by ({by}) (increase({histogram}_sum{r}))"
            f" / sum by ({by}) (increase({histogram}_count{r}))",
            *keys,
        )


# -- PostgreSQL and logs (docker compose on this host) ---------------------------------


class Host:
    def __init__(self, docker_prefix: Sequence[str], window: Window, threshold: float) -> None:
        self.prefix = list(docker_prefix)
        self.window = window
        self.threshold = threshold

    def _run(self, args: Sequence[str], stdin: str = "") -> str:
        command = [*self.prefix, "docker", "compose", *args]
        done = subprocess.run(  # noqa: S603 (fixed command, no shell)
            command, input=stdin, capture_output=True, text=True, timeout=900, check=False
        )
        if done.returncode != 0:
            raise RuntimeError(f"{shlex.join(command[:6])}...: {done.stderr.strip()[:500]}")
        return done.stdout

    def sql(self, query: str) -> list[Row]:
        """Rows of one query; :'start', :'end' and :threshold are the window's values."""
        variables = {
            "start": iso(self.window.start),
            "end": iso(self.window.end),
            "threshold": repr(self.threshold),
        }
        args = ["exec", "-T", "postgres", "psql", "-U", "arbitrage", "-d", "arbitrage"]
        args += ["-X", "-q", "--csv", "-v", "ON_ERROR_STOP=1"]
        for name, value in variables.items():
            args += ["-v", f"{name}={value}"]
        return list(csv.DictReader(io.StringIO(self._run([*args, "-f", "-"], query))))

    def engine_logs(self) -> list[str]:
        since, until = iso(self.window.start), iso(self.window.end)
        args = ["logs", "--no-color", "--no-log-prefix", "--since", since, "--until", until]
        return self._run([*args, "engine"]).splitlines()


# -- log analysis (pure) --------------------------------------------------------------


@dataclass
class LogSummary:
    lines: int
    first: str | None
    last: str | None
    levels: Counter[str]
    warnings: Counter[tuple[str, str, str, str]]  # (level, event, exchange, reason)
    rate_limits: Counter[str]  # per exchange
    rate_limit_examples: list[str]
    unparsed: int


def summarize_logs(lines: Iterable[str], examples: int = 5) -> LogSummary:
    summary = LogSummary(0, None, None, Counter(), Counter(), Counter(), [], 0)
    for line in lines:
        if not line.strip():
            continue
        summary.lines += 1
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        if not isinstance(entry, dict):
            summary.unparsed += 1
            entry = {"level": "?", "event": line[:80]}
        stamp = entry.get("timestamp")
        if isinstance(stamp, str):
            summary.first = summary.first or stamp
            summary.last = stamp
        level = str(entry.get("level", "?"))
        summary.levels[level] += 1
        exchange = str(entry.get("exchange") or "")
        if level in ("warning", "error", "critical", "?"):
            key = (level, str(entry.get("event", "")), exchange, str(entry.get("reason") or ""))
            summary.warnings[key] += 1
        if RATE_LIMIT.search(line):
            summary.rate_limits[exchange or "-"] += 1
            if len(summary.rate_limit_examples) < examples:
                summary.rate_limit_examples.append(line[:300])
    return summary


# -- SQL ------------------------------------------------------------------------------

OPPORTUNITIES_PER_PAIR = """
SELECT symbol, buy_exchange, sell_exchange, count(*) AS opportunities,
       min(threshold_bps) AS threshold_bps, max(max_net_bps) AS max_net_bps,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS median_ms,
       max(duration_ms) AS max_ms,
       sum(net_profit_usdc_at_max) AS profit_at_reference_usdc,
       string_agg(DISTINCT close_reason, ' ') AS close_reasons
FROM opportunities
WHERE started_at >= :'start' AND started_at < :'end'
GROUP BY symbol, buy_exchange, sell_exchange
ORDER BY count(*) DESC, max(max_net_bps) DESC;
"""

TOP_OPPORTUNITIES = """
SELECT id, symbol, buy_exchange, sell_exchange, threshold_bps, max_net_bps, started_at,
       duration_ms, close_reason, net_profit_usdc_at_max, max_profitable_size,
       max_profit_usdc, max_size_limited_by, buy_book_age_ms_at_max, sell_book_age_ms_at_max
FROM opportunities
WHERE started_at >= :'start' AND started_at < :'end'
ORDER BY max_net_bps DESC, started_at
LIMIT 20;
"""

# Two scans of the window (aggregates, then the time of each pair's maximum); the CTE is
# inlined in both rather than materialised (millions of rows over 12 hours).
SPREADS_PER_PAIR = """
WITH window_samples AS NOT MATERIALIZED (
    SELECT pair_id, sampled_at, net_bps FROM spread_samples
    WHERE sampled_at >= :'start' AND sampled_at < :'end'
), per_pair AS (
    SELECT pair_id, count(*) AS samples, count(net_bps) AS evaluable,
           avg(net_bps) AS avg_bps, max(net_bps) AS max_bps,
           count(*) FILTER (WHERE net_bps >= 0) AS positive,
           count(*) FILTER (WHERE net_bps >= :threshold) AS above
    FROM window_samples GROUP BY pair_id
), peaks AS (
    SELECT w.pair_id, min(w.sampled_at) AS max_at
    FROM window_samples w
    JOIN per_pair p ON p.pair_id = w.pair_id AND w.net_bps = p.max_bps
    GROUP BY w.pair_id
)
SELECT s.symbol, s.buy_exchange, s.sell_exchange, p.samples, p.evaluable,
       round(p.avg_bps, 2) AS avg_bps, p.max_bps, k.max_at, p.positive, p.above
FROM per_pair p
JOIN spread_pairs s ON s.id = p.pair_id
LEFT JOIN peaks k ON k.pair_id = p.pair_id
ORDER BY p.max_bps DESC NULLS LAST, s.symbol, s.buy_exchange, s.sell_exchange;
"""

CONNECTOR_EVENTS = """
SELECT exchange, kind, coalesce(reason, '') AS reason, count(*) AS events,
       count(DISTINCT symbol) AS symbols, min(occurred_at) AS first_at,
       max(occurred_at) AS last_at
FROM connector_events
WHERE occurred_at >= :'start' AND occurred_at < :'end'
GROUP BY exchange, kind, coalesce(reason, '')
ORDER BY exchange, kind, reason;
"""

CONNECTOR_EVENT_DETAILS = """
SELECT exchange, kind, coalesce(reason, '') AS reason,
       left(regexp_replace(coalesce(detail, ''), '\\s+', ' ', 'g'), 160) AS detail,
       count(*) AS events
FROM connector_events
WHERE occurred_at >= :'start' AND occurred_at < :'end' AND kind <> 'connected'
GROUP BY 1, 2, 3, 4
ORDER BY events DESC, exchange
LIMIT 15;
"""

DATABASE_SIZES = """
SELECT 'spread_samples (all partitions)' AS relation,
       pg_size_pretty(sum(pg_total_relation_size(i.inhrelid))) AS size
FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent
WHERE p.relname = 'spread_samples'
UNION ALL
SELECT 'opportunities', pg_size_pretty(pg_total_relation_size('opportunities'))
UNION ALL
SELECT 'connector_events', pg_size_pretty(pg_total_relation_size('connector_events'))
UNION ALL
SELECT 'database', pg_size_pretty(pg_database_size(current_database()));
"""


# -- report sections ------------------------------------------------------------------


def pair_name(row: Row) -> str:
    return f"{row['symbol'].split('/')[0]} {row['buy_exchange']}→{row['sell_exchange']}"


def share(part: float | None, whole: float | None) -> float | None:
    if part is None or not whole:
        return None
    return part / whole


def report_overview(prom: Prometheus, window: Window) -> None:
    print(f"Run report: {iso(window.start)} -> {iso(window.end)} ({fmt_duration(window.seconds)})")
    builds = prom.vector(f"last_over_time(arb_build_info{window.range})")
    for labels in sorted(builds):
        version, revision, mode = (dict(labels).get(k) for k in ("version", "revision", "mode"))
        print(f"  engine {version} revision {revision}, mode {mode}")
    low = prom.scalar(f"min_over_time(arb_detection_min_net_profit_bps{window.range})")
    high = prom.scalar(f"max_over_time(arb_detection_min_net_profit_bps{window.range})")
    if low is not None:
        span = f"{low:g}" if low == high else f"{low:g} to {high:g}"
        print(f"  detection threshold: {span} bps net of fees")
    expected = window.seconds / SCRAPE_INTERVAL_S
    scrapes = prom.scalar(f'count_over_time(up{{job="engine"}}{window.range})')
    successes = prom.scalar(f'sum_over_time(up{{job="engine"}}{window.range})')
    print(
        f"  Prometheus scrapes of the engine: {fmt_count(successes)} successful of"
        f" {fmt_count(scrapes)} attempted (every {SCRAPE_INTERVAL_S} s: {fmt_count(expected)}"
        f" expected over the window), {fmt_pct(share(successes, expected))} of the window"
    )
    at_start, restarts = prom.restarts()
    started = " (started at the beginning of the window)" if at_start else ""
    if restarts:
        times = ", ".join(iso(datetime.fromtimestamp(t, UTC)) for t in restarts)
        print(f"  engine restarts inside the window: {len(restarts)} ({times}){started}")
    else:
        print(f"  engine restarts inside the window: none{started}")


def report_exchanges(prom: Prometheus, window: Window) -> None:
    section("Exchanges")
    r = window.range
    connected = prom.by(f"avg_over_time(arb_connector_connected{r})", "exchange")
    reconnects = prom.counter_by("arb_connector_reconnects_total", "exchange")
    messages = prom.counter_by("arb_ws_messages_total", "exchange")
    negative = prom.counter_by("arb_exchange_negative_latency_total", "exchange")
    latency = prom.quantiles("arb_exchange_latency_seconds", (0.5, 0.95, 0.99), "exchange")
    mean = prom.mean("arb_exchange_latency_seconds", "exchange")
    measured = prom.by(
        f"sum by (exchange) (increase(arb_exchange_latency_seconds_count{r}))", "exchange"
    )
    exchanges = sorted({*connected, *messages})
    rows = [
        [
            key[0],
            fmt_pct(connected.get(key)),
            fmt_count(reconnects.get(key, 0.0)),
            fmt_rate(messages[key] / window.seconds if key in messages else None),
            fmt_ms(latency[0.5].get(key)),
            fmt_ms(latency[0.95].get(key)),
            fmt_ms(latency[0.99].get(key)),
            fmt_ms(mean.get(key)),
            fmt_pct(share(negative.get(key, 0.0), measured.get(key)), 3),
        ]
        for key in exchanges
    ]
    headers = ["exchange", "connected", "reconnects", "ws msgs", "lat p50", "lat p95", "lat p99"]
    print(table([*headers, "lat mean", "negative"], rows))
    print(
        "  Latency: exchange event timestamp -> local receive time, per book update that"
        " carries one\n  (network, exchange-side batching and clock offset; negative values"
        " are counted, then taken as 0).\n  '-': no event time in the exchange's book"
        " messages (Bitfinex, excluded since 2026-11-26)."
    )


def report_books(prom: Prometheus, window: Window) -> None:
    section("Books")
    r = window.range
    updates = prom.counter_by("arb_book_updates_total", "exchange", "symbol")
    valid = prom.by(f"avg_over_time(arb_book_valid{r})", "exchange", "symbol")
    age = {
        q: prom.by(f"quantile_over_time({q}, arb_book_age_seconds{r})", "exchange", "symbol")
        for q in (0.5, 0.99)
    }
    age_max = prom.by(f"max_over_time(arb_book_age_seconds{r})", "exchange", "symbol")
    interval = prom.quantiles("arb_book_update_interval_seconds", (0.5, 0.99), "exchange", "symbol")
    resyncs = prom.counter_by("arb_book_resyncs_total", "exchange", "symbol")
    rows = [
        [
            key[0],
            key[1],
            fmt_rate(updates[key] / window.seconds if key in updates else None),
            fmt_pct(valid.get(key)),
            fmt_ms(age[0.5].get(key)),
            fmt_ms(age[0.99].get(key)),
            fmt_ms(age_max.get(key)),
            fmt_ms(interval[0.5].get(key)),
            fmt_ms(interval[0.99].get(key)),
            fmt_count(resyncs.get(key, 0.0)),
        ]
        for key in sorted({*valid, *updates})
    ]
    headers = ["exchange", "symbol", "updates", "valid", "age p50", "age p99", "age max"]
    print(table([*headers, "gap p50", "gap p99", "resyncs"], rows))
    print(
        "  valid: share of scrapes where the book was usable for detection; age: time since"
        " its last update,\n  at each scrape; gap: time between two consecutive updates."
    )


def report_engine(prom: Prometheus, window: Window) -> None:
    section("Detection engine")
    quantiles = prom.quantiles("arb_engine_update_seconds", (0.5, 0.99, 0.999))
    mean = prom.mean("arb_engine_update_seconds").get((), None)
    updates = sum(prom.counter("arb_engine_update_seconds_count").values())
    errors = sum(prom.counter("arb_engine_errors_total").values())
    print(
        f"  book updates processed: {fmt_count(updates)} ({fmt_rate(updates / window.seconds)});"
        f" evaluation errors: {fmt_count(errors)}"
    )
    print(
        f"  time per update: mean {fmt_us(mean)}, p50 {fmt_us(quantiles[0.5].get(()))},"
        f" p99 {fmt_us(quantiles[0.99].get(()))}, p99.9 {fmt_us(quantiles[0.999].get(()))}"
        " (target: under 1 ms on average, §6.4)"
    )
    delay = prom.quantiles("arb_event_loop_delay_seconds", (0.5, 0.99, 0.999))
    delay_mean = prom.mean("arb_event_loop_delay_seconds").get((), None)
    print(
        f"  event loop delay: mean {fmt_ms(delay_mean)}, p50 {fmt_ms(delay[0.5].get(()))},"
        f" p99 {fmt_ms(delay[0.99].get(()))}, p99.9 {fmt_ms(delay[0.999].get(()))}"
        " (wait of a received frame while the process is busy; part of the latencies above)"
    )


def report_opportunities(prom: Prometheus, host: Host | None, window: Window) -> None:
    section("Opportunities")
    outcomes = prom.counter_by("arb_opportunities_total", "outcome")
    alerts = prom.counter_by("arb_opportunity_alerts_total", "outcome")
    most_open = prom.scalar(f"max_over_time(arb_opportunities_open{window.range})")
    print(
        f"  finished (Prometheus): recorded {fmt_count(outcomes.get(('recorded',), 0.0))},"
        f" too short to be recorded {fmt_count(outcomes.get(('too_short',), 0.0))}"
        " (detection.min_persistence_ms)"
    )
    alerted = ", ".join(f"{k[0]} {fmt_count(v)}" for k, v in sorted(alerts.items())) or "none"
    print(f"  opening alerts: {alerted}; most open at once: {fmt_count(most_open)}")
    if host is None:
        return
    pairs = host.sql(OPPORTUNITIES_PER_PAIR)
    recorded = sum(int(p["opportunities"]) for p in pairs)
    print(f"  recorded in PostgreSQL (started in the window): {recorded}")
    print(
        table(
            ["pair", "count", "range bps", "median", "max", "profit @ref", "closed by"],
            [
                [
                    pair_name(p),
                    p["opportunities"],
                    f"[{float(p['threshold_bps']):g} : {float(p['max_net_bps']):.2f}]",
                    fmt_ms(float(p["median_ms"]) / 1000),
                    fmt_ms(float(p["max_ms"]) / 1000),
                    f"{float(p['profit_at_reference_usdc']):.2f} USDC",
                    p["close_reasons"],
                ]
                for p in pairs
            ],
        )
    )
    top = host.sql(TOP_OPPORTUNITIES)
    if top:
        print("  Highest opportunities (range = [threshold : max net bps], at the reference size):")
        print(
            table(
                [
                    "started (UTC)",
                    "pair",
                    "range bps",
                    "duration",
                    "closed by",
                    "profit @ref",
                    "max size profit",
                    "limited by",
                    "book ages buy/sell",
                ],
                [
                    [
                        fmt_time(o["started_at"]),
                        pair_name(o),
                        f"[{float(o['threshold_bps']):g} : {float(o['max_net_bps']):.2f}]",
                        fmt_ms(float(o["duration_ms"]) / 1000),
                        o["close_reason"],
                        f"{float(o['net_profit_usdc_at_max']):.2f}",
                        f"{float(o['max_profit_usdc']):.2f}" if o["max_profit_usdc"] else "-",
                        o["max_size_limited_by"] or "-",
                        f"{float(o['buy_book_age_ms_at_max']):.0f}/"
                        f"{float(o['sell_book_age_ms_at_max']):.0f} ms",
                    ]
                    for o in top
                ],
            )
        )


def report_spreads(host: Host, window: Window, top: int) -> None:
    section(
        f"Net spreads at the reference size (PostgreSQL samples, threshold {host.threshold:g} bps)"
    )
    pairs = host.sql(SPREADS_PER_PAIR)
    if not pairs:
        print("  no sample in the window")
        return
    samples = sum(int(p["samples"]) for p in pairs)
    evaluable = sum(int(p["evaluable"]) for p in pairs)
    positive = sum(int(p["positive"]) for p in pairs)
    above = sum(int(p["above"]) for p in pairs)
    rate = samples / len(pairs) / window.seconds
    print(
        f"  {len(pairs)} pairs, {fmt_count(samples)} samples (about {rate:.2f} per pair and"
        f" second); evaluable {fmt_pct(share(evaluable, samples))}"
    )
    print(
        f"  samples >= 0 bps: {fmt_count(positive)} ({fmt_pct(share(positive, evaluable), 4)});"
        f" >= threshold: {fmt_count(above)} in"
        f" {sum(1 for p in pairs if int(p['above']))} pair(s)"
    )
    best: dict[str, Row] = {}
    for p in pairs:
        if p["max_bps"] and p["symbol"] not in best:
            best[p["symbol"]] = p
    print("  Best per symbol:")
    for p in best.values():
        print(f"    {pair_name(p)} {fmt_bps(p['max_bps'])} bps at {fmt_time(p['max_at'])}")
    print(f"  Best {min(top, len(pairs))} pairs (highest maximum first):")
    print(
        table(
            ["pair", "evaluable", "avg bps", "max bps", "max at (UTC)", ">= 0", ">= threshold"],
            [
                [
                    pair_name(p),
                    fmt_pct(share(int(p["evaluable"]), int(p["samples"]))),
                    fmt_bps(p["avg_bps"]),
                    fmt_bps(p["max_bps"]),
                    fmt_time(p["max_at"]),
                    fmt_pct(share(int(p["positive"]), int(p["evaluable"])), 3),
                    p["above"],
                ]
                for p in pairs[:top]
            ],
        )
    )


def report_events(host: Host) -> None:
    section("Connector events (PostgreSQL)")
    print(
        table(
            ["exchange", "kind", "reason", "events", "symbols", "first (UTC)", "last (UTC)"],
            [
                [
                    e["exchange"],
                    e["kind"],
                    e["reason"] or "-",
                    e["events"],
                    e["symbols"],
                    fmt_time(e["first_at"]),
                    fmt_time(e["last_at"]),
                ]
                for e in host.sql(CONNECTOR_EVENTS)
            ],
        )
    )
    details = host.sql(CONNECTOR_EVENT_DETAILS)
    if details:
        print("  Most frequent details (disconnections, resyncs, unavailable symbols):")
        for d in details:
            kind = f"{d['kind']}/{d['reason'] or '-'}"
            print(f"  {d['events']:>5} x {d['exchange']} {kind}: {d['detail']}")


def report_logs(host: Host, window: Window) -> None:
    section("Engine logs")
    logs = summarize_logs(host.engine_logs())
    levels = ", ".join(f"{level} {count}" for level, count in sorted(logs.levels.items()))
    print(f"  {logs.lines} lines ({levels}); first {logs.first or '-'}, last {logs.last or '-'}")
    if logs.first and datetime.fromisoformat(logs.first) > window.start + timedelta(minutes=5):
        print("  [warn] the logs start well after the window: older ones were rotated away")
    if logs.unparsed:
        print(f"  {logs.unparsed} lines are not JSON")
    print("  Warnings and errors per event:")
    print(
        table(
            ["count", "level", "event", "exchange", "reason"],
            [
                [str(count), level, event, exchange or "-", reason or "-"]
                for (level, event, exchange, reason), count in logs.warnings.most_common(25)
            ],
        )
    )
    if logs.rate_limits:
        per_exchange = ", ".join(f"{x} {n}" for x, n in sorted(logs.rate_limits.items()))
        print(f"  Rate-limit or ban messages: {per_exchange}. Examples:")
        for example in logs.rate_limit_examples:
            print(f"    {example}")
    else:
        print("  Rate-limit or ban messages (HTTP 429/418, rate limit, DDoS protection): none")


def report_storage(prom: Prometheus, host: Host | None, window: Window) -> None:
    section("Storage")
    r = window.range
    written = prom.counter_by("arb_storage_rows_written_total", "table")
    dropped = prom.counter_by("arb_storage_rows_dropped_total", "table", "reason")
    connected = prom.scalar(f"avg_over_time(arb_storage_connected{r})")
    buffered = prom.by(f"max_over_time(arb_storage_buffered_rows{r})", "table")
    print(
        "  rows written: " + ", ".join(f"{k[0]} {fmt_count(v)}" for k, v in sorted(written.items()))
    )
    lost = ", ".join(f"{k[0]}/{k[1]} {fmt_count(v)}" for k, v in sorted(dropped.items()) if v)
    print(f"  rows dropped: {lost or 'none'}")
    print(
        f"  PostgreSQL connection up {fmt_pct(connected)} of the scrapes; most rows waiting: "
        + ", ".join(f"{k[0]} {fmt_count(v)}" for k, v in sorted(buffered.items()))
    )
    if host is not None:
        sizes = host.sql(DATABASE_SIZES)
        print("  disk now: " + ", ".join(f"{s['relation']} {s['size']}" for s in sizes))


def report_telegram(prom: Prometheus, window: Window) -> None:
    section("Telegram")
    messages = prom.counter_by("arb_telegram_messages_total", "kind", "outcome")
    retries = prom.counter_by("arb_telegram_retries_total", "reason")
    queue = prom.scalar(f"max_over_time(arb_telegram_queue_size{window.range})")
    print(
        table(
            ["kind", "outcome", "messages"],
            [[k[0], k[1], fmt_count(v)] for k, v in sorted(messages.items())],
        )
    )
    tried = ", ".join(f"{k[0]} {fmt_count(v)}" for k, v in sorted(retries.items()) if v)
    print(f"  retries: {tried or 'none'}; longest queue: {fmt_count(queue)}")


# -- main -----------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    window = Window.parse(args.start, args.end, datetime.now(UTC))
    prom = Prometheus(args.prometheus, window)
    failures = 0

    def attempt(name: str, step: Callable[[], None]) -> None:
        nonlocal failures
        try:
            step()
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
            failures += 1
            print(f"  [unavailable] {name}: {error}")

    attempt("overview", lambda: report_overview(prom, window))
    threshold = args.threshold
    if threshold is None:
        threshold = prom.scalar(f"max_over_time(arb_detection_min_net_profit_bps{window.range})")
    host = None
    if not args.no_host:
        host = Host(shlex.split(args.docker_prefix), window, threshold or 0.0)
    attempt("exchanges", lambda: report_exchanges(prom, window))
    attempt("books", lambda: report_books(prom, window))
    attempt("engine", lambda: report_engine(prom, window))
    attempt("opportunities", lambda: report_opportunities(prom, host, window))
    if host is not None:
        attempt("spreads", lambda: report_spreads(host, window, args.top))
        attempt("connector events", lambda: report_events(host))
        attempt("logs", lambda: report_logs(host, window))
    attempt("storage", lambda: report_storage(prom, host, window))
    attempt("telegram", lambda: report_telegram(prom, window))
    print(f"\nGenerated {iso(datetime.now(UTC))}.")
    return 1 if failures else 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument(
        "--start", required=True, help="UTC time (…Z) or a duration before --end (12h)"
    )
    parser.add_argument("--end", default="now", help="UTC time (…Z) or now (default)")
    parser.add_argument("--prometheus", default="http://127.0.0.1:9090", help="Prometheus URL")
    parser.add_argument("--docker-prefix", default="", help="prefix of docker commands (sudo)")
    parser.add_argument("--threshold", type=float, help="net bps (default: the engine's)")
    parser.add_argument("--top", type=int, default=15, help="pairs listed in the spread table")
    parser.add_argument("--no-host", action="store_true", help="Prometheus only (no docker)")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except ValueError as error:
        print(f"run_report: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
