# Design decisions

Decisions that refine or override the project specification (`PROMPT_PROJET.md`). When
this file and the specification disagree, this file wins for the points listed here.

## D1 — USDT is the single reference currency (2026-11-23)

*Overrides specification §3.2 (conversion rate), §4.2–4.3 (quote families), §6.6
(`cross_quote` column) and the `quotes` / `quote_families` / `cross_family_comparison`
configuration keys of §7.*

- Only strictly identical pairs are compared: `BTC/USDT`, `ETH/USDT`, `SOL/USDT` (the
  same market on both exchanges). There is no cross-quote comparison (USDC, USD), no EUR or
  CHF family and therefore no conversion rate and no `cross_quote_buffer_bps`.
- USDT is the main collateral: every amount is expressed in USDT (trade sizes, thresholds,
  profit and loss, position and portfolio value, phase 2 risk limits).
- Amount settings and columns carry an explicit `_usdt` suffix
  (`reference_trade_size_usdt`, `max_trade_size_usdt`, `min_net_profit_usdt`, ...).
- `reference_currency: USDT` is the only accepted value; the configuration rejects any
  other value and the removed keys.
- The `opportunities` table (milestone 4) has a single `symbol` column (identical on both
  legs) and no `cross_quote` column.
- Phase 2 will value base-asset holdings in USDT at their liquidation value (the bids of
  the `<ASSET>/USDT` book on the exchange where they are held).

## D2 — Exchanges: Bitstamp removed, Bitfinex enabled (2026-11-23)

*Overrides specification §4.1 and the `exchanges` example of §7.*

Retained exchanges: Binance, OKX, Bybit, Phemex, MEXC, Bitfinex — all enabled once their
connectors exist (milestone 2). Bitstamp does not list `SOL/USDT` (checked 2026-11-23)
and was removed. Bitfinex lists all three USDT pairs.

## D3 — Prices arrive from ccxt as floats, converted once to `Decimal`

ccxt parses the exchanges' decimal strings into Python floats (e.g.
`ccxt/pro/binance.py`, `handle_delta` uses `safe_float`). The connector converts each
value with `Decimal(repr(value))`: `repr` gives the shortest string that round-trips to
the same float, which is exactly the original decimal for values with at most 15
significant digits (prices and amounts here have far fewer). All further arithmetic is
done in `Decimal`; floats are never used in financial calculations. A native connector
(milestone 2+, if needed) can parse the strings directly.

## D4 — Recovery model of the ccxt connectors

- A sequence gap or checksum error on one book (`ccxt.InvalidNonce` /
  `ccxt.ChecksumError`) invalidates that book only; ccxt drops it and the next
  `watch_order_book` call re-subscribes with a fresh REST snapshot. More than
  `max_resyncs_per_minute` gaps on a book escalate to a session restart.
- Any connection-level problem (network error, silent stream, crossed or malformed book,
  market loading failure) restarts the whole exchange *session*: every book of the
  exchange is invalidated before anything else, the ccxt instance is closed, and a new one
  is created after an exponential backoff with equal jitter (delay in
  `[base/2, base]`, `base` doubling from `reconnect_initial_delay_s` up to
  `reconnect_max_delay_s`). A session that delivered data for `healthy_session_s` resets
  the backoff.
- The first book after a (re)synchronisation may come from the REST snapshot and then
  carries no exchange timestamp.

## D5 — Local ports

The engine serves `/health` and `/metrics` on port **8100** (host port 8000 is already used
on the development machine). All published ports are bound to `127.0.0.1`.

## D6 — HTTP server

`/health` and `/metrics` are served by `aiohttp`, already a dependency of ccxt, rather
than `prometheus_client.start_http_server` (separate thread, no custom routes).
