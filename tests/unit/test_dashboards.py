"""Grafana dashboards: committed files up to date, metrics that exist, sound layout."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import yaml

from arbitrage.clock import ManualClock
from arbitrage.metrics import Metrics
from arbitrage.monitoring import dashboards
from arbitrage.orderbook.store import BookStore
from tests.helpers import REPO_ROOT, TEST_FRESHNESS

MONITORING = REPO_ROOT / "monitoring"
METRIC = re.compile(r"\barb_[a-z0-9_]+")
SUFFIXES = {
    "counter": ("_total", "_created"),
    "histogram": ("_bucket", "_sum", "_count", "_created"),
    "gauge": ("",),
}


def _panels() -> Iterator[tuple[str, dict[str, Any]]]:
    for name, build in dashboards.DASHBOARDS.items():
        for panel in build()["panels"]:
            yield name, panel


def _exposed_metric_names() -> set[str]:
    metrics = Metrics()
    metrics.register_book_state(BookStore(ManualClock(), TEST_FRESHNESS), ManualClock())
    names = set()
    for family in metrics.registry.collect():
        for suffix in SUFFIXES.get(family.type, ("",)):
            names.add(family.name + suffix)
    return names


def test_committed_dashboards_are_up_to_date() -> None:
    for name, build in dashboards.DASHBOARDS.items():
        committed = (MONITORING / "grafana" / "dashboards" / name).read_text(encoding="utf-8")
        assert committed == dashboards.render(build()), f"run `make dashboards` ({name})"


def test_every_queried_metric_is_exposed_by_the_engine() -> None:
    exposed = _exposed_metric_names()
    queried = {
        metric
        for _, panel in _panels()
        for target in panel.get("targets", [])
        for metric in METRIC.findall(target.get("expr", ""))
    }
    assert queried, "no PromQL found"
    assert queried <= exposed, sorted(queried - exposed)


def test_panels_fit_the_grid_with_unique_ids() -> None:
    for name, build in dashboards.DASHBOARDS.items():
        panels = build()["panels"]
        ids = [p["id"] for p in panels]
        assert len(ids) == len(set(ids)), name
        for panel in panels:
            grid = panel["gridPos"]
            assert grid["x"] + grid["w"] <= dashboards.GRID_WIDTH, (name, panel["title"])
        # No two panels overlap.
        cells: set[tuple[int, int]] = set()
        for panel in panels:
            grid = panel["gridPos"]
            area = {
                (x, y)
                for x in range(grid["x"], grid["x"] + grid["w"])
                for y in range(grid["y"], grid["y"] + grid["h"])
            }
            assert not cells & area, (name, panel["title"])
            cells |= area


def test_panels_use_the_provisioned_data_sources() -> None:
    provisioning = MONITORING / "grafana" / "provisioning" / "datasources" / "datasources.yml"
    provisioned = {
        (source["type"], source["uid"])
        for source in yaml.safe_load(provisioning.read_text(encoding="utf-8"))["datasources"]
    }
    used = set()
    for _, panel in _panels():
        if panel["type"] == "row":
            continue
        for target in panel["targets"]:
            used.add((target["datasource"]["type"], target["datasource"]["uid"]))
    for name, build in dashboards.DASHBOARDS.items():
        for variable in build()["templating"]["list"]:
            if "datasource" in variable:
                used.add((variable["datasource"]["type"], variable["datasource"]["uid"]))
        assert build()["uid"] + ".json" == name
    assert used <= provisioned, used - provisioned


def test_home_dashboard_exists() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    home = compose["services"]["grafana"]["environment"][
        "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH"
    ]
    name = home.rsplit("/", 1)[-1]
    assert name in dashboards.DASHBOARDS
    assert json.loads((MONITORING / "grafana" / "dashboards" / name).read_text("utf-8"))


def sql_queries() -> list[tuple[str, str]]:
    """(panel title, rawSql) of every SQL panel and variable (used by the database tests)."""
    queries = [
        (panel["title"], target["rawSql"])
        for _, panel in _panels()
        for target in panel.get("targets", [])
        if "rawSql" in target
    ]
    for build in dashboards.DASHBOARDS.values():
        for variable in build()["templating"]["list"]:
            if variable["type"] == "query":
                queries.append((f"variable {variable['name']}", variable["query"]))
    return queries


def test_sql_panels_exist() -> None:
    assert len(sql_queries()) >= 10
