"""Record raw WebSocket market data (specification section 6.8).

Usage: uv run python scripts/record.py [--duration 10m] [--output FILE] [--exchanges ...]
(same as ``python -m arbitrage.replay record``; ``--help`` for the options).
"""

import sys

from arbitrage.replay.cli import main

if __name__ == "__main__":
    sys.exit(main(["record", *sys.argv[1:]]))
