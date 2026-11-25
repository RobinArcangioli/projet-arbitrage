"""Recording file format (specification section 6.8).

A recording is a gzip-compressed JSON Lines file: one JSON object per line, in the order
the events happened. ``k`` is the kind of record:

``header``   first line: format version, start times, exchanges, symbols, book depth,
             code revision and ccxt version.
``session``  a connector session (one ccxt instance) started (``e: "start"``) or ended
             (``e: "end"``, with the connector's reason and detail).
``markets``  markets of the watched symbols as ccxt loaded them at the start of a session.
``ws``       one WebSocket frame as ccxt decoded it, before any parsing, with the URL of
             its connection ``c``: ``j`` (JSON value), ``s`` (text) or ``b`` (binary,
             base64).
``rest``     result ``r`` of a REST order book request made by ccxt (initial snapshot of
             Binance and MEXC), or its error ``err``.
``book``     fingerprint ``d`` of the top-N book the connector produced from those frames,
             used to check that a replay rebuilds the same books.
``event``    connector event (connected, disconnected, resync, symbol unavailable).
``footer``   last line: counters (missing when the recorder was killed).

Every record has ``m``, the recorder's monotonic time in ns. Exchange records have ``x``
(exchange) and ``n``, the session number of that exchange, counted from 1.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from arbitrage.clock import Clock
from arbitrage.logs import get_logger
from arbitrage.models import OrderBook

FORMAT_VERSION = 1
SUFFIX = ".jsonl.gz"

Record = dict[str, Any]

_log = get_logger(__name__)


class RecordingError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Header:
    format: int
    start_mono_ns: int
    start_utc_ns: int
    exchanges: tuple[str, ...]
    symbols: tuple[str, ...]
    depth: int
    revision: str
    ccxt_version: str

    def to_record(self) -> Record:
        return {
            "k": "header",
            "m": self.start_mono_ns,
            "format": self.format,
            "u": self.start_utc_ns,
            "exchanges": list(self.exchanges),
            "symbols": list(self.symbols),
            "depth": self.depth,
            "revision": self.revision,
            "ccxt": self.ccxt_version,
        }

    @classmethod
    def from_record(cls, record: Record) -> Header:
        if record.get("k") != "header":
            raise RecordingError("not a recording: the first line is not a header")
        if record.get("format") != FORMAT_VERSION:
            raise RecordingError(
                f"unsupported recording format {record.get('format')!r} "
                f"(this version reads format {FORMAT_VERSION})"
            )
        return cls(
            format=record["format"],
            start_mono_ns=record["m"],
            start_utc_ns=record["u"],
            exchanges=tuple(record["exchanges"]),
            symbols=tuple(record["symbols"]),
            depth=record["depth"],
            revision=record.get("revision", "unknown"),
            ccxt_version=record.get("ccxt", "unknown"),
        )


# -- frames and books -----------------------------------------------------------------


def encode_frame(message: object) -> Record:
    """A decoded WebSocket frame as a JSON-compatible value (``j``, ``s`` or ``b``)."""
    if isinstance(message, bytes | bytearray):
        return {"b": base64.b64encode(bytes(message)).decode("ascii")}
    if isinstance(message, str):
        return {"s": message}
    return {"j": message}


def decode_frame(record: Record) -> object:
    if "b" in record:
        return base64.b64decode(record["b"])
    if "s" in record:
        return record["s"]
    return record["j"]


def book_digest(book: OrderBook) -> str:
    """Fingerprint of the price levels of a book (not of its times)."""
    digest = hashlib.blake2b(digest_size=8)
    for side in (book.bids, book.asks):
        for level in side:
            digest.update(f"{level.price}:{level.amount};".encode())
        digest.update(b"|")
    return digest.hexdigest()


# -- writing --------------------------------------------------------------------------


def _json_default(value: object) -> object:
    if isinstance(value, bytes | bytearray):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)


def dumps(record: Record) -> str:
    return json.dumps(record, separators=(",", ":"), default=_json_default)


class RecordingWriter:
    """Appends records to a gzip JSON Lines file; ``m`` is taken from ``clock``."""

    def __init__(self, path: Path, clock: Clock, *, compresslevel: int = 6) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._clock = clock
        self._file: IO[str] = gzip.open(  # noqa: SIM115 - closed by close()
            path, "wt", encoding="utf-8", compresslevel=compresslevel
        )
        self.counts: Counter[str] = Counter()

    def write_record(self, record: Record) -> None:
        self._file.write(dumps(record) + "\n")
        self.counts[record["k"]] += 1

    def write(self, kind: str, /, **fields: Any) -> None:
        self.write_record({"k": kind, "m": self._clock.monotonic_ns(), **fields})

    def close(self) -> None:
        self._file.close()


def write_records(path: Path, records: Iterable[Record]) -> None:
    """Write records as they are (``m`` included); used to derive test recordings."""
    with gzip.open(path, "wt", encoding="utf-8") as output:
        for record in records:
            output.write(dumps(record) + "\n")


# -- reading --------------------------------------------------------------------------


def iter_records(path: Path) -> Iterator[Record]:
    """Every record of a recording, in order. A file cut short (recorder killed) ends at
    its last complete line, with a warning."""
    with gzip.open(path, "rt", encoding="utf-8") as source:
        line_number = 0
        try:
            for line_number, line in enumerate(source, start=1):  # noqa: B007
                yield json.loads(line)
        except (EOFError, zlib.error, gzip.BadGzipFile, json.JSONDecodeError) as exc:
            _log.warning(
                "recording_truncated", path=str(path), after_line=line_number, error=str(exc)
            )


def read_header(path: Path) -> Header:
    for record in iter_records(path):
        return Header.from_record(record)
    raise RecordingError(f"{path} is empty")


def read_records(path: Path) -> list[Record]:
    return list(iter_records(path))
