# Excluded exchanges

These exchanges have a connector in the code base but cannot be enabled. The
configuration refuses them at startup (`EXCLUDED_EXCHANGES` in `src/arbitrage/config.py`),
and the error message points to this file.

| Exchange | Excluded on | Reason |
|----------|-------------|--------|
| Bitfinex | 2026-11-26 | Its order book messages carry no exchange timestamp |
| Bitstamp | 2026-12-05 | Its trading fees are too high (0.40 % taker) |
| Kraken | 2026-12-05 | Its trading fees are far too high (0.80 % taker) |
| Coinbase | 2026-12-05 | Its trading fees are far too high (0.50 % taker) |
| WhiteBIT | 2026-12-05 | Its stream is unstable |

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

## Kraken and Coinbase

**Decision of the project owner, 2026-12-05:** "the fees are far too high". Both were
added on 2026-12-04 (docs/DECISIONS.md D29) and monitored during the 15-hour run of
2026-12-04 to 2026-12-05.

- **Fees.** Lowest tier, taker: Kraken 0.80 % (Kraken Pro, Tier 1), Coinbase 0.50 %
  (Advanced), against 0 to 0.10 % on the other exchanges (`config/fees.yaml`). With
  the 2 bps rebalancing cost, a 10 bps net opportunity between Kraken and Coinbase needs
  a gross difference of about 142 bps; between Kraken and OKX about 102 bps.
- **What the run showed.** Their links passed the threshold almost only during the
  market fall of 2026-12-04 around 22:46 UTC, when their thin USDC books followed the move
  late (SOL OKX → Kraken up to 557 bps net), and in the half hour after it (`LINK` →
  Kraken). Kraken had the lowest latency of the run (p50 47 ms, p99 241 ms); Coinbase's
  stream arrived more than 1 s late under load, so its books were valid 88.8 % of the
  time. Together they took about half of the engine's CPU (D29).

## Bitstamp

**Decision of the project owner, 2026-12-05 (D32):** excluded "for the same reason as
Coinbase and Kraken: the fees are too high". Bitstamp came back on 2026-12-04 (D29) and
was kept at Strasbourg by D30.

- **Fees.** Lowest tier of the "Unified Fee Schedule" valid from 2026-12-01: taker
  0.40 %, maker 0.30 %. A 10 bps net opportunity needed a gross difference of about
  52 bps against Bullish and 62 bps against OKX or Gate EU.
- **What the runs showed.** Bitstamp lists 4 of the 13 assets in USDC (BTC, ETH, SOL,
  XRP). Its stream was the most regular at Strasbourg: lag p50 19 ms and p99 149 ms,
  books valid 100 % of the time, no reconnection (window of 2026-12-05 11:51 to 13:47
  UTC, D31). In that window none of its 24 pairs reached the threshold.

## WhiteBIT

**Decision of the project owner, 2026-12-05:** instability. During the same run:

- 105 `update_id` gaps (`past_update_id` after a different `update_id`: messages
  missing on the stream), each followed by a session restart, as WhiteBIT's documentation
  asks ("re-subscribe to resync");
- 15 silences of more than 20 s, 7 refused connections (HTTP 502), 9 crossed books;
- 128 reconnections in all, 59 of the gaps between 22:00 and 00:00 UTC (market fall);
  books valid 95.6 % of the time, book age p99 about 70 s.

WhiteBIT's fee page also states that new registrations of EU and EEA residents are
suspended (MiCA) until WhiteBIT EU opens.

## Consequences of the 2026-12-05 exclusions

- `config/config.yaml` lists `bitstamp`, `kraken`, `coinbase` and `whitebit` with
  `enabled: false`; `true` stops the service at startup with a configuration error.
- Their code is kept: the connector profiles and fixes (Bitstamp complete-book channel,
  Kraken checksum, Coinbase `event_time` dating and pacing, WhiteBIT endpoint and
  `update_id` guard), their unit tests (`tests/unit/test_exchange_fixes.py`) and their
  fee entries. The seven-exchange replay fixture holds their data; replays leave them out
  unless asked for, which the configuration then refuses.
- Re-enabling one needs a new decision: lower fees for Bitstamp, Kraken or Coinbase (a
  higher volume tier or a new schedule), a stable stream for WhiteBIT, checked by a new
  live run. Each would also need a server tag (D29).

