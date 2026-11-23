"""Health probe: ``python -m arbitrage.healthcheck [--print]``.

Used by the Docker HEALTHCHECK (exit 0 when ``/health`` answers HTTP 200, 1 otherwise) and
by ``scripts/remote.sh`` to read the status from inside the container (``--print`` writes
the JSON body to stdout, also for HTTP 503). Reads only ``http.port`` from the
configuration file so that it works without the secrets.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from arbitrage.config import CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH

DEFAULT_PORT = 8100


def _port() -> int:
    path = Path(os.environ.get(CONFIG_PATH_ENV, str(DEFAULT_CONFIG_PATH)))
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return int(raw.get("http", {}).get("port", DEFAULT_PORT))
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError):
        return DEFAULT_PORT


def main(argv: list[str] | None = None) -> int:
    show = "--print" in (sys.argv[1:] if argv is None else argv)
    url = f"http://127.0.0.1:{_port()}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:  # e.g. 503 when no book is valid
        status, body = exc.code, exc.read()
    except OSError as exc:
        if show:
            sys.stderr.write(f"health endpoint unreachable: {exc}\n")
        return 1
    if show:
        sys.stdout.write(body.decode("utf-8", "replace") + "\n")
    return 0 if status == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
