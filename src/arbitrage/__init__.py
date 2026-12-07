"""Cross-exchange crypto arbitrage: market data, detection and alerts (phase 1), real
execution on one link (phase 2, docs/PHASE2_ROADMAP.md).

Private API keys are used only in ``arbitrage.execution`` (``credentials``), and orders are
sent only from that package, in ``app.mode`` ``live``. No withdrawal is ever sent before
milestone 2.6 (tests/unit/test_execution_guardrails.py).
"""

import os

__version__ = "0.1.0"


def revision() -> str:
    """Git revision of the running code (``ARB_REVISION``, set at image build time)."""
    return os.environ.get("ARB_REVISION", "unknown")
