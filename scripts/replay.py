"""Replay a recording through the detection engine and print the backtest report
(specification section 6.8).

Usage: uv run python scripts/replay.py FILE [--thresholds 10 30 0.3%] [--speed 0] [--telegram]
(same as ``python -m arbitrage.replay replay``; ``--help`` for the options).
"""

import sys

from arbitrage.replay.cli import main

if __name__ == "__main__":
    sys.exit(main(["replay", *sys.argv[1:]]))
