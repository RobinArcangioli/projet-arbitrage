"""Stream-continuity checks that ccxt does not perform for some exchanges.

A guard inspects every raw frame of a session (before ccxt processes it) and reports the
market id whose stream has a gap. The connector then invalidates the book at once and
restarts the session, which makes ccxt rebuild the book from a fresh REST snapshot.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol


class SequenceGuard(Protocol):
    def check(self, message: object) -> tuple[str, str] | None:
        """Return ``(market_id, detail)`` if ``message`` breaks the stream sequence."""
        ...


# Builds a fresh guard (empty state) for a new session, given the session's ccxt instance.
GuardFactory = Callable[[Any], SequenceGuard]

_MEXC_DEPTH_CHANNEL = "spot@public.aggre.depth.v3.api.pb@"


class MexcDepthVersionGuard:
    """Version continuity of MEXC spot differential depth pushes.

    Source (checked 2026-11-23): https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/how-to-properly-maintain-a-local-copy-of-the-order-book
    -- "If any push does not satisfy: fromVersion = previous toVersion + 1, you must
    reinitialize." ccxt (pro/mexc.py, ``handle_book_delta``) only drops pushes older than
    the book and never detects a missing one, so the rule is checked here on the stream
    itself, independently of ccxt's snapshot synchronisation.

    Frames are Protocol Buffers (``PushDataV3ApiWrapper``,
    https://github.com/mexcdevelop/websocket-proto); they are decoded with ccxt's own
    decoder (``Exchange.decode_proto_msg``), which yields the documented fields
    ``channel``, ``symbol`` and ``publicAggreDepths.{fromVersion,toVersion}`` (64-bit
    integers rendered as strings).
    """

    def __init__(self, exchange: Any) -> None:
        self._decode: Callable[[bytes], Any] = exchange.decode_proto_msg
        self._last_version: dict[str, int] = {}

    def check(self, message: object) -> tuple[str, str] | None:
        if not isinstance(message, bytes | bytearray):
            return None  # JSON control frames: subscription acks, PONG
        decoded = self._decode(bytes(message))
        if not isinstance(decoded, dict):
            return None
        channel = decoded.get("channel")
        if not isinstance(channel, str) or not channel.startswith(_MEXC_DEPTH_CHANNEL):
            return None
        market_id = str(decoded.get("symbol") or channel.rsplit("@", 1)[-1])
        depths = decoded.get("publicAggreDepths") or {}
        try:
            first = int(depths["fromVersion"])
            last = int(depths["toVersion"])
        except (KeyError, TypeError, ValueError):
            self._last_version.pop(market_id, None)
            return market_id, "depth push without fromVersion/toVersion"
        previous = self._last_version.get(market_id)
        self._last_version[market_id] = last
        if previous is not None and first != previous + 1:
            return market_id, f"depth version gap: fromVersion {first} after toVersion {previous}"
        return None
