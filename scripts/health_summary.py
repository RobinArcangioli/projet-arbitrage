#!/usr/bin/env python3
"""Summarise a ``/health`` JSON document: overall status, then one line per exchange with
the state of each book (``freshness``, or why it is not valid).

Usage: curl -s http://127.0.0.1:8100/health | python3 scripts/health_summary.py
       (used by ``make vps-netcut``). Standard library only.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def book_text(book: dict[str, Any]) -> str:
    if book.get("valid"):
        return str(book.get("freshness", "valid"))
    if book.get("status") != "live":
        return f"INVALID ({book.get('status')}, {book.get('reason') or 'no data yet'})"
    return f"INVALID ({book.get('freshness', 'stale')})"


def summarise(report: dict[str, Any]) -> list[str]:
    lines = [
        f"status {report['status']}  valid {report['books_valid']}/{report['books_total']}"
        f"  uptime {report['uptime_s']} s"
    ]
    for exchange, data in report.get("exchanges", {}).items():
        age = data.get("last_message_age_ms")
        age_text = "-" if age is None else f"{age:.0f} ms"
        books = "  ".join(
            f"{symbol}: {book_text(book)}" for symbol, book in data.get("books", {}).items()
        )
        lines.append(
            f"  {exchange:<9} {data.get('state', '?'):<10} last frame {age_text:>9}  {books}"
        )
    return lines


def main() -> int:
    raw = sys.stdin.read()
    try:
        report = json.loads(raw)
    except json.JSONDecodeError:
        print(raw.strip() or "no health report received", file=sys.stderr)
        return 1
    print("\n".join(summarise(report)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
