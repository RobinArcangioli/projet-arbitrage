"""Grafana dashboards provisioned in code (specification section 6.7).

``python -m arbitrage.monitoring.dashboards`` (``make dashboards``) writes them to
``monitoring/grafana/dashboards/``, where Grafana loads them at startup
(``monitoring/grafana/provisioning/dashboards/dashboards.yml``). The tests check that the
committed files match this module and that every metric queried exists.

* ``arbitrage-live`` (Prometheus): exchanges, books, latency, engine, opportunities in
  progress, Telegram queue, database writer.
* ``arbitrage-history`` (PostgreSQL): opportunities, their ranges and durations, net
  spread samples, connector events.

Format: classic dashboard JSON model
(https://grafana.com/docs/grafana/latest/dashboards/build-dashboards/view-dashboard-json-model/).
Panel queries: PromQL, and SQL with Grafana's PostgreSQL macros (``$__timeFilter``,
``$__timeGroupAlias``; a time series query needs a ``time`` column, sorted:
https://grafana.com/docs/grafana/latest/datasources/postgres/query-editor/).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Data source uids (monitoring/grafana/provisioning/datasources/datasources.yml).
PROMETHEUS = {"type": "prometheus", "uid": "prometheus"}
POSTGRES = {"type": "grafana-postgresql-datasource", "uid": "postgres"}

SCHEMA_VERSION = 41
GRID_WIDTH = 24
OUTPUT_DIR = Path(__file__).resolve().parents[3] / "monitoring" / "grafana" / "dashboards"

Json = dict[str, Any]

# Thresholds drawn on spread panels match the default of detection.min_net_profit_bps; the
# live dashboard also plots the threshold in force (arb_detection_min_net_profit_bps).
DEFAULT_THRESHOLD_BPS = 10

UP_DOWN = [
    {
        "type": "value",
        "options": {
            "0": {"text": "down", "color": "red", "index": 0},
            "1": {"text": "up", "color": "green", "index": 1},
        },
    }
]


# -- queries --------------------------------------------------------------------------


def prom(expr: str, legend: str = "", *, instant: bool = False) -> Json:
    target: Json = {"datasource": PROMETHEUS, "expr": expr, "legendFormat": legend or "__auto"}
    if instant:
        target.update(instant=True, range=False, format="table")
    else:
        target.update(instant=False, range=True)
    return target


def sql(raw_sql: str, *, time_series: bool = False) -> Json:
    return {
        "datasource": POSTGRES,
        "editorMode": "code",
        "format": "time_series" if time_series else "table",
        "rawQuery": True,
        "rawSql": " ".join(raw_sql.split()),
    }


# -- panels ---------------------------------------------------------------------------


@dataclass
class Panel:
    type: str
    title: str
    targets: Sequence[Json]
    width: int = 12
    height: int = 8
    description: str = ""
    unit: str = ""
    decimals: int | None = None
    min: float | None = None
    thresholds: Sequence[tuple[float | None, str]] = ()
    mappings: Sequence[Json] = ()
    options: Json = field(default_factory=dict)
    custom: Json = field(default_factory=dict)
    overrides: Sequence[Json] = ()

    def to_json(self, panel_id: int, x: int, y: int) -> Json:
        datasource = self.targets[0]["datasource"] if self.targets else PROMETHEUS
        defaults: Json = {"custom": dict(self.custom), "mappings": list(self.mappings)}
        if self.unit:
            defaults["unit"] = self.unit
        if self.decimals is not None:
            defaults["decimals"] = self.decimals
        if self.min is not None:
            defaults["min"] = self.min
        if self.thresholds:
            defaults["thresholds"] = {
                "mode": "absolute",
                "steps": [{"value": value, "color": color} for value, color in self.thresholds],
            }
            defaults["color"] = {"mode": "thresholds"}
        panel: Json = {
            "id": panel_id,
            "type": self.type,
            "title": self.title,
            "datasource": datasource,
            "gridPos": {"x": x, "y": y, "w": self.width, "h": self.height},
            "targets": [
                {"refId": chr(ord("A") + index), **target}
                for index, target in enumerate(self.targets)
            ],
            "fieldConfig": {"defaults": defaults, "overrides": list(self.overrides)},
            "options": self.options,
        }
        if self.description:
            panel["description"] = self.description
        return panel


def timeseries(
    title: str,
    targets: Sequence[Json],
    *,
    bars: bool = False,
    threshold_line: float | None = None,
    **kwargs: Any,
) -> Panel:
    custom: Json = {
        "drawStyle": "bars" if bars else "line",
        "lineWidth": 1,
        "fillOpacity": 60 if bars else 0,
        "showPoints": "never",
        "spanNulls": False,
    }
    thresholds: Sequence[tuple[float | None, str]] = kwargs.pop("thresholds", ())
    if threshold_line is not None:
        custom["thresholdsStyle"] = {"mode": "dashed"}
        thresholds = [(None, "transparent"), (threshold_line, "orange")]
    return Panel(
        "timeseries",
        title,
        targets,
        custom=custom,
        thresholds=thresholds,
        options={
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
        **kwargs,
    )


def stat(title: str, target: Json, **kwargs: Any) -> Panel:
    return Panel(
        "stat",
        title,
        [target],
        width=kwargs.pop("width", 4),
        height=kwargs.pop("height", 4),
        options={
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "value",
            "graphMode": "area",
            "justifyMode": "auto",
            "textMode": "auto",
            "orientation": "auto",
        },
        **kwargs,
    )


def table(title: str, target: Json, **kwargs: Any) -> Panel:
    return Panel(
        "table",
        title,
        [target],
        options={"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
        **kwargs,
    )


def state_timeline(title: str, target: Json, **kwargs: Any) -> Panel:
    return Panel(
        "state-timeline",
        title,
        [target],
        mappings=UP_DOWN,
        thresholds=[(None, "red"), (1, "green")],
        options={
            "mergeValues": True,
            "showValue": "never",
            "rowHeight": 0.85,
            "alignValue": "left",
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": False},
            "tooltip": {"mode": "single", "sort": "none"},
        },
        **kwargs,
    )


def bar_gauge(title: str, target: Json, **kwargs: Any) -> Panel:
    return Panel(
        "bargauge",
        title,
        [target],
        options={
            "orientation": "horizontal",
            "displayMode": "basic",
            "showUnfilled": True,
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
        **kwargs,
    )


def bar_chart(title: str, target: Json, x_field: str, **kwargs: Any) -> Panel:
    return Panel(
        "barchart",
        title,
        [target],
        options={
            "xField": x_field,
            "orientation": "vertical",
            "showValue": "auto",
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": False},
            "tooltip": {"mode": "single", "sort": "none"},
        },
        **kwargs,
    )


def unit_override(field_name: str, unit: str) -> Json:
    return {
        "matcher": {"id": "byName", "options": field_name},
        "properties": [{"id": "unit", "value": unit}],
    }


# -- layout ---------------------------------------------------------------------------


@dataclass
class Row:
    title: str
    panels: Sequence[Panel]


def layout(rows: Sequence[Row]) -> list[Json]:
    """Rows in order; panels left to right, wrapping at the grid width."""
    result: list[Json] = []
    panel_id = 1
    y = 0
    for row in rows:
        result.append(
            {
                "id": panel_id,
                "type": "row",
                "title": row.title,
                "collapsed": False,
                "gridPos": {"x": 0, "y": y, "w": GRID_WIDTH, "h": 1},
                "panels": [],
            }
        )
        panel_id += 1
        y += 1
        x = 0
        line_height = 0
        for panel in row.panels:
            if x + panel.width > GRID_WIDTH:
                x, y, line_height = 0, y + line_height, 0
            result.append(panel.to_json(panel_id, x, y))
            panel_id += 1
            x += panel.width
            line_height = max(line_height, panel.height)
        y += line_height
    return result


def dashboard(
    uid: str,
    title: str,
    rows: Sequence[Row],
    *,
    description: str,
    time_from: str,
    refresh: str,
    templating: Sequence[Json] = (),
) -> Json:
    return {
        "uid": uid,
        "title": title,
        "description": description,
        "tags": ["arbitrage"],
        "timezone": "utc",
        "editable": False,
        "graphTooltip": 1,  # shared crosshair
        "schemaVersion": SCHEMA_VERSION,
        "version": 1,
        "refresh": refresh,
        "time": {"from": time_from, "to": "now"},
        "templating": {"list": list(templating)},
        "annotations": {"list": []},
        "links": [
            {
                "type": "dashboards",
                "tags": ["arbitrage"],
                "asDropdown": False,
                "title": "Dashboards",
                "includeVars": False,
                "keepTime": True,
            }
        ],
        "panels": layout(rows),
    }


# -- live (Prometheus) ----------------------------------------------------------------

# A NaN spread (pair not evaluable) never equals itself: this filter drops it.
SPREAD = "(arb_net_spread_bps == arb_net_spread_bps)"
PAIR_LEGEND = "{{symbol}} {{buy_exchange}} → {{sell_exchange}}"


def live_dashboard() -> Json:
    overview = Row(
        "Overview",
        [
            stat(
                "Exchanges connected",
                prom("sum(arb_connector_connected)"),
                thresholds=[(None, "red"), (5, "green")],
                description="Exchange sessions receiving data, out of 6 enabled.",
            ),
            stat(
                "Valid books",
                prom("sum(arb_book_valid)"),
                thresholds=[(None, "red"), (15, "green")],
                description="Books usable for detection (live, not crossed, fresh), of 18.",
            ),
            stat(
                "Open opportunities",
                prom("arb_opportunities_open"),
                thresholds=[(None, "text"), (1, "orange")],
            ),
            stat(
                "Best net spread now",
                prom(f"max({SPREAD})"),
                unit="none",
                decimals=2,
                description="Highest net spread at the reference size over all pairs, in bps.",
            ),
            stat(
                "Engine time per update",
                prom(
                    "rate(arb_engine_update_seconds_sum[5m])"
                    " / rate(arb_engine_update_seconds_count[5m])"
                ),
                unit="s",
                thresholds=[(None, "green"), (0.001, "red")],
                description="Mean over 5 minutes; target below 1 ms (specification 6.4).",
            ),
            stat(
                "Database",
                prom("arb_storage_connected"),
                mappings=UP_DOWN,
                thresholds=[(None, "red"), (1, "green")],
            ),
        ],
    )
    exchanges = Row(
        "Exchanges and books",
        [
            state_timeline(
                "Exchange sessions",
                prom("arb_connector_connected", "{{exchange}}"),
                height=7,
            ),
            state_timeline(
                "Books usable for detection",
                prom("arb_book_valid", "{{exchange}} {{symbol}}"),
                height=7,
            ),
            timeseries(
                "WebSocket messages per second",
                [prom("sum by (exchange) (rate(arb_ws_messages_total[$__rate_interval]))")],
                unit="short",
                min=0,
            ),
            timeseries(
                "Exchange to reception latency (p50 / p95, 5 min)",
                [
                    prom(
                        "histogram_quantile(0.5, sum by (exchange, le)"
                        " (rate(arb_exchange_latency_seconds_bucket[5m])))",
                        "{{exchange}} p50",
                    ),
                    prom(
                        "histogram_quantile(0.95, sum by (exchange, le)"
                        " (rate(arb_exchange_latency_seconds_bucket[5m])))",
                        "{{exchange}} p95",
                    ),
                ],
                unit="s",
                min=0,
                description="Exchange event timestamp to local receive time (includes clock"
                " offset). Above detection.max_exchange_lag_ms (1 s), the exchange's books"
                " are excluded.",
            ),
            timeseries(
                "Book age",
                [prom("arb_book_age_seconds", "{{exchange}} {{symbol}}")],
                unit="s",
                min=0,
                description="Time since each book's last update. An unchanged book stays"
                " usable while its connection is alive (docs/DECISIONS.md D11).",
            ),
            timeseries(
                "Reconnections and resyncs (last hour)",
                [
                    prom(
                        "sum by (exchange) (increase(arb_connector_reconnects_total[1h]))",
                        "{{exchange}} reconnections",
                    ),
                    prom(
                        "sum by (exchange, reason) (increase(arb_book_resyncs_total[1h]))",
                        "{{exchange}} resyncs ({{reason}})",
                    ),
                ],
                unit="short",
                min=0,
            ),
        ],
    )
    detection = Row(
        "Detection",
        [
            timeseries(
                "Best net spread per symbol (bps)",
                [
                    prom(f"max by (symbol) ({SPREAD})", "{{symbol}}"),
                    prom("arb_detection_min_net_profit_bps", "threshold"),
                ],
                decimals=2,
                overrides=[
                    {
                        "matcher": {"id": "byName", "options": "threshold"},
                        "properties": [
                            {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
                            {"id": "color", "value": {"mode": "fixed", "fixedColor": "orange"}},
                        ],
                    }
                ],
                description="Net of fees and rebalancing, at the reference size.",
            ),
            bar_gauge(
                "Net spread by pair now: top 10 (bps)",
                prom(f"topk(10, {SPREAD})", PAIR_LEGEND, instant=True),
                decimals=2,
                thresholds=[(None, "blue"), (DEFAULT_THRESHOLD_BPS, "orange")],
            ),
            timeseries(
                "Engine time per book update",
                [
                    prom(
                        "histogram_quantile(0.5, rate(arb_engine_update_seconds_bucket[5m]))",
                        "p50",
                    ),
                    prom(
                        "histogram_quantile(0.99, rate(arb_engine_update_seconds_bucket[5m]))",
                        "p99",
                    ),
                    prom(
                        "rate(arb_engine_update_seconds_sum[5m])"
                        " / rate(arb_engine_update_seconds_count[5m])",
                        "mean",
                    ),
                ],
                unit="s",
                min=0,
            ),
            timeseries(
                "Opportunities (last hour)",
                [
                    prom(
                        "sum by (outcome) (increase(arb_opportunities_total[1h]))",
                        "{{outcome}}",
                    ),
                    prom("arb_opportunities_open", "open now"),
                    prom("sum(increase(arb_engine_errors_total[1h]))", "engine errors"),
                ],
                unit="short",
                min=0,
                description="recorded: lasted at least min_persistence_ms (alerted and"
                " stored); too_short: discarded.",
            ),
        ],
    )
    outputs = Row(
        "Telegram and database",
        [
            timeseries(
                "Telegram messages (last hour)",
                [
                    prom(
                        "sum by (kind, outcome) (increase(arb_telegram_messages_total[1h]))",
                        "{{kind}} {{outcome}}",
                    ),
                    prom(
                        "sum by (reason) (increase(arb_telegram_retries_total[1h]))",
                        "retries ({{reason}})",
                    ),
                    prom(
                        "sum by (outcome) (increase(arb_opportunity_alerts_total[1h]))",
                        "opening {{outcome}}",
                    ),
                    prom("arb_telegram_queue_size", "queued"),
                ],
                unit="short",
                min=0,
            ),
            timeseries(
                "Database rows",
                [
                    prom(
                        "sum by (table) (rate(arb_storage_rows_written_total[$__rate_interval]))",
                        "{{table}} written/s",
                    ),
                    prom("arb_storage_buffered_rows", "{{table}} buffered"),
                    prom(
                        "sum by (table, reason) (increase(arb_storage_rows_dropped_total[1h]))",
                        "{{table}} dropped ({{reason}}, last hour)",
                    ),
                ],
                unit="short",
                min=0,
            ),
        ],
    )
    return dashboard(
        "arbitrage-live",
        "Arbitrage — live",
        [overview, exchanges, detection, outputs],
        description="Live state of the monitor (Prometheus, scraped every 5 s).",
        time_from="now-1h",
        refresh="10s",
    )


# -- history (PostgreSQL) -------------------------------------------------------------

SYMBOL_VARIABLE: Json = {
    "name": "symbol",
    "label": "Symbol",
    "type": "query",
    "datasource": POSTGRES,
    "query": "SELECT DISTINCT symbol FROM spread_pairs ORDER BY 1",
    "definition": "SELECT DISTINCT symbol FROM spread_pairs ORDER BY 1",
    "refresh": 1,
    "multi": True,
    "includeAll": True,
    "current": {"selected": True, "text": ["All"], "value": ["$__all"]},
    "sort": 1,
    "hide": 0,
}
THRESHOLD_VARIABLE: Json = {
    "name": "threshold_bps",
    "label": "Threshold (bps)",
    "type": "textbox",
    "query": str(DEFAULT_THRESHOLD_BPS),
    "current": {"text": str(DEFAULT_THRESHOLD_BPS), "value": str(DEFAULT_THRESHOLD_BPS)},
    "hide": 0,
}


def history_dashboard() -> Json:
    overview = Row(
        "Opportunities in the time range",
        [
            stat(
                "Opportunities",
                sql(
                    "SELECT count(*) AS opportunities FROM opportunities"
                    " WHERE $__timeFilter(started_at)"
                ),
                width=6,
            ),
            stat(
                "Median duration",
                sql(
                    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)"
                    " AS median_duration FROM opportunities WHERE $__timeFilter(started_at)"
                ),
                width=6,
                unit="ms",
            ),
            stat(
                "Highest max net spread",
                sql(
                    "SELECT max(max_net_bps) AS max_net_bps FROM opportunities"
                    " WHERE $__timeFilter(started_at)"
                ),
                width=6,
                decimals=2,
                description="Highest upper bound of the [threshold : max] ranges, in bps.",
            ),
            stat(
                "Database size",
                sql("SELECT pg_database_size(current_database()) AS size"),
                width=6,
                unit="bytes",
                description="About 400 MB a day of spread samples (docs/DECISIONS.md D14).",
            ),
            timeseries(
                "Opportunities per hour, by asset",
                [
                    sql(
                        "SELECT $__timeGroupAlias(started_at, '1h'), asset AS metric,"
                        " count(*) AS opportunities FROM opportunities"
                        " WHERE $__timeFilter(started_at)"
                        " GROUP BY 1, 2 ORDER BY 1",
                        time_series=True,
                    )
                ],
                bars=True,
                unit="short",
                min=0,
            ),
            bar_chart(
                "Distribution of the max net spread (5 bps buckets)",
                sql(
                    "SELECT (floor(max_net_bps / 5) * 5)::int::text || ' bps' AS bucket,"
                    " count(*) AS opportunities FROM opportunities WHERE $__timeFilter(started_at)"
                    " GROUP BY floor(max_net_bps / 5) ORDER BY floor(max_net_bps / 5)"
                ),
                x_field="bucket",
            ),
            table(
                "Summary per asset and pair of exchanges",
                sql(
                    "SELECT asset, buy_exchange AS buy, sell_exchange AS sell,"
                    " count(*) AS opportunities,"
                    " round(percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)::numeric)"
                    " AS median_duration_ms, round(max(duration_ms)) AS max_duration_ms,"
                    " round((percentile_cont(0.5) WITHIN GROUP (ORDER BY max_net_bps))::numeric,"
                    " 2) AS median_max_bps, round(max(max_net_bps), 2) AS max_max_bps,"
                    " max(started_at) AS last_started"
                    " FROM opportunities WHERE $__timeFilter(started_at)"
                    " GROUP BY 1, 2, 3 ORDER BY 4 DESC"
                ),
                width=GRID_WIDTH,
                description="Same figures as the opportunity_summary view, over the time range.",
            ),
            table(
                "Latest opportunities",
                sql(
                    "SELECT started_at, symbol, buy_exchange AS buy, sell_exchange AS sell,"
                    " '[' || round(threshold_bps, 2) || ' : ' || round(max_net_bps, 2) || ']'"
                    " AS range_bps, round(duration_ms) AS duration_ms, close_reason,"
                    " round(net_profit_usdc_at_max, 2) AS profit_at_reference_usdc,"
                    " max_profitable_size, round(max_profit_usdc, 2) AS max_profit_usdc,"
                    " max_size_limited_by AS limited_by"
                    " FROM opportunities WHERE $__timeFilter(started_at)"
                    " ORDER BY started_at DESC LIMIT 200"
                ),
                width=GRID_WIDTH,
                height=10,
            ),
        ],
    )
    samples = Row(
        "Net spread samples (1 Hz, every pair, also below the threshold)",
        [
            timeseries(
                "Best net spread per symbol (bps)",
                [
                    sql(
                        "SELECT $__timeGroupAlias(sampled_at, $__interval), symbol AS metric,"
                        " max(net_bps) AS net_bps FROM spread_samples_view"
                        " WHERE $__timeFilter(sampled_at) AND symbol IN ($symbol)"
                        " GROUP BY 1, 2 ORDER BY 1",
                        time_series=True,
                    )
                ],
                decimals=2,
                threshold_line=DEFAULT_THRESHOLD_BPS,
                width=GRID_WIDTH,
                description="Highest net spread over all pairs of each symbol, per interval.",
            ),
            timeseries(
                "Net spread per pair (bps)",
                [
                    sql(
                        "SELECT $__timeGroupAlias(sampled_at, $__interval),"
                        " symbol || ' ' || buy_exchange || ' → ' || sell_exchange AS metric,"
                        " max(net_bps) AS net_bps FROM spread_samples_view"
                        " WHERE $__timeFilter(sampled_at) AND symbol IN ($symbol)"
                        " GROUP BY 1, 2 ORDER BY 1",
                        time_series=True,
                    )
                ],
                decimals=2,
                threshold_line=DEFAULT_THRESHOLD_BPS,
                width=GRID_WIDTH,
                height=10,
            ),
            table(
                "Time above the threshold, per pair",
                sql(
                    "SELECT symbol, buy_exchange AS buy, sell_exchange AS sell,"
                    " count(net_bps) AS evaluable_samples,"
                    " round(100.0 * count(*) FILTER (WHERE net_bps >= $threshold_bps)"
                    " / nullif(count(net_bps), 0), 3) AS pct_above_threshold,"
                    " max(net_bps) AS max_bps, round(avg(net_bps), 2) AS avg_bps,"
                    " round(100.0 * (count(*) - count(net_bps)) / count(*), 1)"
                    " AS pct_not_evaluable"
                    " FROM spread_samples_view"
                    " WHERE $__timeFilter(sampled_at) AND symbol IN ($symbol)"
                    " GROUP BY 1, 2, 3"
                    " ORDER BY pct_above_threshold DESC NULLS LAST, max_bps DESC NULLS LAST"
                ),
                width=GRID_WIDTH,
                height=10,
                description="Share of the evaluable samples at or above the threshold"
                " variable (bps). Not evaluable: a book invalid, or not enough depth.",
            ),
        ],
    )
    connectors = Row(
        "Connector events",
        [
            timeseries(
                "Disconnections per hour",
                [
                    sql(
                        "SELECT $__timeGroupAlias(occurred_at, '1h'), exchange AS metric,"
                        " count(*) AS disconnections FROM connector_events"
                        " WHERE kind = 'disconnected' AND $__timeFilter(occurred_at)"
                        " GROUP BY 1, 2 ORDER BY 1",
                        time_series=True,
                    )
                ],
                bars=True,
                unit="short",
                min=0,
            ),
            table(
                "Latest connector events",
                sql(
                    "SELECT occurred_at, exchange, symbol, kind, reason, detail"
                    " FROM connector_events WHERE $__timeFilter(occurred_at)"
                    " ORDER BY occurred_at DESC LIMIT 200"
                ),
            ),
        ],
    )
    return dashboard(
        "arbitrage-history",
        "Arbitrage — history",
        [overview, samples, connectors],
        description="Recorded opportunities, net spread samples and connector events (PostgreSQL).",
        time_from="now-24h",
        refresh="1m",
        templating=[SYMBOL_VARIABLE, THRESHOLD_VARIABLE],
    )


DASHBOARDS = {
    "arbitrage-live.json": live_dashboard,
    "arbitrage-history.json": history_dashboard,
}


def render(dashboard_json: Json) -> str:
    return json.dumps(dashboard_json, indent=2, ensure_ascii=False) + "\n"


def write(output_dir: Path = OUTPUT_DIR) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, build in DASHBOARDS.items():
        path = output_dir / name
        path.write_text(render(build()), encoding="utf-8")
        written.append(path)
    return written


def main() -> int:
    for path in write():
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
