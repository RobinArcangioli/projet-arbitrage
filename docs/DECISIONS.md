# Design decisions

Decisions that refine or override the project specification (`PROMPT_PROJET.md`). When
this file and the specification disagree, this file wins for the points listed here.

## D1 — USDT is the single reference currency (2026-11-23)

*Since 2026-12-04 the reference currency is USDC (D28); the rules below stay, with USDC.*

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

Bitfinex is excluded since 2026-11-26 (D19) and KuCoin was added the same day (D20):
six exchanges are monitored. Since 2026-12-04 (D29) Bitstamp is back, Kraken, Coinbase
and WhiteBIT are added, Phemex and KuCoin are suspended, and each exchange is tagged with
the server that monitors it.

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

*Since D25 (2026-11-30) the default server is a VPS in Singapore, an OVH one since D26
(2026-12-02). The OVH server in France stays available by name (`VPS=ovh`).*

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

- Completed by D21: a market the exchange does not list at all is reported as
  `not_listed` and is not monitored there; inactive or mismatching markets stay
  `symbol_unavailable`.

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
  connection removes the `quiet` allowance for the whole exchange. Since D22, Binance
  uses one connection for all its symbols, as the other exchanges do.
- A dead connection still excludes its books within `max_book_age_ms`, as before.
- Remaining risk: a single subscription stopped by the exchange while the connection keeps
  carrying others would be noticed only after `book_silence_timeout_s` (session restart).
  Phemex republishes every book at least every 60 s (snapshot) and OKX about every 60 s
  (empty update), which keeps that limit meaningful.
- `/health` shows each book's `freshness`.
- Completed by D18: a delayed stream passes both checks, so the lag measured against the
  exchange timestamp is checked as well.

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

## D13 — Telegram alerts (2026-11-23)

*Refines specification §6.5.*

