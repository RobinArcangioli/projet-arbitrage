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
  `ccxt.ChecksumError`) on Binance or OKX invalidates that book only: ccxt drops it and
  the next `watch_order_book` call takes a fresh snapshot (Binance) or unsubscribes and
  re-subscribes the channel (OKX). More than `max_resyncs_per_minute` gaps on a book
  escalate to a session restart. On the other exchanges ccxt's re-subscription is not
  reliable (Bitfinex keeps the channel open server-side), so a gap restarts the session
  (`GapRecovery` in `connectors/exchanges.py`); see D8.
- Any connection-level problem (network error, silent exchange or book (D9), crossed or
  malformed book, market loading failure) restarts the whole exchange *session*: every book of the
  exchange is invalidated before anything else, the ccxt instance is closed, and a new one
  is created after an exponential backoff with equal jitter (delay in
  `[base/2, base]`, `base` doubling from `reconnect_initial_delay_s` up to
  `reconnect_max_delay_s`). A session that delivered data for `healthy_session_s` resets
  the backoff.
- The first book after a (re)synchronisation may come from the REST snapshot and then
  carries no exchange timestamp.

## D5 — Ports

The engine serves `/health` and `/metrics` on port **8100** (port 8000 is already used on
both the development machine and the test server). All published ports are bound to
`127.0.0.1`.

## D6 — HTTP server

`/health` and `/metrics` are served by `aiohttp`, already a dependency of ccxt, rather
than `prometheus_client.start_http_server` (separate thread, no custom routes).

## D7 — Tests and runs happen on a remote VPS

Decided by the project owner (2026-11-23), overriding the "no remote deployment" exclusion
of the specification (section 2): the stack is deployed and tested on an OVH VPS
(`ubuntu@vps-ovh`, Ubuntu, Docker with Compose v2). The development machine only edits
code and drives the server over SSH; it runs no container and occupies no port.

- `scripts/remote.sh` (wrapped by the `make vps-*` targets) copies the working tree with
  `rsync` (same exclusions as `.gitignore`; the server `.env` is created once with mode
  600 and never overwritten), then runs `docker compose` on the server. The engine port
  stays bound to `127.0.0.1` on the server; `/health` and `/metrics` are read through SSH.
  No firewall rule or group membership was changed on the server: Docker is used through
  `sudo`.
- Offline tests run in the `test` stage of the Dockerfile (`make vps-test`), so the server
  needs nothing but Docker; live tests use the same image (`make vps-test-live`).
- Network-outage tests (`make vps-netcut`) disconnect the engine container from its
  Docker network. The published port is unreachable while the container is disconnected,
  so the status during the outage is read inside the container
  (`python -m arbitrage.healthcheck --print`).
- Consequences found on the server: the image runs Python 3.12.16, on which aiohttp warns
  that `enable_cleanup_closed` is no longer needed (filtered in the pytest configuration);
  and ccxt's 250 ms pause at the end of `close()` is too short for the ~230 ms round trip
  to Binance, leaving TLS sockets open (raised to 1 s, `_CCXT_CLOSE_PAUSE_MS`).
- Latency from the server to Binance (exchange event time to local receipt), measured on
  2026-11-23: p50 ≈ 115 ms, p95 ≈ 240 ms, against p50 ≈ 490 ms from the development
  machine. The server is the reference for latency figures.

## D8 — Order book integrity per exchange

What each exchange documents, and what is checked (sources in
`src/arbitrage/connectors/exchanges.py`, checked 2026-11-23):

- **Binance**: `U == previous u + 1`, checked by ccxt.
- **OKX**: `prevSeqId == previous seqId`, checked by ccxt. The `checksum` field is
  deprecated by OKX ("fixed to 0 and must no longer be used"); it is not checked.
- **Bitfinex**: CRC32 checksum of the top 25 levels after every change, enabled and
  checked by ccxt (`conf` flag 131072).
