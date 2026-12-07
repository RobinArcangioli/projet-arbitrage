"""Phase 2 guardrails (docs/DECISIONS.md D38), replacing those of phase 1.

* Private API keys reach ccxt only in ``arbitrage/execution/credentials.py``.
* Private endpoints (and so orders) are called only from ``arbitrage/execution/``; orders
  are sent only in ``app.mode`` ``live``, refused until milestone 2.3 (test_config).
* No withdrawal and no transfer anywhere, before milestone 2.6.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.helpers import REPO_ROOT

SCANNED_SUFFIXES = {".py", ".yaml", ".yml", ".toml", ".json", ".sh"}
SCANNED = sorted(
    p
    for d in ("src", "scripts", "config")
    for p in (REPO_ROOT / d).rglob("*")
    if p.is_file() and p.suffix in SCANNED_SUFFIXES and "__pycache__" not in p.parts
)
EXECUTION_DIR = "src/arbitrage/execution/"
CREDENTIALS_FILE = "src/arbitrage/execution/credentials.py"

# ccxt methods that place, modify or cancel orders (unified names), and private endpoints
# (ccxt implicit methods, Bullish's login).
ORDER_CALLS = re.compile(
    r"\b(create_(\w+_)?order\w*|edit_order\w*|cancel_(all_)?orders?\w*"
    r"|createOrder\w*|editOrder|cancelOrder\w*)\s*\("
)
PRIVATE_CALLS = re.compile(r"\b(private_\w+|private[A-Z]\w*|sign_in|signIn)\s*\(")
# Anything that moves funds out of an account or between accounts, whatever its prefix.
FUNDS_CALLS = re.compile(r"\w*(withdraw|transfer)\w*\s*\(", re.IGNORECASE)
# ccxt credential settings.
CREDENTIALS = re.compile(r"""["'](apiKey|secret|password|uid|privateKey)["']\s*:""")
# In the Grafana dashboard generator, `uid` identifies dashboards and data sources: only that
# key is allowed there, every other credential setting stays forbidden.
GRAFANA_UID_FILES = {"src/arbitrage/monitoring/dashboards.py"}
CREDENTIALS_BUT_UID = re.compile(r"""["'](apiKey|secret|password|privateKey)["']\s*:""")


def _relative(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


@pytest.mark.parametrize("path", SCANNED, ids=_relative)
def test_private_code_stays_in_execution(path: Path) -> None:
    text, name = path.read_text(encoding="utf-8"), _relative(path)
    assert not FUNDS_CALLS.search(text), f"withdrawal or transfer call in {name} (before 2.6)"
    if not name.startswith(EXECUTION_DIR):
        assert not ORDER_CALLS.search(text), f"order call outside {EXECUTION_DIR}: {name}"
        assert not PRIVATE_CALLS.search(text), f"private endpoint outside {EXECUTION_DIR}: {name}"
    if name != CREDENTIALS_FILE:
        credentials = CREDENTIALS_BUT_UID if name in GRAFANA_UID_FILES else CREDENTIALS
        assert not credentials.search(text), f"exchange credential setting in {name}"


def test_no_order_call_before_milestone_2_3() -> None:
    for path in SCANNED:
        if _relative(path).startswith(EXECUTION_DIR):
            assert not ORDER_CALLS.search(path.read_text(encoding="utf-8")), path


def test_guardrail_patterns_catch_examples() -> None:
    assert ORDER_CALLS.search("await exchange.create_order(symbol, 'market', 'buy', 1)")
    assert ORDER_CALLS.search("exchange.create_limit_buy_order(s, 1, 2)")
    assert PRIVATE_CALLS.search("await ex.private_spot_post_orders(body)")
    assert PRIVATE_CALLS.search("await ex.privatePostV2Orders(body)")
    assert PRIVATE_CALLS.search("await ex.sign_in()")
    assert FUNDS_CALLS.search("exchange.withdraw(code, amount, address)")
    assert FUNDS_CALLS.search("await ex.private_withdrawals_post_withdrawals(body)")
    assert FUNDS_CALLS.search("await ex.privatePostV1WalletsWithdrawal(body)")
    assert FUNDS_CALLS.search("await ex.transfer('USDC', 1, 'spot', 'margin')")
    assert CREDENTIALS.search("ccxt.binance({'apiKey': key})")
    assert CREDENTIALS.search("ccxt.bitfinex({'uid': uid})")
    assert CREDENTIALS_BUT_UID.search("ccxt.binance({'secret': secret})")
    assert not CREDENTIALS_BUT_UID.search('{"type": "prometheus", "uid": "prometheus"}')
    assert not ORDER_CALLS.search("exchange.watch_order_book(symbol)")
    assert not PRIVATE_CALLS.search("def handler(self, private_channel: Any) -> None:")
