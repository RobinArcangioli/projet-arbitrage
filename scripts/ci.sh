#!/usr/bin/env bash
# Local CI: lint, format check, strict type check, offline tests.
# Used by `make ci` on the host and as the default command of the `test` Docker image.
# Extra arguments are passed to pytest (e.g. `scripts/ci.sh -k connector`).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

echo "==> ruff check" && uv run --frozen ruff check src tests scripts
echo "==> ruff format --check" && uv run --frozen ruff format --check src tests scripts
echo "==> mypy" && uv run --frozen mypy
echo "==> pytest" && uv run --frozen pytest "$@"
