"""End-to-end check of the monitoring stack (profile `monitoring`).

Checks that Prometheus scrapes its targets, that Grafana is healthy with its provisioned data
sources and dashboards, and runs every panel query of the dashboards through Grafana, as the
browser would. Exit status 1 if anything fails; panels that return no data are only reported
(some legitimately stay empty, e.g. resyncs when none happened).

Stdlib only: it runs with the host's python3 from the project directory, on the server
(`make vps-grafana-check`, the script is piped through SSH) or locally (`make
monitoring-check`). It reads GRAFANA_ADMIN_PASSWORD and the host ports from ./.env and the
dashboards from ./monitoring/grafana/dashboards; it prints no secret.

API references:
- Grafana basic auth ("Basic auth is enabled by default"):
  https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/authentication/
- GET /api/health: https://grafana.com/docs/grafana/latest/developers/http_api/other/#health-api
- GET /api/datasources/uid/:uid/health and POST /api/ds/query (200: every query succeeded,
  400: "one or more data source queries were unsuccessful"):
  https://grafana.com/docs/grafana/latest/developers/http_api/data_source/
- GET /api/search?type=dash-db:
  https://grafana.com/docs/grafana/latest/developers/http_api/folder_dashboard_search/
- $__rate_interval = max($__interval + scrape_interval, 4 * scrape_interval):
  https://grafana.com/docs/grafana/latest/datasources/prometheus/template-variables/
- Prometheus GET /api/v1/targets?state=active:
  https://prometheus.io/docs/prometheus/latest/querying/api/#targets
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

Json = dict[str, Any]

DASHBOARDS_DIR = Path("monitoring/grafana/dashboards")
MAX_DATA_POINTS = 1000
# Must match `timeInterval` of the Prometheus data source and `scrape_interval` in
# monitoring/prometheus.yml.
SCRAPE_INTERVAL_S = 5
TIMEOUT_S = 30
RELATIVE = re.compile(r"^now-(\d+)([smhdw])$")
UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


class Report:
    def __init__(self) -> None:
        self.failures = 0
        self.empty = 0

    def ok(self, message: str) -> None:
        print(f"  [ok]    {message}")

    def warn(self, message: str) -> None:
        self.empty += 1
        print(f"  [empty] {message}")

    def fail(self, message: str) -> None:
        self.failures += 1
        print(f"  [FAIL]  {message}")


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a .env file (comments and blank lines ignored)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


class Http:
    def __init__(self, base_url: str, auth: tuple[str, str] | None = None) -> None:
        if urllib.parse.urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError(f"unsupported URL {base_url!r}")
        self.base_url = base_url.rstrip("/")
        self.headers = {"Accept": "application/json"}
        if auth is not None:
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
            self.headers["Authorization"] = f"Basic {token}"

    def request(
        self, path: str, body: Json | None = None, method: str | None = None
    ) -> tuple[int, Any]:
        """GET, or POST when there is a body, unless `method` says otherwise."""
        data = None if body is None else json.dumps(body).encode()
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(  # noqa: S310 (scheme checked in __init__)
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310
                return response.status, _json(response.read())
        except urllib.error.HTTPError as error:
            return error.code, _json(error.read())
        except (urllib.error.URLError, TimeoutError) as error:
            return 0, {"message": str(getattr(error, "reason", error))}


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw or b"null")
    except ValueError:
        return {"message": raw[:300].decode(errors="replace")}


# -- Prometheus -----------------------------------------------------------------------


def check_prometheus(prometheus: Http, report: Report) -> None:
    print("Prometheus targets")
    status, body = prometheus.request("/api/v1/targets?state=active")
    if status != 200 or not isinstance(body, dict) or body.get("status") != "success":
        report.fail(f"GET /api/v1/targets -> HTTP {status}: {body}")
        return
    targets = body["data"]["activeTargets"]
    if not targets:
        report.fail("no active target")
    for target in targets:
        name = f"{target.get('scrapePool')} {target.get('scrapeUrl')}"
        if target.get("health") == "up":
            report.ok(f"{name} up (last scrape {target.get('lastScrape')})")
        else:
            report.fail(f"{name} {target.get('health')}: {target.get('lastError')}")


# -- Grafana --------------------------------------------------------------------------


def check_grafana(grafana: Http, dashboards: list[Json], report: Report) -> bool:
    print("Grafana")
    status, body = grafana.request("/api/health")
    if status != 200 or not isinstance(body, dict) or body.get("database") != "ok":
        report.fail(f"GET /api/health -> HTTP {status}: {body}")
        return False
    report.ok(f"health: version {body.get('version')}, database ok")

    sources = {
        (source["type"], source["uid"])
        for dashboard in dashboards
        for source in _datasources(dashboard)
    }
    for kind, uid in sorted(sources):
        status, body = grafana.request(f"/api/datasources/uid/{uid}/health")
        message = body.get("message") if isinstance(body, dict) else body
        if status == 200 and isinstance(body, dict) and body.get("status") == "OK":
            report.ok(f"data source {uid} ({kind}): {message}")
        else:
            report.fail(f"data source {uid} ({kind}) -> HTTP {status}: {message}")

    status, body = grafana.request("/api/search?type=dash-db")
    if status != 200 or not isinstance(body, list):
        report.fail(f"GET /api/search -> HTTP {status}: {body}")
        return False
    loaded = {item.get("uid"): item for item in body}
    for dashboard in dashboards:
        item = loaded.get(dashboard["uid"])
        if item is None:
            report.fail(f"dashboard {dashboard['uid']} not loaded")
        else:
            folder = item.get("folderTitle", "General")
            report.ok(f"dashboard {dashboard['uid']} loaded ({folder} / {item.get('title')})")
    return True


def _datasources(dashboard: Json) -> list[Json]:
    found = [
        target["datasource"] for panel in dashboard["panels"] for target in panel.get("targets", [])
    ]
    found += [
        variable["datasource"]
        for variable in dashboard.get("templating", {}).get("list", [])
        if "datasource" in variable
    ]
    return found


def range_seconds(time_from: str) -> int:
    match = RELATIVE.match(time_from)
    return int(match[1]) * UNIT_S[match[2]] if match else 6 * 3600


def builtins(time_from: str) -> dict[str, str]:
    """Grafana's built-in interval and range variables for a time range (seconds)."""
    range_s = range_seconds(time_from)
    interval_s = max(SCRAPE_INTERVAL_S, math.ceil(range_s / MAX_DATA_POINTS))
    rate_interval_s = max(interval_s + SCRAPE_INTERVAL_S, 4 * SCRAPE_INTERVAL_S)
    # Longest names first: $__interval is a prefix of $__interval_ms.
    return {
        "__rate_interval": f"{rate_interval_s}s",
        "__interval_ms": str(interval_s * 1000),
        "__interval": f"{interval_s}s",
        "__range_s": str(range_s),
        "__range": f"{range_s}s",
    }


