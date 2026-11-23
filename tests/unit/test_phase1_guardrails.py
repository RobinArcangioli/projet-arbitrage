"""Phase 1 guardrails: no order-sending code and no private API credentials anywhere."""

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

# ccxt methods that place, modify or cancel orders or move funds (private endpoints).
FORBIDDEN_CALLS = re.compile(
    r"\b(create_(\w+_)?order\w*|edit_order\w*|cancel_(all_)?orders?\w*|withdraw\w*|transfer\w*"
    r"|createOrder\w*|editOrder|cancelOrder\w*)\s*\("
)
# ccxt credential settings.
FORBIDDEN_CREDENTIALS = re.compile(r"""["'](apiKey|secret|password|uid|privateKey)["']\s*:""")


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_no_order_or_credential_code(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not FORBIDDEN_CALLS.search(text), f"order/fund-moving call in {path}"
    assert not FORBIDDEN_CREDENTIALS.search(text), f"exchange credential setting in {path}"


def test_guardrail_patterns_catch_examples() -> None:
    assert FORBIDDEN_CALLS.search("await exchange.create_order(symbol, 'market', 'buy', 1)")
    assert FORBIDDEN_CALLS.search("exchange.create_limit_buy_order(s, 1, 2)")
    assert FORBIDDEN_CALLS.search("exchange.withdraw(code, amount, address)")
    assert FORBIDDEN_CREDENTIALS.search("ccxt.binance({'apiKey': key})")
    assert not FORBIDDEN_CALLS.search("exchange.watch_order_book(symbol)")
