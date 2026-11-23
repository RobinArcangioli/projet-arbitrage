"""Docker HEALTHCHECK probe: ``python -m arbitrage.healthcheck``.

Exits 0 when ``/health`` answers HTTP 200, 1 otherwise. Reads only ``http.port`` from the
configuration file so that it works without the secrets.
"""

from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

import yaml

from arbitrage.config import CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH


def _port() -> int:
    path = Path(os.environ.get(CONFIG_PATH_ENV, str(DEFAULT_CONFIG_PATH)))
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return int(raw.get("http", {}).get("port", 8100))
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError):
        return 8100


def main() -> int:
    url = f"http://127.0.0.1:{_port()}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return 0 if response.status == 200 else 1
    except OSError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