def substitute(text: str, variables: dict[str, str]) -> str:
    for name in sorted(variables, key=len, reverse=True):
        text = text.replace("${" + name + "}", variables[name])
        text = re.sub(re.escape("$" + name) + r"(?![A-Za-z0-9_])", variables[name], text)
    return text


def query(grafana: Http, dashboard: Json, target: Json, variables: dict[str, str]) -> Json:
    """Runs one panel target through Grafana; returns {rows, series} or {error}."""
    item = {key: value for key, value in target.items() if key != "hide"}
    for key in ("expr", "rawSql"):
        if key in item:
            item[key] = substitute(item[key], variables)
    interval_ms = int(variables["__interval_ms"])
    item.update(
        refId=target.get("refId", "A"), intervalMs=interval_ms, maxDataPoints=MAX_DATA_POINTS
    )
    body = {
        "queries": [item],
        "from": dashboard["time"]["from"],
        "to": dashboard["time"]["to"],
    }
    status, response = grafana.request("/api/ds/query", body)
    result = {}
    if isinstance(response, dict):
        result = response.get("results", {}).get(item["refId"], {})
    if status != 200 or result.get("error"):
        error = result.get("error") or (
            response.get("message") if isinstance(response, dict) else response
        )
        return {"error": f"HTTP {status}: {error}"}
    frames = result.get("frames", [])
    rows = sum(len(frame["data"]["values"][0]) for frame in frames if frame["data"]["values"])
    return {"rows": rows, "series": len(frames), "frames": frames}


def resolve_variables(grafana: Http, dashboard: Json, report: Report) -> dict[str, str]:
    variables = builtins(dashboard["time"]["from"])
    for variable in dashboard.get("templating", {}).get("list", []):
        name = variable["name"]
        if variable["type"] == "textbox":
            variables[name] = str(variable["current"]["value"])
        elif variable["type"] == "query":
            target = {
                "datasource": variable["datasource"],
                "rawSql": variable["query"],
                "rawQuery": True,
                "format": "table",
                "refId": "A",
            }
            result = query(grafana, dashboard, target, variables)
            values = [
                str(value)
                for frame in result.get("frames", [])
                if frame["data"]["values"]
                for value in frame["data"]["values"][0]
            ]
            if "error" in result or not values:
                report.fail(f"variable ${name}: {result.get('error', 'no value')}")
                values = [""]
            else:
                report.ok(f"variable ${name}: {len(values)} values ({', '.join(values[:6])}...)")
            # SQL multi-value formatting of Grafana: 'a','b' (quotes doubled).
            variables[name] = ",".join("'" + value.replace("'", "''") + "'" for value in values)
    return variables


def check_panels(grafana: Http, dashboard: Json, report: Report) -> None:
    print(f"Dashboard {dashboard['uid']} (from {dashboard['time']['from']})")
    variables = resolve_variables(grafana, dashboard, report)
    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            label = f"{panel['title']} [{target.get('refId', 'A')}]"
            result = query(grafana, dashboard, target, variables)
            if "error" in result:
                report.fail(f"{label}: {result['error']}")
            elif result["rows"] == 0:
                report.warn(f"{label}: no data")
            else:
                report.ok(f"{label}: {result['series']} series, {result['rows']} rows")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--dashboards", type=Path, default=DASHBOARDS_DIR)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)

    env = read_env(args.env_file)
    password = env.get("GRAFANA_ADMIN_PASSWORD", "")
    if not password:
        print(f"GRAFANA_ADMIN_PASSWORD is not set in {args.env_file}", file=sys.stderr)
        return 1
    grafana = Http(
        f"http://{args.host}:{env.get('GRAFANA_HOST_PORT') or 3000}", auth=("admin", password)
    )
    prometheus = Http(f"http://{args.host}:{env.get('PROMETHEUS_HOST_PORT') or 9090}")
    dashboards = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(args.dashboards.glob("*.json"))
    ]

    report = Report()
    check_prometheus(prometheus, report)
    if check_grafana(grafana, dashboards, report):
        for dashboard in dashboards:
            check_panels(grafana, dashboard, report)
    print(f"{report.failures} failure(s), {report.empty} panel queries without data")
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