- **MEXC**: "fromVersion = previous toVersion + 1", which ccxt does not check: a
  `SequenceGuard` checks it on every raw frame, before ccxt applies it. ccxt also aligns
  the REST snapshot wrongly (it drops an aggregated push that straddles the snapshot
  version) and requests only 100 levels; `MexcSpotFixes` follows the documented procedure
  instead (5000-level snapshot, step 5/6 alignment, version = `toVersion`).
- **Bybit** and **Phemex** publish no continuity rule (`u` is only "Update ID",
  `sequence` only "Latest message sequence"); inventing one would be guessing. Their
  books rely on TCP ordering, on snapshots (Bybit re-sends one "if there is a problem on
  Bybit's end"; Phemex every 60 s "for client self-verification"), and on the
  connector's crossed-book and silence checks.

A guard runs inside ccxt's frame handler: on a gap it invalidates the book immediately,
before ccxt applies the frame, then the session is restarted (fresh snapshots).

## D9 — Silence detection on two levels

Books of a quiet market can legitimately stay unchanged for several seconds (OKX
confirms an unchanged book only about every 60 s), while the exchange keeps sending
other frames (other books, heartbeats, pongs). Two timeouts are therefore used:

- `silence_timeout_s` (20 s): no frame at all from the exchange → session restart. It
  exceeds the slowest keep-alive cadence (Bitfinex heartbeats every 15 s; ccxt pings
  Bybit every 18 s).
- `book_silence_timeout_s` (90 s): no update of one book while the exchange is alive →
  session restart.

Neither timeout decides whether a book may be used: that is the freshness rule (D11).
The `arb_book_update_interval_seconds` histogram (`make vps-report`) shows how often each
book stays unchanged beyond `max_book_age_ms` on a quiet market.

## D10 — Market discovery

At every session start the markets are loaded over REST (ccxt `load_markets`, spot only
where ccxt allows the filter) and each configured symbol must resolve to an active spot
market whose base and quote match exactly; otherwise the symbol is skipped and reported
(`symbol_unavailable`). The constraints published by the exchange are kept per market
(`MarketSpec`: precision mode, price and amount precision, minimum amount, minimum cost in
USDT) for the detection engine (milestone 3). Bitfinex expresses price precision in
significant digits (5), the other exchanges as tick sizes.

MEXC's market loading in ccxt also queries the futures API (contract.mexc.com); it is
restricted to spot so that a futures API failure cannot block spot books.

## D11 — Book freshness judged by connection liveness (2026-11-23)

Spec §3.4 requires both books of an opportunity to be fresh: age < `max_book_age_ms`
(1500 ms), measured on local receive time. The rule exists to exclude books whose
connection died silently, since their last prices may no longer be true.

Measured on the VPS (milestone 2), exchanges push a book only when its top levels change,
and some books are quiet. Phemex ETH/USDT and SOL/USDT stayed unchanged for more than
1.5 s in 14 % and 34 % of intervals (up to several seconds) while the same connection
carried Phemex BTC/USDT updates every ~50 ms. Age alone treats these correct, quiet books
as stale, which drops opportunities and makes `/health` flap between `ok` and `degraded`.

Decision (user's choice): a book is fresh when it is `LIVE`, not crossed, and either

- `updated`: it changed within `max_book_age_ms`; or
- `quiet`: every WebSocket connection of its exchange (current session) delivered a frame
  (data, heartbeat, pong) within `max_book_age_ms`, and the book is younger than
  `connectors.book_silence_timeout_s` (90 s).

Otherwise it is `stale` and excluded. The rule is implemented once in
`orderbook/store.py` (`BookStore.freshness` / `is_valid`) and used by `/health`, the
`arb_book_valid` metric and, from milestone 3, the detection engine.

- Liveness is tracked per connection (URL of the ccxt client). ccxt gives each binance
  subscription its own connection (`stream()` in `ccxt/pro/binance.py`), so the exchange
  is considered alive only since the oldest last frame among its connections: one silent
  connection removes the `quiet` allowance for the whole exchange.
- A dead connection still excludes its books within `max_book_age_ms`, as before.
- Remaining risk: a single subscription stopped by the exchange while the connection keeps
  carrying others would be noticed only after `book_silence_timeout_s` (session restart).
  Phemex republishes every book at least every 60 s (snapshot) and OKX about every 60 s
  (empty update), which keeps that limit meaningful.
- `/health` shows each book's `freshness`.

## D12 — Detection engine conventions (2026-11-23)

*Refines specification §3.2–3.5 and §6.3–6.4 where they leave a choice.*

- **Reference amount.** `Q` is the amount that `reference_trade_size_usdt` (before fees)
  buys on the asks of the buy exchange, rounded down to an amount valid on both markets
  (amount step of each; Bitfinex amounts have 8 decimal places, see
  https://docs.bitfinex.com/docs/introduction#amount-precision). The same `Q` is sold on
  the bids of the other exchange. A pair is not evaluable (so below the threshold) when a
  side lacks the depth for `Q` or a market minimum (amount or cost) is not met.
- **Formulas** are those of §3.2 with a conversion rate of 1 and no conversion cost (D1).
  The gross spread is `(sell VWAP − buy VWAP) / buy VWAP` in bps; fees and rebalancing are
  also reported in bps of the buy cost.
- **Maximum profitable size** (§3.3): the asks of A and bids of B are walked together
  while `bid × (1 − fee_B) > ask × (1 + fee_A) × (1 + rebalancing_cost_bps / 10 000)`.
  Rebalancing is part of the marginal cost so that every unit added keeps a positive net
  profit as defined in §3.2. The walk stops at `max_trade_size_usdt` of buy notional, is
  rounded down to valid amounts and is dropped if below a minimum. The result carries its
  full economics and what limited it (`profitability`, `max_trade_size`, `book_depth`).
- **Above the threshold** means: both books valid (D11, not crossed, `LIVE`),
  `net_bps >= min_net_profit_bps` **and** `net_profit_usdt >= min_net_profit_usdt`, both
  bounds inclusive. A book is fresh while its age is strictly below `max_book_age_ms`
  (§3.4), or quiet as described in D11.
- **Time.** An evaluation changes only when one of its books changes or becomes invalid,
  so a value holds until the next evaluation:
  - start: the instant of the first evaluation above the threshold;
  - end ("last instant above"): the instant of the evaluation that went below, or of the
    engine tick that found a book stale without any update (ticks run every 50 ms);
  - dips shorter than `close_grace_ms` are merged into the same opportunity;
  - peak: the highest `net_bps` (the first one on a tie), with its instant;
  - the opportunity is opened (alert 1, milestone 4) once it has lasted
    `min_persistence_ms`. This is checked at every evaluation and at every tick, using the
    recorded instants, so a late tick changes neither the range nor the duration;
  - an opportunity shorter than `min_persistence_ms` emits no event (neither alert nor
    record). It only increments `arb_opportunities_total{outcome="too_short"}`.
- **Event driven.** A book change re-evaluates only the pairs that involve that book:
  10 ordered pairs with six exchanges, out of 90.
- **Never raises.** The engine runs inside the connectors' callbacks. A failure is logged
  (`engine_evaluation_failed`), counted (`arb_engine_errors_total`), and the pair is
  treated as not evaluable.
- **Shutdown.** On stop, the opportunities in progress are closed with reason `shutdown`
  before the connectors stop, while the books are still valid. Their end is the stop
  instant, or the start of the dip in progress. A pending opportunity is discarded.
- **Performance** (§6.4, target below 1 ms per update on average) is measured on every
  update (`arb_engine_update_seconds`). `make bench` / `make vps-bench` replay synthetic
  20-level books on 6 exchanges × 3 symbols.
- **Fees** (§6.3). `config/fees.yaml` holds the lowest-tier taker and maker rates, with
  source URL and verification date. `to_verify: true` marks the rates that could only be
  read from the exchange's public API rather than its fee schedule page (Phemex, MEXC).
  The taker rate applies to both legs. `FeeProvider` is the interface that phase 2 will
  implement with the account's own rates (authenticated API); it is not implemented.
