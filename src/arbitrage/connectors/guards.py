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


class CoinbaseSequenceGuard:
    """Continuity of ``sequence_num`` on a Coinbase Advanced Trade connection.

    Sources (checked 2026-12-04):
    https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/websocket/level2 --
    ``sequence_num``: "Per-connection message sequence number; use it to detect dropped or
    out-of-order messages";
    https://docs.cdp.coinbase.com/coinbase-app/advanced-trade-apis/websocket/websocket-overview
    -- "Sequence numbers that are greater than one integer value from the previous number
    indicate that a message has been dropped". ccxt 4.5.93 does not check it. Every
    message of the connection counts (subscriptions, heartbeats, l2_data); a session has
    one connection. An out-of-order message is a gap too: level2 updates carry absolute
    quantities, so applying an older one would undo a newer change.
    """

    def __init__(self, exchange: Any) -> None:
        self._last: int | None = None

    def check(self, message: object) -> tuple[str, str] | None:
        if not isinstance(message, dict):
            return None
        sequence = message.get("sequence_num")
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            return None
        previous, self._last = self._last, sequence
        if previous is not None and sequence != previous + 1:
            return "", f"sequence_num {sequence} after {previous}"
        return None


class WhiteBitDepthGuard:
    """Continuity of WhiteBIT ``depth_update`` messages.

    Source (checked 2026-12-04): https://docs.whitebit.com/websocket/market-streams/depth
    -- "Each incremental message's past_update_id matches the previous message's
    update_id"; "A gap between an incremental delta's past_update_id and the stored
    update_id indicates a missed message -- re-subscribe to resync". A full snapshot
    (``params[0]`` true: the first message, then a keepalive after 10 s without update)
    resets the stored ``update_id``: "A keepalive snapshot may carry an update_id greater
    than the last delta's update_id -- this is expected". Messages are
    ``{"method": "depth_update", "params": [is_snapshot, data, market]}``. ccxt 4.5.93
    does not check the ids.
    """

    def __init__(self, exchange: Any) -> None:
        self._last: dict[str, int] = {}

    def check(self, message: object) -> tuple[str, str] | None:
        if not isinstance(message, dict) or message.get("method") != "depth_update":
            return None
        params = message.get("params")
        if not isinstance(params, list) or len(params) < 3 or not isinstance(params[1], dict):
            return "", "depth_update without [is_snapshot, data, market]"
        market_id, data = str(params[2]), params[1]
        update_id = data.get("update_id")
        if not isinstance(update_id, int) or isinstance(update_id, bool):
            self._last.pop(market_id, None)
            return market_id, "depth_update without update_id"
        previous = self._last.get(market_id)
        self._last[market_id] = update_id
        if params[0] is True:
            return None  # full snapshot: the book is replaced
        past = data.get("past_update_id")
        if previous is None:
            return market_id, "depth update before the first snapshot"
        if past != previous:
            return market_id, f"past_update_id {past} after update_id {previous}"
        return None
