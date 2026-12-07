"""Phase 2 guardrails (docs/DECISIONS.md D38, D39), replacing those of phase 1.

* Private API keys reach ccxt only in ``arbitrage/execution/credentials.py``.
* Private endpoints are called only from ``arbitrage/execution/``.
* Orders are sent only from ``arbitrage/execution/orders.py`` (milestone 2.3), whose
  gateways the application builds in ``app.mode`` ``live`` only (test_app).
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
ORDERS_FILE = "src/arbitrage/execution/orders.py"

# ccxt methods that place, modify or cancel orders (unified names), and private endpoints
# (ccxt implicit methods, Bullish's login).
ORDER_CALLS = re.compile(
    r"\b(create_(\w+_)?order\w*|edit_order\w*|cancel_(all_)?orders?\w*"
    r"|createOrder\w*|editOrder|cancelOrder\w*)\s*\("
)
PRIVATE_CALLS = re.compile(r"\b(private_\w+|private[A-Z]\w*|sign_in|signIn)\s*\(")
# ccxt implicit methods that create, amend or cancel orders (POST, PATCH, DELETE on an
# orders path), e.g. Gate EU's private_spot_post_orders, Bullish's private_post_v2_orders.
ORDER_ENDPOINTS = re.compile(
    r"\bprivate_\w*(post|patch|delete)\w*orders?\w*\s*\("
    r"|\bprivate\w*(Post|Patch|Delete)\w*Orders?\w*\s*\(",
)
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
    if name != ORDERS_FILE:
        assert not ORDER_CALLS.search(text), f"order call outside {ORDERS_FILE}: {name}"
        assert not ORDER_ENDPOINTS.search(text), f"order endpoint outside {ORDERS_FILE}: {name}"
    if not name.startswith(EXECUTION_DIR):
        assert not PRIVATE_CALLS.search(text), f"private endpoint outside {EXECUTION_DIR}: {name}"
    if name != CREDENTIALS_FILE:
        credentials = CREDENTIALS_BUT_UID if name in GRAFANA_UID_FILES else CREDENTIALS
        assert not credentials.search(text), f"exchange credential setting in {name}"


def test_orders_module_sends_only_fill_or_kill_market_orders() -> None:
    text = (REPO_ROOT / ORDERS_FILE).read_text(encoding="utf-8")
    # The two documented order endpoints, nothing that cancels or amends.
    assert set(re.findall(r"private_\w*(?:post|patch|delete)\w*", text)) == {
        "private_spot_post_orders",
        "private_post_v2_orders",
    }
    assert '"type": "market"' in text
    assert '"type": "MARKET"' in text
    assert '"time_in_force": "fok"' in text
    assert '"timeInForce": "FOK"' in text


def test_guardrail_patterns_catch_examples() -> None:
    assert ORDER_CALLS.search("await exchange.create_order(symbol, 'market', 'buy', 1)")
    assert ORDER_CALLS.search("exchange.create_limit_buy_order(s, 1, 2)")
    assert PRIVATE_CALLS.search("await ex.private_spot_post_orders(body)")
    assert PRIVATE_CALLS.search("await ex.privatePostV2Orders(body)")
    assert PRIVATE_CALLS.search("await ex.sign_in()")
    assert ORDER_ENDPOINTS.search("await ex.private_spot_post_orders(body)")
    assert ORDER_ENDPOINTS.search("await ex.private_post_v2_orders(body)")
    assert ORDER_ENDPOINTS.search("await ex.private_spot_delete_orders_order_id(p)")
    assert ORDER_ENDPOINTS.search("await ex.privatePostV2Orders(body)")
    assert not ORDER_ENDPOINTS.search("await ex.private_get_v2_orders_orderid(p)")
    assert not ORDER_ENDPOINTS.search("await ex.private_spot_get_my_trades(p)")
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
