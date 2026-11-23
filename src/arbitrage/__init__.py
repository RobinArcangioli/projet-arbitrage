"""Cross-exchange crypto arbitrage monitor (phase 1: market data, detection, alerts only).

This package never places orders and never uses private API keys.
"""

import os

__version__ = "0.1.0"


def revision() -> str:
    """Git revision of the running code (``ARB_REVISION``, set at image build time)."""
    return os.environ.get("ARB_REVISION", "unknown")