- **Sending never slows detection.** Producers only append to a bounded queue
  (`queue_max_size`; beyond it new messages are dropped and counted). One task sends the
  messages in order, through the Bot API `sendMessage` method
  (https://core.telegram.org/bots/api#sendmessage; text cut to 4096 characters).
- **Telegram limits** (https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this):
  at most one message per second, and at most `max_messages_per_minute` (default 20, the
  limit for a group) in any 60 s window. On HTTP 429 the sender waits
  `parameters.retry_after` seconds (https://core.telegram.org/bots/api#responseparameters)
  and sends the same message again. Network errors and 5xx are retried with a backoff of
  1 s to 30 s. Any other 4xx (wrong token, unknown chat, bot blocked) drops the message,
  logged as `telegram_message_rejected`. A message not sent within `max_message_age_s` is
  dropped. Every outcome is counted in `arb_telegram_messages_total{kind,outcome}`.
- **Anti-spam.** After any close of a pair `(asset, buy exchange, sell exchange)`, alerted
  or not, no opening alert is sent for that pair during `cooldown_s`. An opportunity
  whose opening was not alerted gets no closing alert either. The next opening alert of
  the pair says how many opportunities were not alerted in between. Every opportunity is
  recorded in PostgreSQL all the same (`arb_opportunity_alerts_total{outcome}` counts
  `alerted` and `cooldown`).
- **System alerts** are checked every second:
  - an exchange whose connector is not `connected` for `disconnect_alert_after_s` (30 s);
  - a book of a connected exchange unusable for `book_invalid_alert_after_s` (60 s): gap,
    stale, crossed, and so on. A book of a disconnected exchange is covered by the
    exchange alert;
  - and the recovery of each one alerted.
  Changes found within `system_alert_group_s` (15 s) of the first one share one message.
  A network outage, which the six exchanges notice a few seconds apart, thus sends two
  messages (disconnected, reconnected) instead of twelve (measured with `make vps-netcut`).
- **Service messages:** started (configuration summary, fees to verify), stopping
  (uptime, opportunities closed by the shutdown), and the test message of
  `make telegram-test`.
- **Graceful stop** (SIGTERM, `docker compose stop`; grace period 30 s):
  1. Close the opportunities in progress (reason `shutdown`): their closing alerts and rows
     are queued, as is the pending system group and the stopping message.
  2. Stop the connectors.
  3. Send the queued messages and write the buffered rows, for at most 10 s each, in
     parallel.
  4. Drop what is left (counted), then close the connections.
- **Secrets.** The bot token is part of the request URL. It is registered as a secret:
  every log line is scrubbed of it (`<redacted>`), and the HTTP client loggers are kept at
  WARNING.

## D14 — History in PostgreSQL (2026-11-23)

*Refines specification §6.6.*

- **Schema.** It follows §6.6, adapted to D1:
  - one `symbol` column, the same on both legs;
  - no conversion columns;
  - amounts suffixed `_usdt`.

  Opportunities are rows built around their range and duration: `threshold_bps` and
  `max_net_bps`, a generated `net_bps_range` (`numrange`, both bounds included),
  `started_at`, `ended_at`, `duration_ms`. Each row also keeps the context of the peak:
  - gross, fees and rebalancing in bps;
  - VWAPs, taker fees used and book ages;
  - the maximum profitable size and what limited it.

  A row is written when the opportunity closes. Those still open at shutdown are closed
  with the reason `shutdown`.
- **`spread_samples`**: the net spread at the reference size of every ordered pair, every
  second (`spread_sample_hz`), even below the threshold; NULL when the pair cannot be
  evaluated. All pairs of one sample share the same `sampled_at` (whole seconds of UTC
  time), and an instant is never sampled twice.
  - Pairs are numbered in `spread_pairs` (`smallint`). The view `spread_samples_view`
    restores asset, symbol and exchanges.
  - Measured size: about 51 bytes per sample, so about 400 MB a day for 90 pairs and
    about 12 GB for the default 30 days of retention.
- **Retention.** `spread_samples` is partitioned by UTC day. The engine creates the
  partitions ahead and, every hour, drops the partitions whose whole day is older than
  `spread_samples_retention_days`. A drop is instant and leaves no bloat.
- **Writer.**
  - Producers only append to in-memory buffers. One task writes them every second with
    `COPY`.
  - While PostgreSQL is unreachable, or a statement takes longer than 30 s (frozen
    connection), the rows stay buffered and the writer reconnects with a backoff of 1 s to
    30 s.
  - The buffers are bounded (`max_buffered_spread_samples`, `max_buffered_records`).
    Beyond that the oldest rows are dropped and counted.
  - A batch rejected by PostgreSQL is retried row by row, so only invalid rows are dropped
    (`arb_storage_rows_dropped_total{table,reason}`).
- **Migrations**: numbered SQL files in `src/arbitrage/storage/migrations/`
  (`NNNN_name.sql`). Each is applied once, in its own transaction, at connection time,
  under an advisory lock, and recorded in `schema_migrations`.
- **Summary views**:
  - `opportunity_summary`: per asset and pair of exchanges, count, median and max
    duration, median, p90 and max of `max_net_bps`;
  - `opportunity_summary_by_asset`;
  - `opportunity_max_net_bps_distribution`: 5 bps buckets.

  `make db-summary` / `make vps-db-summary` prints them with the recent samples, the
  connector events and the disk usage.

## D15 — Monitoring with Prometheus and Grafana (2026-11-25)

*Refines specification §6.7 and §8.*

- **Services.** `prometheus` (v3.15.1) and `grafana` (13.3.1) are in the compose profile
  `monitoring`:
  - locally, `make up-monitoring` starts them;
  - the VPS enables that profile by default (`REMOTE_PROFILES=monitoring` in
    `scripts/remote.sh`).

  Both publish on `127.0.0.1` only (`GRAFANA_HOST_PORT`, `PROMETHEUS_HOST_PORT`). From
  the development machine, `make vps-tunnel` forwards them over SSH to `127.0.0.1:13000`
  (Grafana) and `127.0.0.1:19090` (Prometheus). No port is opened on the server.
- **Prometheus.**
  - It scrapes the engine every 5 s; Grafana's data source uses the same interval.
  - It keeps 15 days or 2 GB, whichever limit comes first (`PROMETHEUS_RETENTION_*`).
  - Measured volume: about 700 series, about 20 MB a day.
- **Grafana access.**
  - Only the `admin` user exists; sign-up, anonymous access, analytics and update checks
    are off.
  - `GRAFANA_ADMIN_PASSWORD` is applied by Grafana on its first start only.
  - `make vps-grafana-password` changes the password later. It asks for the new password
    twice, hidden, and sets it through Grafana's API (`PUT /api/user/password`). It then
    rewrites the server `.env`. Nothing is printed.
- **Database access.** Grafana reads PostgreSQL as `grafana_reader`, a role with `SELECT`
  only on the history tables and views. The one-shot service `grafana-db-init` creates
  it and resets its password (`GRAFANA_DB_PASSWORD`) at every start of the profile.
- **Dashboards in code.** `src/arbitrage/monitoring/dashboards.py` generates the two
  dashboards (`make dashboards`). The JSON files in `monitoring/grafana/dashboards/` are
  provisioned read-only:
  - *Arbitrage — live* (Prometheus): exchanges and books, latency, book age,
    reconnections, best net spreads, engine time, opportunities, Telegram, database;
  - *Arbitrage — history* (PostgreSQL): opportunities over the time range, summary per
    asset and pair, distribution of the max net spread, net spread samples, time above
    the threshold, connector events.

  The tests check that:
  - the committed JSON matches the code;
  - every PromQL query uses metrics the engine exposes;
  - every SQL query runs on the real schema (database test).

  `make vps-grafana-check` runs every panel query through Grafana's API
  (`POST /api/ds/query`) on the deployed stack. It also checks the Prometheus targets and
  the health of the data sources.
- The engine exposes the threshold in force (`arb_detection_min_net_profit_bps`), drawn
  on the spread panels.

## D16 — Recording, replay and backtest (2026-11-25)

*Refines specification §6.8, §8 and §9.*

- **What is recorded.** `scripts/record.py` (`make record`, `make vps-record`) runs the
  production connectors and writes, in order, to one gzip JSON Lines file
  (`data/recordings/<UTC time>.jsonl.gz`):
  - every WebSocket frame as ccxt decoded it, before any parsing;
  - the markets and REST order book snapshots ccxt loaded (Binance and MEXC
    synchronisation);
  - the session boundaries;
  - a fingerprint of every book the connector produced (BLAKE2b, 8 bytes, of the price
    levels);
  - the connector events.

  The format is versioned (`format: 1`; `format: 2` since D23 adds KuCoin's connection
  token) and described in `src/arbitrage/replay/recording.py`. The recorder sends no alert and writes nothing to
  the database.
  - Size: about 65 to 75 kB per second for 6 exchanges × 3 symbols, about 250 MB an
    hour.
  - On the server, the recorder runs detached (`docker compose run --detach`, container
    `arbitrage-record-<name>`): an SSH disconnection does not stop it.
    - `make vps-recordings` lists the recordings in progress.
    - `make vps-record-stop` ends them early (SIGTERM: the file is closed with its
      footer).
    - The log and the summary are in `data/recordings/<name>.log`.
  - A recording cut short (recorder killed) is read up to its last complete line.
  - There is no continuous recording: recordings are made on demand (user decision,
    2026-11-25).
- **Replay.** `scripts/replay.py` runs the production classes with no network:
  - the same ccxt classes, connector, dispatcher, book store and detection engine;
  - a mixin gives the ccxt instances replay clients. Each recorded frame goes to ccxt's
    own entry point (`route_message`), so book reconstruction and sequence checks are
    ccxt's, unchanged;
  - the recorded markets and snapshots are returned when the replay reaches the time
    they were received.

  A replay clock follows the recorded times. The engines are ticked every 50 ms of
  replayed time, and the connectors' backoff waits on that clock.

  Sessions follow the recording:
  - a session that ended live ends in the replay as a lost connection;
  - the recorder's own stop (`stopped`) does not end a session;
  - a restart that happens only in the replay reads the rest of the same recorded
    session.

  The replay is deterministic for a given recording and code. Speed: `--speed 0` (as fast
  as possible, the default) or N times real time.
- **Book verification.** Each live book must appear, in order, among the books the
  replay rebuilds. The live connector may skip intermediate states, so the replayed
  sequence may be longer. The report shows `Books: n/n rebuilt identical`. `replay` exits
  with code 1 otherwise, which also detects a ccxt upgrade that parses the same frames
  differently.
- **Backtest.** The replay is a detection backtest. `--thresholds 10 30 0.3%` compares
  several values of `min_net_profit_bps` in one pass, one engine per threshold on the
  shared books. An evaluation does not depend on the threshold, so engines reuse each
  other's evaluation for the same books at the same instant (`SharedEvaluations`).

  The report gives, per threshold and per pair:
  - opportunities, per hour, time open, median and longest duration, best net spread;
  - profit at opening, at the reference size and at the maximum profitable size;
  - the alerts that would have been sent;
  - the best net spread observed per pair, whatever the threshold;
  - the replay's own checks (frames, books, connector incidents).

  `--json FILE` writes the report as JSON. Profits are theoretical: no execution latency,
  liquidity taken by others, balances or transfers.
- **Side effects off by default.** Alerts are only counted. With `--telegram`, the first
  threshold's alerts go to Telegram, each prefixed with `REPLAY · `. Only the tests write
  a replay to a database.
- **Limits.**
  - Timeouts the connectors measure with `asyncio.wait_for` (initial sync, book silence)
    run on real time. A fast replay therefore never triggers them; recorded
    disconnections are replayed from the session records instead.
  - The 1 Hz spread samples are not produced by a replay.
  - Measured speed for 6 exchanges × 3 symbols:
    - on the development machine, about 3 times real time with one threshold and about
      2.7 times with four;
    - on the VPS (2 vCPUs shared with the live engine), about real time.

    The cost is CPU: book conversion and pair evaluation, the same work as live. Long
    recordings are better pulled (`make vps-pull-recording`) and replayed locally, which
    is offline and opens no port.
  - `min_net_profit_usdt` also applies. At the reference size it requires a net spread
    of about 10 bps (5 USDT on 5,000 USDT), so lower thresholds give the same
    opportunities. The report says so.
- **Tests.** `tests/fixtures/recording_6x3_20s.jsonl.gz` (20 s of the six exchanges
  recorded on the VPS on 2026-11-26, after D23; it replaced the 2026-11-25 recording,
  whose Binance frames came from one connection per symbol and which had no KuCoin)
  checks that:
  - every live book is rebuilt identically;
  - a removed Binance update is a sequence gap that resyncs the book;
  - with Binance BTC prices lowered by 2 %, the replay gives exactly one opportunity, two
    Telegram messages and one database row. (Raised by 2 % until D23. In the new
    recording, Binance's 20 best BTC bids held about 4,000 USDT for a moment, less than
    the 5,000 USDT reference size: the pair could not be evaluated and the opportunity
    closed. Lowering the prices uses Binance's asks and OKX's bids instead, which always
    hold more than 5,000 USDT in that recording.)

## D17 — End-to-end verification by a live run (2026-11-25)

*Refines specification §11 (milestone 6) and §12.*

- **Live run instead of staged events** (project owner's choice). The end-to-end check is
  a 12-hour run on the VPS against the live market. No opportunity is simulated and no
  network cut is provoked during the run. Criteria the run does not exercise, such as a
  simulated cut, are covered by earlier measurements and the test suite, and can be
  tested separately afterwards. Results: [PHASE1_REPORT.md](PHASE1_REPORT.md).
- **Run report** (`scripts/run_report.py`, `make vps-run-report START=… END=…`). It runs on
  the Docker host with the standard library only. It reads Prometheus, PostgreSQL
  (`docker compose exec postgres psql`) and the engine logs over the window, so any run
  can be summarised later without redeploying.
  - Counters are summed from their raw samples. A labelled series created inside the
    window (the first opportunity of a pair, the first reconnection of an exchange)
    counts in full; `increase()` would miss its first value.
  - Engine restarts are found as resets of `arb_engine_update_seconds_count`, which the
    engine always exposes. After a restart every series counts from 0 again, even one
    already past its value before the restart.
  - Rate-limit and ban messages are searched in the logs with the wordings of ccxt and
    the exchanges (HTTP 429 and 418, `RateLimitExceeded`, `DDoSProtection`, "rate
    limit", "too many requests/visits").

## D18 — Delayed streams excluded (2026-11-26)

*Completes D11 and specification §3.4. Found in the 12-hour run (PHASE1_REPORT.md §1).*

- **Problem.** At 00:15:40 the MEXC frames kept arriving, but 3.8 to 8.9 s late. The
  MEXC books had been received 0.4 to 0.6 s before, so they passed the freshness rule
  of D11. Their prices were several seconds old, and two false opportunities were
  alerted at 00:15:49. Only the exchange timestamp shows such a delay.
- **Rule.** `detection.max_exchange_lag_ms` (1000 ms). The lag of an update is the
  local UTC receive time minus the exchange timestamp it carries
  (`OrderBook.exchange_latency_ms`). A book that is fresh by D11 becomes `lagging`, and
  is excluded, when either:
  - its last update had a lag above the bound. It stays excluded until an update arrives
    in time, even once the stream has caught up, because nothing proves that it did; or
  - any book of the same exchange received an update with a lag above the bound within
    `max_book_age_ms`. The connection is late, so a quiet book on it may hide changes
    not received yet. Exchanges with several connections are treated as one, as for the
    liveness of D11.
- **Value.** 1 s. During the run, p99 lags were 139 to 388 ms (PHASE1_REPORT.md §3).
  Outside the 00:15:40 event, about 12 updates in 12 hours were above 1 s. The bound
  equals a bucket of `arb_exchange_latency_seconds`, so late updates can be counted
  from the histogram.
- **Updates without a timestamp.** REST snapshots (D4) carry none and are not checked
  themselves; the exchange-wide check still applies to them. An exchange whose book
  messages never carry a timestamp cannot be checked at all, and cannot be enabled
  (D19).
- **First book of a synchronisation** (added by D22). Its own lag is not checked either:
  Phemex's subscription snapshot carries the time of the book's last change, seconds old
  on a quiet market. The exchange-wide check still applies to it, and the next update of
  the book is checked.
- **Clock offset.** The lag includes any offset between the server clock and the
  exchange's clock. A negative lag counts as no lag; `arb_negative_latency` counts
  them (none in the run).
- **Where it shows.** `BookStore.freshness` returns `lagging` and `is_valid` is false.
  The detection engine, `arb_book_valid`, `/health` and the system alerts use
  `is_valid`. `/health` also shows `lag_ms` per book and `lagging` per exchange. A
  book of a connected exchange excluded for longer than `book_invalid_alert_after_s`
  gives the system alert "book unusable (stream late)".

## D19 — Bitfinex excluded (2026-11-26)

*Decision of the project owner. Changes D2.*

Bitfinex sends no timestamp with its order book data, so the checks that need one
cannot be made for it: the delayed-stream check (D18) and the latency per exchange
(specification §13). It is excluded: `EXCLUDED_EXCHANGES` in `config.py` makes the
configuration refuse `bitfinex: { enabled: true }`, and the error message names
[EXCLUDED_EXCHANGES.md](EXCLUDED_EXCHANGES.md). That file gives the reason, the
documentation checked (including the optional `TIMESTAMP` flag, which is not used), the
consequences, and the conditions for re-enabling the exchange.

- The connector code is kept, and still covered by the unit tests, but cannot run. This keeps the exclusion
  reversible.
- When an older recording contains Bitfinex data, the replay leaves it out.
- Five exchanges remained (15 books, 60 ordered pairs) until KuCoin was added (D20).

## D20 — KuCoin added (2026-11-26)

*Decision of the project owner, to replace Bitfinex (D19). Changes D2.*

KuCoin spot is the sixth exchange, through ccxt with public data only. The facts relied
upon, with their sources, are in `connectors/exchanges.py` (profile `KUCOIN`).

- **Order book channel: `/spotMarket/level2Depth50`.** Every push is a complete book of
  the 50 best levels, sent at most every 100 ms when the book changes. It carries
  `timestamp`, documented as "Timestamp of matching-engine last execution", which the
  delayed-stream check (D18) uses. No sequence and no REST snapshot are involved, so no
  gap can occur.
- **Not the incremental channel `/market/level2`.** Its documented calibration starts from
  "Get Full OrderBook", a private endpoint that needs an API key (excluded in phase 1).
  ccxt 4.5.93 also does not check the documented sequence continuity of that channel.
- **Heartbeat.** KuCoin asks for a ping "at least once every pingInterval seconds"
  (18 s) and mentions 9 s "for higher reliability". ccxt pings exactly every
  `pingInterval`, so `fixes.KucoinSpotFixes` halves it to 9 s.
- **Fees.** VIP 0, "Spot Class A" (BTC, ETH and SOL): 0.1 % maker and taker, read on the
  official fee page. From a French location the site suggested KuCoin EU, whose rates
  were not checked. With MEXC at 0.05 %, the cheapest pairs still need about 27 bps of
  gross gap for 10 bps net.
- **Checks before enabling it** (2026-11-26, from the test server):
  - REST and WebSocket reachable; public token without a key;
  - 60 s on the Level 50 channel: lag p50 129 to 146 ms, p99 139 to 233 ms, none
    above 1 s;
  - in the engine: the 18 books valid about 14 s after the start; KuCoin lag p50
    120 ms and p99 212 ms over the first minutes;
  - `make vps-test-live`: books consistent, timestamps present, prices within 1 % of
    the other exchanges.
- **Replay.** The replay fixture was recorded before KuCoin was added. Replays restrict
  themselves to the recorded exchanges, so it still gave 15 books. KuCoin itself could
  not be replayed until D23.

## D21 — Markets not listed on an exchange (2026-11-26)

*Needed by the assets of D22: Bybit does not list `TAO/USDT`. Completes D10.*

A market that an exchange does not list is not monitored on that exchange. This is a fact
about the exchange, not a failure, so it is kept apart from the failures:

- **Recognised at market discovery** (D10, every session start): the symbol is missing
  from the exchange's market list (`MarketNotListedError`). The book gets the reason
  `not_listed`. A market that is listed but inactive, or that is not the expected market
  (other quote, not spot), keeps the reason `unavailable`: a failure, reported as before.
- **What changes for it:**
  - the connector does not watch it. The end of a session leaves its reason in place, so
    it is never reported as disconnected. It is looked up again at every session start,
    so a market listed later is watched from the next session on;
  - `/health` lists it under the exchange's `not_listed`, outside `books`, `books_valid`
    and `books_total`: the status can be `ok`;
  - no `arb_book_valid` series and no resynchronisation are counted for it;
  - no "book unusable" system alert on Telegram;
  - its pairs are not written to `spread_samples`. Otherwise every pair would get a NULL
    sample each second: 10 rows a second for `TAO/USDT` on Bybit;
  - the log line is a `symbol_not_listed` warning, not a `symbol_unavailable` error. The
    `connector_events` row stays, with the reason `not_listed`.
- **Detection** is unchanged. The pairs exist but can never be evaluated, so they never
  open.
- **Live tests.** `tests/integration/test_exchanges_live.py` lists the markets known not to
  be listed (`NOT_LISTED`). It fails when that changes, so that the README stays right.

## D22 — Thirteen assets (2026-11-26)

*Decision of the project owner. Extends the assets of the specification (BTC, ETH, SOL).*

The monitored assets are BTC, ETH, SOL, XRP, BNB, TRX, LINK, TAO, SUI, NEAR, ADA, AVAX
and ARB, each against USDT on the six exchanges.

- **Availability** (ccxt `load_markets` from the test server, 2026-11-26). Every market
  is an active spot market on every exchange, except `TAO/USDT` on Bybit: it is absent
  from `GET /v5/market/instruments-info`, so D21 applies. That gives 77 books and 380
  ordered pairs (30 per asset, 20 for TAO).
- **Fees** (`config/fees.yaml`, checked 2026-11-26):
  - Binance: "Regular User" 0.1 %. None of the 13 pairs is in the "Spot Promotions"
    list (searched coin by coin).
  - OKX: "Regular user" 0.1 % taker. Its zero-fee list has no USDT pair.
  - Bybit: VIP 0 0.1 %. None of the pairs is in a special zone (empty `symbolType`); the
    "Adventure Zone" would cost 0.2 %.
  - Phemex: `defaultTakerFee` 0.001 for the 13 products.
  - KuCoin: all 13 are "Spot Class A", 0.1 %.
  - MEXC: `takerCommission` 0.0005 for 12 symbols. `XRPUSDT` has 0, a zero-fee pair:
    this is a per-market override, marked `to_verify` like the rest of MEXC.
  - With 2 bps of rebalancing, 10 bps net needs about 32 bps of gross gap between two
    exchanges at 0.1 %, 27 bps with MEXC, and 22 bps for `XRP/USDT` with MEXC.
- **Quiet markets on MEXC.** ccxt 4.5.93 asks for the REST snapshot only after 25 pushes
  have been cached (`snapshotDelay`). `TRX/USDT` did not get 25 pushes within
  `initial_sync_timeout_s` (30 s). The timeout then restarted the whole MEXC session every
  30 s, for all 13 books. MEXC's procedure sets no number of pushes to wait for, so the
  profile sets `snapshotDelay` to 0: the snapshot is asked for on the first push. Over 3
  runs, the 13 books were synchronised in 5 to 6 s, and none of the 39 snapshots was older
  than the cached pushes. Step 6 of the procedure would fetch it again if it were.
- **Quiet markets on Binance.** ccxt opened one connection per Binance symbol. A quiet
  market (TRX, ADA, ARB) then has a connection of its own that delivers nothing while its
  book does not change. The D11 allowance needs every connection to be alive, so these
  books were `stale` up to 16 % of the time (TRX). All Binance books were also `lagging`
  3.8 % of the time, with a p99 lag of 510 ms. The profile now sets
  `streamLimits: {spot: 1}`: one connection for every symbol, as on the other exchanges.
  ccxt sends the 13 subscriptions at 4 messages a second, under Binance's limit of 5.
  Over the next 2 minutes, no Binance book was stale or late, and the Binance p99 lag
  fell to 290 ms.
- **Old timestamps in Phemex snapshots.** Phemex's subscription snapshot carries the time
  of the book's last change. On quiet markets that was up to 5.7 s before its receipt,
  while the following updates arrived within 1 s (60 s on the 13 markets, 2026-11-26).
  The lag check of D18 took these books as late until their next update: `ARB/USDT` stayed
  excluded about 20 s after the start, and every Phemex book for 1.5 s. The first book of
  a synchronisation is therefore not judged by its own lag. The next update of that book
  is judged, and so are the updates of the other books on the connection, so a late
  stream is still caught. KuCoin, checked the same way, had no update later than 1 s.
- **Result on the test server.** The 77 books were valid 13.4 s after the start. Over 2
  minutes of `/health` readings every 0.5 s, no book was invalid. `make vps-test-live`
  passed on the 13 assets: books consistent, timestamps present, prices within 1 % across
  exchanges. MEXC publishes a "min order quantity" (`baseSizePrecision`) of 0 for SUI and
  ARB: no minimum quantity, while the minimum order amount (1 USDT) still applies.
- **Load measured on the test server** (2 vCPUs):
  - engine process: 57 % of one core around 13:50 UTC, and 69 % at 475 book updates a
    second around 14:20 UTC (US market open). With 3 assets it was about 14 %;
  - engine time per update: 0.59 ms on average, as with 3 assets (target < 1 ms). Only
    the pairs of the updated book are evaluated;
  - exchange limits: 13 subscriptions per connection everywhere, below the published
    limits (OKX recommends fewer than 30 depth channels; MEXC allows 30 subscriptions;
    KuCoin 400 topics; Binance 1024 streams). Binance snapshots: 13 × weight 50 at each
    start, against a limit of 6000 a minute.
  - Risk: the engine is a single Python process. If the activity doubles, it would need a
    whole core. Late processing then shows up as lag, and D18 excludes the books
    concerned: no false opportunity, but fewer books usable.
- **Storage.** `spread_samples` takes about 53 bytes a sample, so the 380 pairs at 1 Hz
  take about 1.7 GB a day and 52 GB for 30 days. That does not fit on the test server
  (8 GB free). The retention must be chosen for the disk: 2 days since D24.
- **Replay.** The replay fixture was recorded again with one Binance connection. A replay
  matches the recorded frames to the connections that ccxt opens, so the frames of a
  recording made before this change are lost for Binance symbols beyond the first, and the
  report says so. **KuCoin could not be replayed** (a gap since D20, found here). Its
  connection URL carries a token obtained over REST (`bullet-public`), which recordings
  did not hold, so a replay rebuilt no KuCoin book. The fixture recorded then left KuCoin
  out. Fixed by D23.

## D23 — KuCoin in recordings and replays (2026-11-26)

*Completes D16 and D20. Fixes the replay gap found in D22.*

- **Cause.** A KuCoin session starts with a REST request, `POST /api/v1/bullet-public`
  (https://www.kucoin.com/docs-new/websocket-api/base-info/get-public-token-spot-margin).
  Its answer gives the WebSocket endpoint and a public token, and ccxt 4.5.93 connects to
  `<endpoint>?token=...&connectId=public` (`ccxt/pro/kucoin.py`, `negotiate_helper`). The
  recorder kept the frames under that address but not the answer. The replay, which has no
  network, could not build the address, so no KuCoin frame reached ccxt.
- **Recorded since format 2.** The answer of the token request is written as a `token`
  record of its session, before the session's frames. The recorder and the replay
  override ccxt's `public_post_bullet_public`. ccxt calls it under its camelCase alias
  `publicPostBulletPublic`, and its `Exchange.__init__` points that alias at the
  snake_case method of the class, so overriding the camelCase name had no effect.
- **Replayed.** A replayed KuCoin instance gets the recorded answer at the time it was
  received, and ccxt builds the same address. If ccxt asks again in the same session
  (expired token), it gets the session's next `token` record. An instance that the replay
  restarted on its own gets the latest one, so it reads the address the recording goes on
  with. The replay also opens the instance in `load_markets`, as the REST request of a
  live run does: ccxt's `spawn` needs the event loop, and KuCoin's token request is
  spawned before any WebSocket client exists.
- **The token.** It is public (no account, no API key) and valid 24 hours. It was
  already in every recorded KuCoin frame's address, so recordings hold nothing new that
  is secret.
- **Older recordings.** Format 1 is still read. KuCoin is left out of its replays with a
  warning (`replay_exchanges_without_token`), and asking for it explicitly is refused
  with a clear error.
- **Result.** `tests/fixtures/recording_6x3_20s.jsonl.gz` (format 2, six exchanges ×
  BTC, ETH, SOL, 20 s) replays with its 18 books rebuilt identical to the live run,
  KuCoin included. The KuCoin recording of 2026-11-26 14:13 UTC (format 1, BTC/USDT),
  given the token answer rebuilt from its address, also replayed identically: 122 books
  out of 122.

## D24 — Two days of spread samples, history emptied (2026-11-26)

*Decision of the project owner. Refines D14 (retention) after the storage measure of D22.*

- **Retention.** `storage.spread_samples_retention_days` is 2 (it was 30). The sampling
  rate stays at 1 Hz, as the specification requires. A day is dropped once it is older
  than the retention, so the current day and the 2 days before are kept: at most about
  5.1 GB for the 380 pairs. The test server had 7.3 GB free with 1.15 GB of samples;
  30 days (52 GB) would have filled its disk in about 4 days.
- **History emptied.** The owner asked for the database to be emptied, without an
  export: "nous aurons d'autres tests". The rows of `opportunities`, `spread_samples`,
  `spread_pairs` and `connector_events` from the milestone 5 tests and the 12-hour run
  (2026-11-23 to 2026-11-26) were deleted on the test server, with the engine stopped.
  The schema, the migrations and the Grafana read-only role were kept. The run's
  figures remain in docs/PHASE1_REPORT.md, which was written from that data.

## D25 — Singapore server, servers chosen by name (2026-11-30)

*Decision of the project owner. Refines D7. Since D26 (2026-12-02) `sg` is another VPS,
which runs the whole stack.*

- **Singapore VPS.** The owner rented a VPS in Singapore to reduce the latency to the
  exchanges. Since 2026-11-30 it runs the live monitor: `ubuntu@vps-sg`, Ubuntu 24.04,
  2 vCPU, 909 MiB RAM and 4 GB swap. Latency is judged from the figures the live run
  measures, not from ad hoc tests.
- **Light stack.** On the OVH server the whole stack used about 1.1 GB: engine 310 MiB,
  PostgreSQL 330, Grafana 350, Prometheus 70. The Singapore VPS has about 530 MiB free
  once Docker runs. The owner chose to run only the engine and PostgreSQL there, without
  Prometheus and Grafana (`REMOTE_PROFILES` empty). `vm.swappiness` is 10, so the swap
  only serves under real memory pressure. After the start the engine used about
  310 MiB, with 235 MiB still free.
- **OVH kept.** The stack on `ubuntu@vps-ovh` was stopped (`docker compose stop`) so that
  the Telegram alerts are not sent twice. Its containers, volumes and `.env` are kept, and
  it can be used again at any time.
- **Servers by name.** Each server is a file `servers/<name>.env` (`REMOTE_HOST`,
  `REMOTE_PROFILES`). `scripts/remote.sh` uses `VPS=<name>` when it is given, otherwise
  the name saved in `.vps` by `make vps-use`, otherwise `sg`. Every command first prints
  the server it acts on. Adding a server is adding a file, and an environment variable
  still wins over the file.
- **Consequences.** `vps-run-report`, `vps-grafana-*` and `vps-tunnel` need Prometheus and
  Grafana, so they only work on `ovh`. Each server keeps its own `.env` and its own
  history: the Singapore database started empty on 2026-11-30.

## D26 — New Singapore server, whole stack (2026-12-02)

*Decision of the project owner. Refines D25.*

- **First Singapore VPS dropped.** The VPS of D25 was a burstable Amazon instance. Once
  its CPU credits were spent, about 80 % of its CPU time was stolen by the hypervisor. The
  share of evaluable books fell from about 75 % in the first hour to 8–22 %, then to
  0.5 %, and the measured latencies were several times those of the OVH server. That run
  is not usable to judge latency. The owner destroyed the instance; it is no longer a
  server.
- **New Singapore VPS.** An OVH VPS in Singapore: Ubuntu 26.04, 4 vCPU, 7.6 GiB RAM,
  72 GB of disk, Docker Engine from Docker's apt repository. It keeps the name `sg` and
  the SSH destination `ubuntu@vps-sg`, an SSH alias of the development machine that now
  points to it. No CPU time was stolen at the start (0 % over 10 s, under load).
- **Whole stack.** It runs the engine, PostgreSQL, Prometheus and Grafana
  (`REMOTE_PROFILES=monitoring`), about 650 MiB at the start. `vps-run-report`,
  `vps-grafana-*` and `vps-tunnel` work again on the default server.
- **Unchanged.** `sg` stays the default. The OVH server in France stays stopped and
  available (`VPS=ovh`). The new server's `.env` is a copy of the OVH one; its database
  started empty on 2026-12-02.

## D27 — Phase 2: real orders and automated transfers on one link (2026-12-02)

*Decision of the project owner, at the end of the phase 2 preparation meeting. Overrides
specification §1 (phasing) and §10; the specification was updated to match. Full roadmap:
[PHASE2_ROADMAP.md](PHASE2_ROADMAP.md).*

- **Goal.** Phase 2 validates real execution and measures it: fills, detected against
  realised spread, order latency, real fees, cost and delay of transfers. Profit is
  secondary.
- **Real orders from the start.** No `paper` mode and no intermediate stage: the modes are
  `alert_only` and `live`. Real execution, which the specification placed in phase 3, is
  part of phase 2; phase 3 is now scaling up and more links.
- **One link, both directions:** `TAO/USDT` between MEXC and KuCoin, with a generic engine
  (link, exchanges, sizes, networks and addresses are configuration).
- **Capital and positions.** 200 USDT per exchange (100 USDT and about 100 USDT of TAO),
  positions of 50 USDT, several positions per opportunity while the book and the capital
  allow.
- **Automated transfers.** When the USDT or the TAO of one exchange falls below one
  position, two withdrawals restore the initial split; trading resumes once the funds are
  credited.
- **Withdrawal rights.** The specification's "trading right only, never a withdrawal
  right" is replaced by: dedicated keys with trading and withdrawal rights, restricted to
  the server's IP; withdrawals limited by each exchange's address whitelist to the deposit
  addresses of the other exchange; amounts capped by the engine; a transfer fee budget.
- **Threshold.** Net ≥ 10 bps at the position size, trading fees included; the real
  transfer cost is excluded from the threshold and capped separately. The overall result
  is expected to be negative at this size.
- **Activation.** Only the project owner switches on real orders and transfers. No trade
  on MEXC after 2026-12-29.

## D28 — USDC is the single reference currency (2026-12-04)

*Decision of the project owner. Replaces the currency of D1; the other rules of D1 stay.*

- **USDC everywhere, USDT nowhere.** Only identical `<ASSET>/USDC` pairs are compared, and
  every amount is in USDC (trade sizes, thresholds, profit). Settings and columns carry the
  `_usdc` suffix (`reference_trade_size_usdc`, `min_net_profit_usdc`, ...), and
  `reference_currency: USDC` is the only accepted value. EUR markets are never used.
- **A missing USDC market removes the link.** When an exchange does not list
  `<ASSET>/USDC`, that market is not monitored there, its pairs are not sampled and no
  arbitrage of that asset involves that exchange (the `not_listed` rule of D21). For
  example Kraken does not list `ARB/USDC`.
- **USDC and USDT books are never compared.** On 2026-12-04 USDC/USDT traded about
  1.0009: comparing the two quotes would show gaps that are only that rate.
- **History.** Migration `0002_usdc_reference.sql` renames the four amount columns of
  `opportunities` (`min_net_profit_usdc`, `reference_size_usdc`,
  `net_profit_usdc_at_max`, `max_profit_usdc`). Rows written before it hold USDT amounts;
  their `symbol` (`BTC/USDT`) names the currency, as the table comment says.
- **Fees** are the rates of the USDC pairs (`config/fees.yaml`, all checked
  2026-12-04). Binance has a "USDC Promo" taker rate of 0.095 % on the 13 pairs; MEXC
  charges nothing on them (exchangeInfo, to verify on the account).
- **Coinbase.** Its documentation states that "-USDC product IDs ... return the same data
  as the matching -USD product": the USDC books of Coinbase are its USD books.
- **Replay fixture.** `tests/fixtures/recording_7x3_20s.jsonl.gz`: 20 s of the seven
  Strasbourg exchanges, BTC, ETH and SOL in USDC, recorded on 2026-12-04. Its known
  scenario buys on Binance and sells on MEXC: OKX's 20 best `BTC/USDC` asks held less
  than the 5,000 USDC reference size half of the time, so a pair with OKX does not stay
  evaluable. USDC books are thinner than USDT books on some exchanges.
- **Not changed here.** The phase 2 roadmap (D27, [PHASE2_ROADMAP.md](PHASE2_ROADMAP.md))
  still names `TAO/USDT` and KuCoin; the project owner updates it.

## D29 — Exchanges tagged by server; Bitstamp, Kraken, Coinbase and WhiteBIT (2026-12-04)

*Decision of the project owner. Changes D2, D20, D25 and D26. Since 2026-12-05 (D30),
Kraken, Coinbase and WhiteBIT are excluded and Binance and MEXC are tagged Singapore:
Strasbourg monitors OKX and Bitstamp.*

- **Server tags.** The configuration lists the servers (`servers:` name → label) and tags
  each exchange with one (`server:`). A process monitors the exchanges tagged with its
  server: `ARB_SERVER`, which `scripts/remote.sh` sets to the `VPS` name for the engine,
  the tests and the tools. Without `ARB_SERVER` (local tests, replays) every enabled
  exchange is used. An enabled exchange needs a tag, and a tag must name a listed server.
- **Strasbourg (`ovh`):** Binance, OKX, MEXC, Bitstamp, Kraken, Coinbase and WhiteBIT.
  **Singapore (`sg`):** Bybit. **Suspended:** Phemex and KuCoin (`enabled: false`, too
  little interest; their connectors stay and are tested). **Not added:** Bitvavo.
  **Bitstamp returns:** D2 removed it for its missing `SOL/USDT`; it lists `SOL/USDC`.
- **Telegram.** Each server alerts on its own exchanges, its label at the head of every
  message (`[Strasbourg] ...`). The tags make the perimeters disjoint, so no alert is sent
  twice.
- **Sampling** covers the active links only: the exchanges of the server and the markets
  they list (D21). Strasbourg: 76 books, 380 ordered pairs, about 1.7 GB a day, at most
  about 5.1 GB with the 2-day retention (D24).
- **Singapore not redeployed.** It still runs the revision of D26 (six exchanges, USDT)
  until the owner decides. Every `vps-*` command for Strasbourg needs `VPS=ovh`.
- **New connectors** (facts and sources in `connectors/exchanges.py`, `fixes.py`,
  `guards.py`):
  - *Bitstamp:* the `order_book_<market>` channel, one full book of 100 levels per
    message (ccxt only implements the diff channel). Bitstamp documents crossed books that
    "self-correct within the next message": such a book is invalidated until the next
    message instead of restarting the session (`crossed_book_self_corrects`; more than
    `max_resyncs_per_minute` of them still restart it).
  - *Kraken:* WebSocket v2, depth 25, books truncated to it; snapshots dated; the CRC32
    checksum verified on every message (ccxt disables it: its floats lose the zeros the
    checksum needs, restored from the pair's decimals). No mismatch in 18,000 updates
    before deployment.
  - *Coinbase:* level2 at full depth; updates dated by their engine `event_time`, not the
    send time; `heartbeats` subscribed so that quiet books stay usable; subscriptions
    paced at 4 a second (limit 8 a second per IP); `sequence_num` continuity checked.
  - *WhiteBIT:* the current endpoint `wss://wss.whitebit.com/ws` (ccxt's is deprecated
    and refused from 2027-03-01); books truncated to the 100 subscribed levels;
    `update_id` / `past_update_id` continuity checked.
- **Fees** (taker, lowest tier, `config/fees.yaml`): Bitstamp 0.40 %, Kraken 0.80 %,
  Coinbase 0.50 %, WhiteBIT 0.10 %. WhiteBIT's fee page also states that new
  registrations of EU and EEA residents are suspended (MiCA) until WhiteBIT EU opens.
- **Replays of Coinbase.** Its events carry the `-USD` product id; a recording only holds
  the watched `-USDC` markets. The product id is resolved with the `-` delimiter, which
  gives the same `BTC/USD` symbol as the live markets, so that ccxt's
  `try_resolve_usdc` serves the USDC book in both.
- **CPU.** The engine runs on one core. With the seven Strasbourg exchanges it used 90 to
  95 % of it on the Strasbourg server (2 vCPUs, shared with another project). Measured on
  the server, each connector alone: Kraken 29 % of a core (about 750 messages a second),
  Coinbase 21 % (full-depth books), MEXC 9 %, Binance 8 %, OKX 6 %, WhiteBIT 5 %, Bitstamp
  3 %. Two costs of the new connectors were cut without changing their results: the
  Kraken checksum formats the numbers without `Decimal` when `repr` already has the
  digits (identical on 900,000 random values), and Coinbase parses each distinct
  `event_time` of a message once. The new metric `arb_event_loop_delay_seconds` measures
  how late the event loop wakes a 250 ms timer: the wait of a received frame while the
  engine is busy, which is part of the measured exchange latency. `run-report` shows it.
- **Live run** (Strasbourg, 2026-12-04 18:30 → 2026-12-05 09:52 UTC, 15 h 22 min, no
  engine restart; `make vps-run-report VPS=ovh START=2026-12-04T18:30:00Z
  END=2026-12-05T09:52:39Z`):

  | Exchange | Latency p50 / p95 / p99 | Books valid | Reconnects |
  |---|---|---|---|
  | Kraken | 47 / 161 / 241 ms | 99.99 % | 0 |
  | Bitstamp | 53 / 193 / 308 ms | 100 % | 0 |
  | WhiteBIT | 102 / 302 / 518 ms | 95.6 % | 128 (105 `update_id` gaps, 15 silences, 7 HTTP 502) |
  | Coinbase | 106 / 391 / 1184 ms | 88.8 % | 0 (stream later than 1 s under load, D18) |
  | MEXC | 165 / 260 / 332 ms | 99.9 % | 6 |
  | Binance | 173 / 356 / 3187 ms | 95.6 % | 3 (stream late on 2026-12-05 08:00-09:52, p99 over 5 s) |
  | OKX | 177 / 296 / 371 ms | 100 % | 0 |

  Event loop delay: mean 17 ms, p50 9 ms, p99 114 ms; it stayed under 160 ms (p99 per
  hour) while the Binance and Coinbase delays above reached 5 s, so those were not the
  engine's. 1,311 opportunities recorded, 175 alerted. A market fall around 22:46 UTC
  (SOL from about 63 to 53 USDC) gave 731 of them between 22:40 and 23:30, the largest
  on the thin USDC books of Kraken and Coinbase (SOL OKX → Kraken up to 557 bps net).
  Outside that window most opportunities involve MEXC, which charges no fee on these
  pairs: `TAO` Binance → MEXC 294 (median peak 17 bps net), `ADA` Binance → MEXC 45,
  `TAO` OKX → MEXC 32; and `LINK` MEXC/Binance → Kraken 148 between 23:30 and 00:00.
  Bitstamp took part in 6 opportunities.

## D30 — Strasbourg keeps OKX and Bitstamp (2026-12-05)

*Decision of the project owner, after the run of D29. Changes D29. Since D31 Strasbourg
also monitors Bullish and Gate EU.*

- **Excluded:** Kraken and Coinbase, "the fees are far too high" (0.80 % and 0.50 %
  taker); WhiteBIT, instability. They join Bitfinex in `EXCLUDED_EXCHANGES`: the
  configuration refuses them. Reasons, run figures and the code kept:
  [EXCLUDED_EXCHANGES.md](EXCLUDED_EXCHANGES.md).
- **Binance and MEXC off Strasbourg:** "neither is authorised under MiCA in Europe".
  Their tag moves to Singapore (`sg`), like Bybit: the Strasbourg server no longer
  monitors them, and the Singapore server will when it is redeployed (it still runs the
  revision of D26).
- **Strasbourg (`ovh`) now monitors OKX and Bitstamp.** Bitstamp lists 4 of the 13 assets
  in USDC (BTC, ETH, SOL, XRP): 17 books (13 on OKX, 4 on Bitstamp) and 8 ordered pairs.
  OKX's other 9 markets stay monitored, without a pair. Samples: about 37 MB a day.
- **Singapore (`sg`):** Binance, MEXC and Bybit. Stopped on 2026-12-05 at the owner's
  request (its alerts cluttered the Telegram channel): `docker compose stop`, data kept,
  still on the revision of D26.
- **Replays** of the recordings that hold Kraken, Coinbase or WhiteBIT leave them out
  (D19): the replay fixture gives 12 books (Binance, OKX, MEXC, Bitstamp × 3 assets).

## D31 — Bullish and Gate EU at Strasbourg (2026-12-05)

*Decision of the project owner ("Ajouter les deux"), after a search for exchanges that are
authorised under MiCA and charge reasonable fees. Adds to D30.*

- **Rule:** Strasbourg monitors exchanges authorised under MiCA (ESMA interim register,
  https://www.esma.europa.eu/esmas-activities/digital-finance-and-innovation/markets-crypto-assets-regulation-mica)
  whose fees are reasonable. Candidates not taken: Gemini (0.40 % taker), KuCoin EU
  (`api.kucoin.eu` answered 403 from Strasbourg), Crypto.com (no USDC market), Bybit EU
  (API for broker applications only), One Trading and Blockchain.com (few USDC markets).
- **Bullish** (Bullish Europe GmbH, BaFin). Fees (config/fees.yaml): taker 0.5 bps on the
  "standard markets", 2 bps on the "token markets" (LINK, SUI, NEAR, AVAX; maker rebate
  1.5 bps), "Individual" schedule. Bullish Europe trades on Bullish's single order book.
  Stream: ccxt's `bullish`, topic `l2Orderbook`: a complete book (top 100) in every
  message, dated by the exchange (`timestamp`); no fix needed. Bullish lists 10 of the 13
  assets in USDC, of which 3 are not monitored:
  - LINK/USDC and NEAR/USDC had an empty book, unchanged for 37 h and 80 h: a book that
    never changes would end the session every `book_silence_timeout_s` (90 s);
  - ADA/USDC is an inactive market: counted as an unusable book, with an error at every
    connection.

  New setting `exchanges.<id>.skip_assets` (`bullish: [LINK, NEAR, ADA]`): these markets
  are handled as not listed (D21), so no pair involves them and no alert is sent. The
  recording and replay tools keep the setting, restricted to the assets they use. Seven
  books: BTC, ETH, SOL, XRP, TRX, SUI, AVAX (AVAX held 3 levels per side, SUI about 13).
- **Gate EU** (Gate Technology Ltd, MFSA). Fees: 0.10 % taker and maker (VIP 0); the API's
  per-pair `fee` "0.2" is documented as deprecated. Its order books are its own, not
  gate.com's (other update ids and prices), and thinner: 10 to 20 levels per side, 0.03 to
  2.5 BTC per level on BTC/USDC. All 13 assets are listed in USDC. Stream: ccxt's
  `gateeu` class (EU hosts) with `fixes.GateEuSpotFixes`: channel `spot.order_book`, a
  complete top 20 in every message, pushed only when the book changes, instead of ccxt's
  `spot.order_book_update` aligned on a REST snapshot. Measured from Strasbourg, that
  snapshot was older than the first update received in 11 of 34 requests (11 of the
  first 13), and ccxt gives the connection up after three immediate attempts.
- **Strasbourg (`ovh`) now:** OKX 13, Bitstamp 4, Bullish 7, Gate EU 13: 37 books and 78
  ordered pairs (samples: about 360 MB a day). Gross difference needed for the 10 bps
  net threshold: about 22 bps between Bullish and OKX or Gate EU, 32 bps between OKX and
  Gate EU, 52 bps between Bullish and Bitstamp, 62 bps between Bitstamp and OKX or Gate
  EU.
- **Checks on 2026-12-05:** local CI and the live exchange tests from Strasbourg pass; all
  37 books valid after deployment; a 20 s recording of the four exchanges (BTC, ETH, SOL)
  replays with 12 of 12 books identical to the live run. `recording_6x3_20s.jsonl.gz`
  (unused since D29) was removed with the owner's agreement; the four-exchange fixture
  that replaces it is the recording of D32.
- **First live window** (2026-12-05 11:51:48 to 13:47:31 UTC, `make vps-run-report`):
  - lag p50/p99: Bitstamp 19/149 ms, Gate EU 118/575, OKX 129/248, Bullish 200/1,252;
  - books valid: Bitstamp 100 %, OKX 99.4 %, Bullish 97.7 % (4 closures by the server,
    code 1006; lag p99 above the 1 s limit), Gate EU 93.9 %: its stream stopped seven times for
    more than 20 s, once for about 2 minutes (13:10 to 13:12), and closing the stalled
    connection timed out;
  - Bullish's top 20 levels hold little: 1,000 USDC on BTC/USDC, 660 on ETH/USDC, 3,100
    on SOL/USDC, against 455,000, 30,000 and 16,000 USDC in its top 100. Its pairs had a
    net spread at the 5,000 USDC reference size only 3 to 4 % of the time (OKX and
    Gate EU pairs: 85 to 93 %). In the fixture, 14 of its 18 pairs are never evaluable;
  - 50 opportunities recorded, 46 between OKX and Gate EU (BTC, ETH, SOL, NEAR; up to
    47 bps net; at most 24 USDC of profit at the reference size and 130 USDC at the best
    size, limited by the books' depth), most of them during a fall of BTC from 42,550 to
    41,200 USDC (12:46 to 12:57) when Gate EU's BTC quotes stayed 10 to 27 bps above
    OKX's; 4 BTC Bullish→OKX;
  - engine: 203 book updates a second, 258 µs per update on average, event loop delay
    p99 126 ms; 34 % of a core at the end of the window.

## D32 — Bitstamp excluded, Bybit EU at Strasbourg, a 2-day run (2026-12-05)

*Decisions of the project owner, after the first window of D31. Changes D30 and D31.*

- **Bitstamp excluded** "for the same reason as Coinbase and Kraken: the fees are too
  high" (0.40 % taker). It joins them in `EXCLUDED_EXCHANGES`; its code is kept
  ([EXCLUDED_EXCHANGES.md](EXCLUDED_EXCHANGES.md)).
- **Bybit EU added** (Bybit EU GmbH, authorised by the Austrian FMA under MiCA on
  2025-05-28, ESMA register). It had been set aside in D31 because Bybit's guide says the
  EU API "only support[s] "Connect to Third-Party Applications" feature for API broker
  user": this concerns API keys (orders, phase 2), not the public books.
  - Stream: ccxt's `bybiteu` class, `wss://stream.bybit.eu/v5/public/spot`, topic
    `orderbook.50.<symbol>` as for Bybit (snapshot then changes, no published continuity
    rule). The WebSocket page lists no EU host among its regional hostnames; from
    Strasbourg the 12 books were served for 2 minutes, lag p50 116 ms and p99 121 ms,
    each book updated at least every 6 s.
  - Its books are its own, not bybit.com's: other prices at the same moment, and far more
    depth (BTC/USDC: about 1.9 million USDC in the 20 best asks, against about 20,000 on
    bybit.com).
  - Markets: 12 of the 13 assets in USDC, all but TAO.
  - Fees: 0.25 % for maker and taker orders, VIP 0 of the "single unified fee structure"
    in force since 2026-10-05 (0.20 % from 250,000 EUR of assets). A 10 bps net
    opportunity needs about 47 bps gross against OKX or Gate EU and 38 bps against
    Bullish: higher than the other Strasbourg exchanges, lower than Bitstamp.
- **Bullish depth:** not changed. Its pairs stay seldom evaluable at the 5,000 USDC
  reference size (D31); the priority is the Strasbourg run.
- **Strasbourg (`ovh`) now:** OKX 13, Bullish 7, Gate EU 13, Bybit EU 12: 45 books and
  116 ordered pairs (samples: about 530 MB a day, at most about 1.6 GB with the 2-day
  retention; 22 GB free on the server).
- **Replay fixture:** `tests/fixtures/recording_4x3_20s.jsonl.gz` is a 20 s recording of
  these four exchanges (BTC, ETH, SOL), 2026-12-05 14:08 UTC: its 12 books replay
  identical to the live run; 15 of the 18 Bullish pairs are never evaluable in it. In the
  seven-exchange fixture, replays now leave Bitstamp out too (9 books).
- **2-day run:** with the alert amounts of D33, from the engine start given there. The
  Singapore server is stopped (D30).

## D33 — Alert amounts divided by 10 (2026-12-05)

*Decision of the project owner: "divide by 10 the minimum amounts that trigger an alert;
the minimum gain must be 0.5 on 500 USDC". Changes the values of D12, not its rules.*

- `detection.reference_trade_size_usdc`: 5,000 → **500** USDC; `min_net_profit_usdc`:
  5 → **0.5** USDC. `min_net_profit_bps` stays at 10: 0.5 USDC on 500 USDC is the same
  10 bps, so the threshold in bps is unchanged and the USDC threshold does not raise it.
  `max_trade_size_usdc` (50,000, the cap of the maximum profitable size) is not a trigger
  and is unchanged.
- Every value at the reference size follows: the net spread of alerts, records and
  samples is computed for 500 USDC bought, closer to the best prices; an opportunity
  shows profits ten times smaller at the reference size. The maximum profitable size is
  computed as before.
- Thinner books become evaluable: in the four-exchange fixture every ordered pair now has
  a net spread (36 of 36; 21 at 5,000 USDC), Bullish's included.
- Tests follow the shipped values (config, replay scenario: "net +2.01% | +10.04 USDC on
  500 USDC").
- **2-day run (D32):** engine started on 2026-12-05 at 14:16:39 UTC with these values,
  45 of 45 books valid after 10 s. Report at the end:
  `make vps-run-report VPS=ovh START=2026-12-05T14:16:39Z`.

## D34 — TRX dropped after the 2-day run (2026-12-07)

*Decision of the project owner after the 2-day run of D32 and D33: "exclude TRX entirely
from all exchanges; this asset does not give enough opportunities". Changes the asset list
of D22.*

- **The run:** 2026-12-05 14:16:39 → 2026-12-07 12:24:18 UTC (46 h 07 min), no engine
  restart.

  | Exchange | Connected | Reconnects | Lag p50 / p99 | Books valid |
  |---|---|---|---|---|
  | OKX | 100 % | 0 | 131 / 223 ms | 99.99 % |
  | Bybit EU | 99.97 % | 6 | 112 / 176 ms | 99.95 % |
  | Bullish | 99.99 % | 3 | 183 / 349 ms | 99.88 % |
  | Gate EU | 99.07 % | 592 | 112 / 352 ms | 97.7 to 98.9 % |

  - Opportunities: 259 recorded (237 more too short to be recorded), 159 alerted, 100
    held by the cooldown; net profit about 1 to 3.5 USDC at the 500 USDC reference size.
    Gate EU is in 8 of the 10 links with the most opportunities; they gather in fast
    markets (BTC +2.5 % on 2026-12-05 17:22-17:25, ETH +1.9 % on 2026-12-06 12:31), when
    its thin USDC books are requoted late. One was checked against Gate EU's public trades:
    the 44,418.56 BTC/USDC ask the engine saw for 30 s was bought at 17:24:50, when the
    opportunity closed.
  - Engine: 176 book updates a second, 364 µs per update on average, event loop delay
    p99 107 ms; 42 % of a core and 237 MiB.
- **TRX:** no opportunity on any of its 12 pairs; the best net spread was −8.55 bps
  (Bullish → OKX), and no pair reached 0 bps. Gate EU's `TRX/USDC` book was updated 0.16
  times a second: 580 of the 592 Gate EU reconnections were its 90 s silence
  (`connectors.book_silence_timeout_s`, D11), each one restarting the whole Gate EU
  session, 5 to 22 times an hour.
- **Change:** `assets` without TRX, so no exchange monitors it, Singapore's included.
  Strasbourg (`ovh`): OKX 12, Bullish 6, Gate EU 12, Bybit EU 11: 41 books and 104
  ordered pairs.
- **Storage:** 52 bytes per sample, measured on 2026-12-06 (518 MB for the whole day,
  10,022,400 samples of the 116 pairs): the D32 estimate of 530 MB a day held. With 104
  pairs: about 470 MB a day, at most about 1.4 GB with the 2-day retention.
- **New run:** engine started on 2026-12-07 at 12:39:54 UTC without TRX, 41 of 41 books
  valid after 7 s; no end date. Report:
  `make vps-run-report VPS=ovh START=2026-12-07T12:39:54Z`.

## D35 — Phase 2 link: SOL/USDC between Bullish and Gate EU (2026-12-07)

*Decision of the project owner after the link analysis below: "we keep SOL between Bullish
and Gate EU". Replaces the link of D27 (`TAO/USDT` between MEXC and KuCoin; phase 2 was
suspended on 2026-12-04 after a KuCoin compliance hold on a test transfer). The rest of D27
(goal, real orders, both directions, generic engine, withdrawal rights, guardrails) is
unchanged; [PHASE2_ROADMAP.md](PHASE2_ROADMAP.md) still describes the old link and is
rewritten when phase 2 resumes.*

- **Data:** the 2-day Strasbourg run of D32 to D34 (2026-12-05 14:16:39 → 2026-12-07
  12:39:51 UTC), its 259 recorded opportunities and its 1 Hz net spread samples, all at the
  500 USDC reference size (D33). Two profit figures per opportunity: at its peak (an upper
  bound) and "captured", at the first 1 Hz sample inside it (0 to 1 s after it opened,
  closer to a real order). The 10 links with the most opportunities were compared, then
  grouped by asset and exchange pair, since phase 2 trades both directions.

  | Link | Opportunities | Peak ≥ 15 / ≥ 20 bps | Captured | Outside the 2 spikes | Hours with one |
  |---|---|---|---|---|---|
  | **SOL Bullish ↔ Gate EU** | 37 (19 + 18) | 30 / 21 | 24.80 USDC | 30, 18.86 USDC | 20 |
  | BTC Bullish ↔ Gate EU | 46 (24 + 22) | 33 / 19 | 27.20 USDC | 27, 13.05 USDC | 17 |
  | ETH Bullish ↔ Gate EU | 37 (23 + 14) | 26 / 14 | 22.20 USDC | 21, 12.54 USDC | 11 |
  | XRP OKX → Bybit EU | 30 (one way) | 19 / 10 | 17.87 USDC | 27, 15.46 USDC | 3 |

  The two spikes are the fast markets of 2026-12-05 17:22 (BTC +2.5 %) and 2026-12-06
  12:31 (ETH +1.9 %). "Peak ≥ 20" is an upper bound (an opportunity may have stayed above
  20 bps for less than 300 ms); at the 1 Hz samples, SOL Bullish ↔ Gate EU was seen above
  15 bps in 21 episodes and above 20 bps in 11.
- **Why SOL Bullish ↔ Gate EU:**
  - the most regular: opportunities in 20 distinct hours and in every 6-hour slice of the
    run; outside the two spikes, the highest captured profit;
  - the largest share above 20 bps net (21 of 37), i.e. the most margin over the 10 bps
    threshold;
  - balanced directions (19 and 18): trades in both directions rebalance the inventory, so
    fewer transfers are needed;
  - fees: Bullish 0.5 bps taker (SOL/USDC is a standard market), Gate EU 0.10 %: about
    22 bps gross for 10 bps net;
  - depth: the median maximum profitable size was about 2,500 USDC, far above a 50 USDC
    position (Bullish's book is read on 20 levels only, D31).
- **Set aside:** BTC and ETH on the same exchanges (more total profit for BTC, but 19 of
  its 46 opportunities and half its captured profit came in the two spikes; ETH 16 of 37);
  XRP OKX → Bybit EU (the longest opportunities, 1.7 s median, but one way only, in two
  bursts, Bybit EU's 0.25 % fees, and Bybit EU's API is for broker applications only,
  D32).
- **Expected size of the gains:** about 18 bps captured on average, i.e. about 0.09 USDC
  per 50 USDC position, about 2.5 USDC over the 46 hours. As in D27, phase 2 measures
  execution; profit is secondary.
- **To check before real orders:**
  - Gate EU's real fee for the account (`GET /wallet/fee`, API key needed): its public
    pair list shows a deprecated `fee` of 0.2 %. At 0.2 %, only the opportunities at
    20 bps or more under the 0.1 % assumption stay above 10 bps (21 of 37 for SOL);
  - API trading and withdrawal rights for the owner's accounts on Bullish and Gate EU,
    the IP each key is restricted to, and the server that sends the orders;
  - SOL/USDC order rules on both exchanges (minimum size, quantity step, order types);
  - SOL and USDC withdrawal networks, fees and delays between the two exchanges, with one
    test transfer each way, watching for compliance holds like KuCoin's;
  - the opportunities are short (0.8 s median): both legs must be sent at the same time,
    as D27 plans.
- **Monitoring is unchanged:** Strasbourg keeps all 12 assets (D34).

## D36 — Phase 2 resumes from Strasbourg; MEXC and KuCoin left (2026-12-07)

*Decision of the project owner: "the capital has been withdrawn and the keys revoked. These
exchanges must no longer be considered as candidates for Strasbourg. The execution server
stays Strasbourg." Completes D35.*

- **MEXC and KuCoin left.** The owner withdrew the D27 capital from both exchanges and
  revoked the D27 keys. Neither is a candidate for Strasbourg, for monitoring or for phase 2.
  KuCoin stays `enabled: false` (its connector is kept and tested); MEXC keeps its Singapore
  tag (D30), whose stack is stopped since 2026-12-05.
- **Execution server: Strasbourg** (`ovh`, IPv4 51.91.122.153), the server that monitors
  both exchanges of the link. The keys are IP-restricted to it. Docker's default bridge has
  no IPv6 there, so requests from containers leave over IPv4 even to hosts with an IPv6
  address (Bullish's `api.exchange.bullish.com`); Gate EU's IP whitelist accepts IPv4
  only.
- **Keys.** The owner created the Bullish and Gate EU keys. They are typed into a hidden
  prompt on the server (`~/.arbitrage-secrets/enter-keys.sh`) and stored outside the
  repository in `~/.arbitrage-secrets/exchange-keys.env` (mode 600), never in the chat or
  the repository.
- **Key types** (official documentation, checked 2026-12-07):
  - *Gate EU:* an APIv4 key is an access key and a secret key; requests carry `KEY`,
    `Timestamp` (seconds, within 60 s of the server) and `SIGN` (HMAC-SHA512); the IP
    whitelist takes at most 20 IPv4 addresses, no ranges
    (https://www.gate.com/en-eu/docs/developers/apiv4/en/, "Authentication").
  - *Bullish:* an HMAC key "can only be used for Trading"; withdrawals
    (`POST /trading-api/v1/wallets/withdrawal`) are signed with an ECDSA key (P-256,
    SHA-256, DER signature), whose metadata string gives the `userId` needed to log in;
    withdrawal addresses must be whitelisted on the website first
    (https://docs.exchange.bullish.com/rest/authentication,
    https://docs.exchange.bullish.com/rest/api/create-custody-withdrawal). ccxt 4.5.93
    logs in to Bullish with an HMAC key only: automated withdrawals need the project's own
    ECDSA signing (milestone 2.2).

## D37 — Phase 2 trades first: 15 bps net, market orders, transfers later (2026-12-07)

*Decision of the project owner on the proposals made after reading the accounts with the
new keys: "the threshold is to be 15 bps net"; "execution in market mode on both sides
... we just compute an equivalent" for Gate EU; the other proposals accepted. Changes D27
for the link of D35; [PHASE2_ROADMAP.md](PHASE2_ROADMAP.md) is rewritten accordingly.*

- **Trades first, transfers later.** The link has opportunities in both directions (19
  and 18 over the 2-day run), so the trades rebalance the inventory. The engine sends no
  withdrawal before milestone 2.6, which follows a review of the trading results. A
  blocked direction waits for the other; a Telegram alert is sent after 24 hours blocked,
  and any manual rebalancing is the owner's.
- **Capital: 200 USDC per exchange** (100 USDC and about 100 USDC of SOL on each).
  Replaying the 30 opportunities at 15 bps or more, one 50 USDC position each and no
  transfer: 27 executable (100 USDC per exchange: 22; 300: 28; 400: 29).
- **Position: 50 USDC**, same SOL quantity on both legs, step 0.001 SOL.
- **Execution threshold: 15 bps net** at the position size, trading fees included (about
  25.5 bps gross). The monitor's alerts stay at 10 bps (D33).
- **Market orders on both legs.** Gate EU's market buy is given in USDC ("side: buy refers
  to quote currency", POST /spot/orders, https://www.gate.com/en-eu/docs/developers/apiv4/en/):
  its amount is the USDC equivalent of the position's quantity on the Gate EU asks seen at
  the decision; the SOL gap that remains is recorded and reconciled.
- **Account facts read with the keys on 2026-12-07** (Strasbourg): Gate EU personal fee
  0.10 % taker and maker (`GET /wallet/fee`; the 0.2 % of the public pair list is a
  deprecated field); Bullish `SOLUSDC` fee group 5, taker 0.005 %, maker 0; both accounts
  empty. The Bullish key is an HMAC key (trading only): the transfers of 2.6 need an ECDSA
  key (D36).
- **Milestones:** 2.0 framing (12-07 → 12-08), 2.1 accounts (owner's deposits, by 12-12),
  2.2 foundations (12-08 → 12-12), 2.3 real positions (12-12 → 12-15, real orders switched
  on by the owner around 12-15), 2.4 test run (12-15 → 2027-01-11), 2.5 review (around
  01-12), 2.6 automated transfers after the review. Success: at least 50 complete
  positions, no leg left open, no unexplained balance gap.
- **Dropped from D27:** the MEXC deadline and, until 2.6, the transfer guardrails.

## D38 — Milestone 2.2: execution foundations, read-only (2026-12-07)

*Implementation choices of milestone 2.2 ([PHASE2_ROADMAP.md](PHASE2_ROADMAP.md)), made
once the owner had funded both accounts (about 100 USDC and 1.7652 SOL on each). Nothing
sends an order yet.*

- **Guardrails rewritten** (`tests/unit/test_execution_guardrails.py`, replacing the
  phase 1 test):
  - private API calls (`private_*`, `sign_in`) only under `src/arbitrage/execution/`;
  - the key settings of ccxt (`apiKey`, `secret`) only in `execution/credentials.py`;
  - no order call anywhere until 2.3, which relaxes this rule for the execution package
    only;
  - no withdrawal or transfer call anywhere until 2.6.
- **Modes:** `alert_only` and `live`. `paper` is removed (D37 has no paper stage). `live`
  is refused by the configuration until 2.3.
- **`execution` section of `config/config.yaml`:** the link and the values of D37 and of
  the roadmap's guardrails (200 USDC per exchange, 50 USDC positions, 15 bps net, 5 USDC
  of daily loss, blocked-direction alert after 24 hours, kill switch after two legs left
  alone in 24 hours). It is checked against the monitor: asset monitored, both exchanges
  enabled on the same server without skipping the asset, threshold not below the
  detection threshold, two positions within the allocation. The replay drops it (it
  rebuilds the exchanges from the recording).
- **Keys:** read from the environment only (`GATEEU_API_KEY`, `GATEEU_API_SECRET`,
  `BULLISH_HMAC_PUBLIC_KEY`, `BULLISH_HMAC_SECRET`) and registered with the log redaction.
  On the server they stay in `~/.arbitrage-secrets/exchange-keys.env` and reach only the
  one-off container of the check (`--env-file`), not the engine, until 2.3. A missing key
  is reported by its variable name, never by its value.
- **Account check:** `make vps-account-check` (`python -m arbitrage.execution check`),
  read-only. It reads both accounts (balances, the account's own taker fee, market
  rules, mid price) and reports an error when: the taker fee differs from
  `config/fees.yaml`; market orders are not accepted; the free USDC, or the free SOL
  value, is below one position; the position's quantity is below a market minimum. Below
  half of the allocation, or funds locked: warning. `--record` writes the balances to the
  ledger. Run on 2026-12-07 from Strasbourg: no problem, position 50 USDC = 0.825 SOL
  (common step 0.001 SOL), fees equal to `fees.yaml` (Gate EU 10 bps, Bullish 0.5 bps).
- **Ledger** (migration `0003_execution_ledger.sql`, `storage/ledger.py`):
  `exec_balances`, `exec_positions` (`open`, `complete`, `completed_late`, `undone`,
  `failed`), `exec_orders` (role `leg`, `complete` or `undo`; a quantity or a quote amount,
  never both; client order id unique per exchange) and `exec_fills` (one row per exchange
  trade id, so a fill read twice is recorded once). The engine writes after sending: the
  database never delays an order.
- **Market orders, as documented** (read 2026-12-07):
  - Gate EU, `POST /spot/orders`
    (https://www.gate.com/en-eu/docs/developers/apiv4/en/): a market buy's `amount` is in
    the quote currency (USDC), a market sell's in the base currency (SOL); "Only ioc and
    fok are supported when type=market". The order returns `filled_total`,
    `avg_deal_price`, `fee` and `fee_currency`; the documented example of a buy charges
    the fee in the base currency, so the SOL received may be net of the fee. The pair's
    `slippage` field (0.05 on `SOL_USDC`) is the "maximum slippage ratio for Spot Market
    Order Placement" against the latest price: an exchange limit, not the engine's
    protection.
  - Bullish, `POST /trading-api/v2/orders`
    (https://docs.exchange.bullish.com/rest/api/create-order-v-2): command
    `V3CreateOrder`, `quantity` required for every type, `MARKET` included (the
    documented example is a market buy of a quantity); `timeInForce` `GTC`, `FOK`, `IOC`
    or `GTX`; `clientOrderId` a numeric string; `tradingAccountId`.
  - The currency each fee is charged in is recorded per fill (`fee_currency`) and
    checked on the first real positions.
- **Set in 2.3, with the position loop that uses them:** the execution freshness limit
  and the price-coherence band (roadmap guardrails), and the time in force of each leg.

## D39 — Milestone 2.3: real positions on the link (2026-12-07)

*Implementation of milestone 2.3 ([PHASE2_ROADMAP.md](PHASE2_ROADMAP.md)). The code is
deployed in `alert_only`: no key is read and no order can be sent. The owner alone
switches `app.mode` to `live`. The values below were proposed by Claude and validated by
the owner on 2026-12-07.*

- **Trigger:** every change of a book of the link. While the link is free (no position
  in progress, no pause, no kill switch), both directions are evaluated and the first
  one that qualifies is executed at once. There is no persistence wait: the link's
  opportunities last 0.8 s at the median (D35), and the checks below replace it.
- **Checks before a position** (`execution/decision.py`):
  - both books valid (D11, D18), and their last update received at most **500 ms**
    after its exchange timestamp (`execution.max_lag_ms`; lag p99 in Strasbourg:
    Bullish 349 ms, Gate EU 352 ms);
  - at least **15 bps net** at 50 USDC, taker fees included, no rebalancing cost (D37);
  - **price coherence:** the buy and sell average prices within **100 bps** of the
    median mid price of OKX and Bybit EU (`execution.price_coherence`; at least one valid
    reference book; references monitored by the same server, not part of the link);
  - the engine's holdings cover the position: USDC on the buy exchange, the SOL and its
    fee on the sell exchange.
- **Orders** (`execution/orders.py`, the only module that sends orders): **market,
  fill-or-kill on both legs**, sent together. Sources:
  - Gate EU APIv4 (https://www.gate.com/en-eu/docs/developers/apiv4/en/):
    `POST /spot/orders` with `text` `t-<id>`, `type` `market`, `time_in_force` `fok`; a
    buy's `amount` in USDC (the buy average price × quantity, rounded to the cent), a
    sell's in SOL. The answer (default `action_mode` `FULL`) holds the final state:
    `status`, `finish_as`, `filled_total`, `avg_deal_price`, `fee`, `fee_currency`. Fills:
    `GET /spot/my_trades?order_id`. An order can be read by its `text` for an hour after
    it ends.
  - Bullish (https://docs.exchange.bullish.com/rest/api/create-order-v-2):
    `POST /trading-api/v2/orders`, `V3CreateOrder`, `MARKET`, `quantity`, `timeInForce`
    `FOK`, numeric `clientOrderId`. The answer is an acknowledgement only: the order is
    read (`GET /v2/orders/{orderId}`) every 0.1 s until its final state, then its trades
    (`GET /v1/trades?orderId`, fees `baseFee` and `quoteFee`). The JWT (valid 24 hours)
    is renewed after 12 hours.
  - Client order ids: microseconds × 10 plus a sequence digit, increasing, no leading
    zero.
  - **No answer** (network error): the order is looked up by its client id (Gate EU
    `text`, Bullish `clientOrderId`); not found means not placed. No final state within
    **10 s** (`order_timeout_s`): `unknown`.
- **A leg left alone** (`execution/position.py`): the missing leg is sent again once
  (role `complete`). If it is not filled, the filled leg is undone on its exchange (role
  `undo`: the SOL received is sold, floored to the quantity step, or the SOL sold is
  bought back with the USDC it brought). A partial fill, an `unknown` order or a failed
  undo leave the position **unresolved**: it stays `open` in the ledger and the kill
  switch is engaged.
- **Holdings and balances** (`execution/inventory.py`): at start and at each `/resume`,
  the holdings are the free balances capped at half the allocation each (100 USDC and
  100 USDC of SOL per exchange); fills move them. Balances are reconciled **after each
  position and every 60 s**, not before each position: a read before would delay both
  orders by a REST round trip. Tolerance **0.5 USDC** (SOL valued at the mid price); a
  gap read twice, 3 s apart, engages the kill switch.
- **Risk** (`execution/risk.py`):
  - a leg left alone pauses the link for **30 min**; two within 24 hours engage the kill
    switch (D27);
  - **5 API errors** (orders rejected or unknown) within **10 min**: kill switch;
  - 5 USDC of realised loss in a UTC day: pause until midnight UTC;
  - a ledger write that fails: kill switch.
  - The kill switch survives a restart: stops and resumes are recorded in `exec_events`
    (migration `0004_execution_events.sql`), and a position left `open` also stops the
    link at start.
- **Start:** ledger and state restored, Bullish session, account check of D38 (an error
  engages the kill switch), holdings baseline. A failed start is announced once and
  retried every 60 s; no order before it succeeds.
- **Owner's commands** (Telegram `getUpdates`, long polling,
  https://core.telegram.org/bots/api#getupdates), from the owner's chat only: `/status`,
  `/stop`, `/resume` (account check, positions left open closed as `failed` with a note,
  new baseline), `/report` (last 24 hours). Commands sent while the engine was not
  running are dropped at start, so an old `/resume` is never applied.
- **Daily report** at **07:00 UTC** for the previous UTC day: positions by outcome,
  arbitrage result (fees included), detected and realised spread of complete positions,
  legs filled and median latencies per exchange, fees, holdings and SOL revaluation since
  the previous report.
- **Keys:** the engine reads them only in `live` mode and only on the link's server
  (`ovh`); `make vps-deploy` then passes `~/.arbitrage-secrets/exchange-keys.env` to the
  engine container and refuses to deploy without it. In `alert_only`, no key reaches the
  engine (checked on 2026-12-07: none in the container).
- **Guardrails** (`tests/unit/test_execution_guardrails.py`): order calls only in
  `execution/orders.py`, exactly two order endpoints (Gate EU `POST /spot/orders`,
  Bullish `POST /v2/orders`), market and fill-or-kill only; still no withdrawal or
  transfer call.
- **Tests:** fake exchanges, no network; the engine runs against PostgreSQL (one
  position from a book change to the ledger, the commands, the kill switch across a
  restart, a balance gap, the daily report). 608 tests passed on the Strasbourg server.
