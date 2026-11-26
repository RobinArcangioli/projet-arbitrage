# Excluded exchanges

These exchanges have a connector in the code base but cannot be enabled. The
configuration refuses them at startup (`EXCLUDED_EXCHANGES` in `src/arbitrage/config.py`),
and the error message points to this file.

| Exchange | Excluded on | Reason |
|----------|-------------|--------|
| Bitfinex | 2026-11-26 | Its order book messages carry no exchange timestamp |

## Bitfinex

**Decision of the project owner, 2026-11-26.** Bitfinex sends no timestamp with its order
book data. Some checks that the monitor must make are therefore impossible for this
exchange, so it is excluded.

### What Bitfinex sends

The public book channel of the WebSocket API v2
(<https://docs.bitfinex.com/reference/ws-public-books>) sends a snapshot
`[CHANNEL_ID, [[PRICE, COUNT, AMOUNT], ...]]` and then updates
`[CHANNEL_ID, [PRICE, COUNT, AMOUNT]]`. Neither message has a time field. The other
messages on the channel carry no time either: the heartbeat `[CHANNEL_ID, "hb"]` and the
checksum `[CHANNEL_ID, "cs", CHECKSUM]`.

In the 12-hour run (docs/PHASE1_REPORT.md), the exchange latency histogram had no
Bitfinex series: no Bitfinex book carried a timestamp.

The general WebSocket page (<https://docs.bitfinex.com/docs/ws-general>) lists an
optional `conf` flag, `TIMESTAMP` (32768), described as "Adds a Timestamp in milliseconds
to each received event". This option is not used, for two reasons:

- ccxt 4.5.93 sends only the `OB_CHECKSUM` flag (131072) when it subscribes
  (`ccxt/pro/bitfinex.py`). Using `TIMESTAMP` would require changing how ccxt subscribes
  and parses messages.
- The documentation does not say what this timestamp measures. It could be the time of
  the book change on the exchange or the time the message was sent. Only the first would
  allow the checks below. The project does not rely on an API behaviour that is not
  documented.

### Checks that need a timestamp

- **Delayed stream** (`detection.max_exchange_lag_ms`, docs/DECISIONS.md D18). A book is
  excluded when its update reaches the monitor more than 1 s after the exchange's
  timestamp. Without that timestamp, a late Bitfinex stream cannot be told apart from a
  current one. Its books would look fresh on the local clock while showing the market of
  several seconds earlier. This is exactly how the false positives of 2026-11-26 00:15:49
  came about (MEXC, report §1).
- **Latency per exchange** (specification §13). The time from the exchange event to local
  reception cannot be measured, so the report has no Bitfinex latency.

### Consequences

- `config/config.yaml` lists `bitfinex: { enabled: false }`. Setting it to `true` stops
  the service at startup with a configuration error.
- The monitor kept five exchanges: Binance, OKX, Bybit, Phemex and MEXC. KuCoin was added
  the same day to replace Bitfinex (docs/DECISIONS.md D20): six exchanges, 18 books and
  90 ordered pairs with the three assets of the time (77 books and 380 pairs since the
  thirteen assets of D22).
- The Bitfinex code is kept but not used: the connector profile, the `UST` alias for
  USDT, the checksum handling, and the fee entry in `config/fees.yaml`. This keeps the
  exclusion reversible.
- When an older recording contains Bitfinex data, the replay leaves it out. Asking for it
  explicitly (`--exchanges bitfinex`) fails with the same configuration error.

### Re-enabling Bitfinex

Two conditions would both have to hold:

1. Bitfinex documents a per-update timestamp that is the time of the book change on the
   exchange.
2. The connector requests and parses that timestamp. Its presence must then be verified
   live, as for the other exchanges (`tests/integration/test_exchanges_live.py`).

The entry would then be removed from `EXCLUDED_EXCHANGES`, together with this section,
after a new decision.
