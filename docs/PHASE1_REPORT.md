# Phase 1 report

End of phase 1 (milestone 6). This report covers:
- the 12-hour live end-to-end run on the test server;
- the items the specification asks to report (§13): API limits encountered, latencies
  measured per exchange, assumptions made for lack of information;
- the result of each acceptance criterion (§12), with the commands to check it again;
- the changes made after the run (§6): delayed streams are now excluded, Bitfinex is
  excluded and KuCoin replaces it. The run figures below were measured before these
  changes, with Bitfinex among the six exchanges.

Commands are `make` targets, run from the development machine against the test server
(OVH VPS, 2 vCPU, 3.8 GB RAM, Ubuntu, Docker Compose). See the README.

## 1. End-to-end run

### Conditions

| | |
|---|---|
| Window | 2026-11-25T17:41:38Z → 2026-11-26T05:41:38Z (12 h); summary: `make vps-run-report START=2026-11-25T17:41:38Z END=2026-11-26T05:41:38Z` |
| Revision | `d2519a1` (`arb_build_info`), mode `alert_only` |
| Exchanges, markets | Binance, OKX, Bybit, Phemex, MEXC, Bitfinex; BTC, ETH and SOL against USDT: 18 books, 90 ordered pairs |
| Detection | `min_net_profit_bps: 10` (net of taker fees on both legs and 2 bps of rebalancing), `min_net_profit_usdt: 5` at the reference size of 5,000 USDT, `min_persistence_ms: 300` |
| Rules of the run | live market only: no simulated opportunity, no simulated network cut, no restart or deployment during the window |

The run first started at 17:35:17 UTC. It was restarted at 17:41:38 UTC to switch the
alerts to a new Telegram bot (the token of the previous bot was rejected with HTTP 401).
T0 is the second start.

### Startup

From the start of the engine container (T0 = 2026-11-25T17:41:38.6Z), in the engine
logs:

| Time after T0 | Event |
|---|---|
| +3.2 s | service started, HTTP server up, connected to PostgreSQL, start message queued |
| +5.7 s | first exchange connected (Bitfinex), first book synchronised |
| +7.9 s | BTC, ETH and SOL valid on 5 exchanges (15 books) |
| +11.2 s | all 18 books valid (MEXC connected last, at +10.7 s) |
| +18.6 s | first `/health` request: `ok`, 18/18 books, Telegram start message sent |

The first start (17:35:17) gave the same picture: `/health` answered at +2.6 s, BTC, ETH
and SOL were valid on at least 5 exchanges at +7.9 s, and all 18 books at +10.0 s.

At +39 s Bitfinex reported a checksum mismatch on BTC/USDT (`sequence_gap`). The session
restarted and the three books were valid again 3 s later. See §2.

### Results

**Availability.** The engine ran the whole window without a restart (container restart
count 0). Prometheus scraped it 8,639 times out of 8,640; the missing scrape is the first
one, while the engine was starting.

| Exchange | Connected | Session restarts | WebSocket frames | Books valid |
|---|---|---|---|---|
| Binance | 100.00 % | 0 | 27.9/s | 99.99 % |
| OKX | 100.00 % | 0 | 27.9/s | 99.99 % |
| Bybit | 100.00 % | 0 | 87.0/s | 99.98 % |
| MEXC | 99.98 % | 1 (keepalive timeout, 00:15:54; back 8 s later) | 25.9/s | 99.86–99.87 % |
| Bitfinex | 99.81 % | 21 (19 checksum mismatches, 2 connections closed by the server, code 1006) | 171.1/s | 99.71–99.80 % |
| Phemex | 100.00 % | 0 | 11.7/s | 99.40 % |

- Every session restart reconnected and resynchronised on its own, in a few seconds.
  None lasted the 30 s of the system alert, so no system alert was sent.
- The Phemex books were excluded together about 50 times, each time for less than 5 s.
  The Phemex stream paused for more than 1.5 s without disconnecting, so its books were
  stale (D11). Phemex SOL/USDT, a quiet book, went up to 14 s without a change while its
  connection stayed alive.
- The engine logged 45 warnings, all of them connector restarts plus the startup
  `fees_to_verify`. There was no error and no rate-limit message.

**Detection engine.**
- 9,132,246 book updates processed (211 per second), with 0 evaluation errors.
- Time per update: mean 549 µs, p50 493 µs, p99 1.49 ms, p99.9 4.2 ms. The target of
  under 1 ms on average is met.

**Opportunities.** Five opportunities were recorded and one was too short to be
recorded (SOL OKX → Bitfinex at 19:30:44, under 300 ms). All five are on MEXC →
Bitfinex, the cheapest pair in fees (0.05 % + 0 %): the net threshold of 10 bps needs a
gross difference of about 17 bps there, against 22 to 32 bps elsewhere.

| Started (UTC) | Pair | Range `[threshold : max]` | Duration | Gross at the peak | Net profit at 5,000 USDT | Book ages at the peak (buy / sell) | Alert |
|---|---|---|---|---|---|---|---|
| 00:15:49.042 | ETH MEXC → Bitfinex | [10 : 12.05] bps | 1,031 ms | 19.06 bps | 6.03 USDT | 546 / 0 ms | sent — **false positive** |
| 00:15:49.452 | BTC MEXC → Bitfinex | [10 : 12.06] bps | 368 ms | 19.06 bps | 6.03 USDT | 443 / 0 ms | sent — **false positive** |
| 01:24:12.465 | SOL MEXC → Bitfinex | [10 : 10.32] bps | 1,073 ms | 17.32 bps | 5.16 USDT | 37 / 0 ms | sent |
| 05:20:12.716 | SOL MEXC → Bitfinex | [10 : 10.38] bps | 1,227 ms | 17.39 bps | 5.19 USDT | 212 / 0 ms | sent |
| 05:20:14.309 | SOL MEXC → Bitfinex | [10 : 14.50] bps | 9,301 ms | 21.51 bps | 7.25 USDT | 12 / 0 ms | not sent (cooldown) |

All five closed below the threshold (`below_threshold`). Telegram sent 9 messages: the
start message and 4 opening and 4 closing alerts. There was no retry, no drop, and the
queue never held more than 1 message.

**The two opportunities of 00:15:49 are false positives.** Between 00:15:40 and 00:16:00
three streams were delayed at once: Bybit by up to 2 s, Phemex by up to 5.5 s, MEXC by
3.8 to 8.9 s (mean exchange-to-server latency over 10 s; normally about 0.13 s). Binance
and OKX were not affected, so this was a network event on the route to those exchanges,
not on the server.

How the false alerts were produced:
1. The MEXC frames kept arriving, but late. The MEXC books therefore looked fresh: they
   had been received 0.4 to 0.6 s before, well under `max_book_age_ms`. Their prices,
   however, were several seconds old.
2. The market moved during the delay. The old MEXC asks were then about 19 bps below the
   Bitfinex bids, and every "buy on MEXC" pair peaked at the same time.
3. ccxt closed the MEXC connection at 00:15:54 for a missing keepalive. The books were
   then excluded until the resync at 00:16:02.

The freshness rule (D11) judges a book by its local receive time and by the liveness of
its connection. A stream that is delayed but alive passes both checks. This is a gap of
the phase 1 design: it is not covered by the acceptance criterion, which is about a cut,
but it gave false alerts. Fixed after the run: a book whose update arrives more than 1 s
after its exchange timestamp is now excluded, together with the other books of its
exchange (§6, D18).

The three SOL opportunities look genuine. MEXC latency was normal (p99 under 0.24 s).
The spread rose over 20 to 25 s and fell back at once, with MEXC SOL against every other
exchange moving together: the MEXC SOL asks were slow to follow the market. Whether they
could be executed is outside phase 1.

**Cooldown.** The best opportunity of the run (05:20:14, 14.50 bps, 9.3 s) was not
alerted. It started 0.4 s after the previous one on the same pair had closed, so the
60 s cooldown applied. No later opening alert of that pair came to report it (D13).
A longer `close_grace_ms`, which merges such dips into one opportunity, would have
alerted it.

**Net spreads.**
- 3,887,640 samples, one per pair and second; 99.43 % were evaluable.
- 407 samples (0.0105 %) were at or above 0 bps net, and 12 at or above the threshold,
  in 2 pairs.
- Best per symbol: SOL MEXC → Bitfinex +14.50 bps (05:20:23), ETH MEXC → Bitfinex
  +10.88 bps and BTC MEXC → Bitfinex +8.12 bps (both 00:15:50, during the delay).

**Storage.**
- 3,887,370 spread samples, 5 opportunities and 50 connector events written, 0 dropped.
- The database was connected for the whole window.
- Database size at the end: 1,050 MB, of which 1,041 MB of spread samples kept
  since 2026-11-23.

## 2. API limits encountered

No public API required authentication. No exchange refused the server's region or
hosting provider: all six answered from the VPS (`make vps-check`) and from the
development machine. Every stream needed one WebSocket connection with three
subscriptions per exchange, far below the published limits:

| Exchange | Published connection limits (sources in `connectors/exchanges.py`) | Used |
|---|---|---|
| Binance | 300 connection attempts per 5 min per IP; 5 incoming messages per second per connection; 1024 streams per connection; REST depth weight 50 for 1000 levels | 3 connections (ccxt opens one per symbol), 1 snapshot per (re)sync |
| OKX | 3 connection requests per second per IP; 480 subscribe requests per hour per connection; fewer than 30 depth channels per connection recommended | 1 connection, 3 channels |
| Bybit | 500 connections per 5 min per IP; 10 args per subscription | 1 connection, 3 topics |
| Phemex | 200 connections per 5 min per IP | 1 connection, 3 subscriptions |
| MEXC | 30 subscriptions per connection; 100 messages per second; connection valid 24 h at most | 1 connection, 3 subscriptions |
| Bitfinex | 20 connections per minute (60 s block beyond); 25 channels per connection | 1 connection, 3 channels |

During the 12-hour run, no rate-limit or ban message appeared in the logs (HTTP 429 or 418, `RateLimitExceeded`, `DDoSProtection`, "rate limit", "too many requests").

Limits and gaps found in the APIs or in ccxt, and how they were handled:

- **Bitstamp** lists no `SOL/USDT` market (checked 2026-11-23): replaced by Bitfinex (D2).
- **Bybit and Phemex** publish no sequence continuity rule (`u` is only "Update ID",
  `sequence` only "Latest message sequence"). A gap cannot be detected. The books rely on
  TCP ordering, on the snapshots the exchanges re-send (Phemex every 60 s), and on the
  crossed-book and silence checks (D8).
- **OKX** deprecated its order book checksum (always 0). Continuity is checked with
  `seqId`/`prevSeqId`.
- **Bitfinex** sends no timestamp in its book messages (`[PRICE, COUNT, AMOUNT]`), so its
  latency cannot be measured. It is excluded since the run for that reason (§6). On a
  checksum mismatch, ccxt drops the subscription while
  the channel stays open server-side, so the whole session is restarted (D4). This
  happened 19 times in 12 hours; each restart excludes the three Bitfinex books for
  about 3 s.
- **MEXC** pushes protobuf frames. ccxt does not check `fromVersion`/`toVersion`
  continuity, aligns the REST snapshot wrongly and requests only 100 levels; the project
  checks continuity itself and follows MEXC's documented procedure with a 5000-level
  snapshot (D8). ccxt's market loading also queried the futures API, now restricted to
  spot (D10). ccxt pings with `{"method": "ping"}` while the documentation shows `PING`;
  MEXC accepts it.
- **Quiet books.** Exchanges push a book only when its top levels change. Phemex ETH and
  SOL stayed unchanged for more than 1.5 s in 14 % and 34 % of intervals, and OKX
  confirms an unchanged book only about every 60 s. The 1.5 s age limit alone would
  exclude correct books; freshness is judged by connection liveness instead (D11).
- **Fee schedules.** Phemex and MEXC show their fees only to signed-in users. Their rates
  come from their official public market endpoints and are marked `to_verify`
  (`config/fees.yaml`). OKX and Bybit state that their fees vary by region; the rates
  are those served in France.
- **Telegram.** The Bot API limits (1 message per second per chat, about 20 per minute in
  a group, HTTP 429 with `retry_after`) are respected by the sender (D13). On 2026-11-25
  the first bot's token was rejected with HTTP 401; the alerts were moved to a new bot.

## 3. Latencies measured per exchange

Exchange event time to local receipt, on the test server. This includes the network,
the exchange's own batching (100 ms streams on Binance, OKX and MEXC) and the clock
offset between the exchange and the server (NTP-synchronised). Percentiles are
interpolated in histogram buckets.

Over the 12-hour run (`arb_exchange_latency_seconds`, every book update that carries an
exchange timestamp):

| Exchange | p50 | p95 | p99 | Mean | Negative values |
|---|---|---|---|---|---|
| Phemex | 107 ms | 145 ms | 159 ms | 110 ms | 0 |
| Binance | 112 ms | 224 ms | 259 ms | 127 ms | 0 |
| Bybit | 112 ms | 133 ms | 139 ms | 118 ms | 0 |
| OKX | 130 ms | 140 ms | 155 ms | 133 ms | 0 |
| MEXC | 139 ms | 264 ms | 388 ms | 156 ms | 0 |
| Bitfinex | — | — | — | — | no timestamp (excluded since, §6) |

- Phemex, Bybit and OKX are the steadiest (p99 within 50 ms of p50).
- Binance and MEXC have longer tails (p99 259 and 388 ms).
- The only large deviation is the network event of 00:15:40 to 00:16:00 (§1), when MEXC
  frames arrived up to about 9 s late.
- No latency was negative, so the server clock and the exchanges' clocks agree to within
  the measured delays.

Earlier measurements:
- Milestone 2 (2026-11-23, about 5 minutes on the server): p50 Phemex 96 ms, Bybit
  110 ms, OKX 130 ms, MEXC 155 ms, Binance 242 ms; no negative latency.
- Binance from the development machine (residential connection): p50 about 490 ms,
  against about 115 ms from the server on the same day (D7). The server is therefore the
  reference for every figure.

## 4. Assumptions made for lack of information

| # | Assumption | Where |
|---|---|---|
| A1 | Spot markets only; perpetuals and futures are ignored, including on exchanges that list both. | D10 |
| A2 | ccxt is pinned (4.5.93): the books are rebuilt by ccxt, completed by this project's guards where ccxt checks nothing (MEXC) or recovers badly (Bitfinex). A ccxt upgrade requires re-recording the replay fixture. | D4, D8 |
| A3 | Bybit and Phemex books are trusted without a sequence check, since none is published. | D8 |
| A4 | An unchanged book stays usable while every connection of its exchange keeps delivering frames, up to 90 s (user's choice). | D11 |
| A5 | Fees are the lowest tier, without token discounts or promotions; Phemex and MEXC rates are read from their public market endpoints (`to_verify`). The taker rate applies to both legs. | `fees.yaml`, D12 |
| A6 | Rebalancing costs 2 bps per trade, amortised. No source gives this figure: it is a configurable estimate (`rebalancing_cost_bps`). | D12 |
| A7 | A pair is not evaluable, so below the threshold, when 20 levels do not hold the reference amount or a market minimum is not met. | D12 |
| A8 | The reference amount is rounded down to a size valid on both markets (amount step of each). | D12 |
| A9 | Start, end and peak of an opportunity are instants of evaluations; a value holds until the next evaluation; dips shorter than `close_grace_ms` are merged. | D12 |
| A10 | Latency is measured from the exchange's event timestamp; the first book after a REST resync carries none, and neither do Bitfinex books. | D4, §3 |
| A11 | Telegram allows 1 message per second per chat and about 20 per minute in a group (Bot FAQ); the sender keeps under both. | D13 |
| A12 | Phase 2 will value base-asset holdings at the bids of their `<ASSET>/USDT` book on the exchange where they are held. | D1 |

USDT as the single reference currency (D1) and the set of exchanges (D2) are decisions
of the project owner, not assumptions.

## 5. Acceptance criteria (§12)

| Criterion | Result | Evidence | Check again |
|---|---|---|---|
| The stack starts; `/health` answers OK; a Telegram start message is received | met | §1 Startup: `ok` with 18/18 books at +18.6 s; the start message and the test message of the new bot were received (confirmed by the project owner) | `make vps-deploy`, `make vps-health`, Telegram |
| BTC, ETH and SOL books received and valid on at least 5 exchanges within 60 s | met: 5 exchanges at +7.9 s, 6 at +11.2 s; after the changes of §6, the 6 exchanges (KuCoin included) at about +14 s, and the 77 books of the 13 assets at +13.4 s | §1 Startup; §6 | `make vps-restart`, then `make vps-health` |
| Simulated network cut: automatic reconnection, book resync, no false alert, system alert beyond the delay | met for cuts; the gap found for delayed streams is fixed (§6) | Not repeated in this run (owner's choice). The 22 real session restarts reconnected and resynchronised on their own, with no alert while their books were excluded. A stream delayed without being cut gave 2 false alerts (§1); delayed streams are excluded since (D18). Milestone 2: a 30 s cut, detected on every exchange (MEXC by a timeout, the others by the 20 s silence rule); the six were back 7 to 19 s after the network. Milestone 4: one "disconnected" and one "reconnected" message (D13). Real Bitfinex session restarts during the run: §1 | `make vps-netcut OUTAGE_S=60` |
| All unit and integration tests pass | met | `make vps-test` on 2026-11-26, after the changes of §6: ruff and `mypy --strict` clean, 430 tests passed, PostgreSQL tests included. `make vps-test-live`: the 8 live tests passed on the 13 assets; they check that every enabled exchange sends book timestamps and that prices agree within 1 % | `make vps-test` |
| Replaying a fixture with a known spread gives exactly one opportunity in the database, with the expected range and duration, and the two Telegram messages | met | `tests/integration/test_replay.py` and `test_storage_db.py::test_replayed_scenario_gives_exactly_one_row_and_two_messages` (real 20 s recording of the six exchanges, Binance BTC prices lowered by 2 %) | `make vps-test` |
| Opportunities and spread samples can be consulted in the database and in Grafana | met | `make vps-db-summary` listed the 5 opportunities of the run (the history was emptied afterwards, D24); `make vps-grafana-check`: every target up, every data source healthy, 49 panel queries OK, 0 failures (2 "last hour" panels empty after the run) | same |
| No order-sending code and no private exchange key in the project | met | `tests/unit/test_phase1_guardrails.py` | `make ci` |

## 6. Changes after the run (2026-11-26)

These changes were made after the run, before the phase 1 commit. The run was not
recorded, so it cannot be replayed with them; their effects on the run are read from its
metrics and its database.

### Delayed streams excluded (D18)

New setting `detection.max_exchange_lag_ms: 1000`. A book becomes `lagging` and is
excluded when:
- its last update arrived more than 1 s after the exchange timestamp it carries, until
  an update arrives in time; or
- another book of the same exchange received such a late update within
  `max_book_age_ms` (1.5 s). The connection is late, so a quiet book on it may hide
  changes not received yet.

Effect on the run, from the latency histogram (updates above its 1 s bucket):

| Exchange | Updates later than 1 s | When |
|---|---|---|
| Bybit | about 241 | the minute up to 00:16 (the 00:15:40 network event) |
| Phemex | about 119 | the minute up to 00:16 |
| MEXC | about 27 | the minute up to 00:16, and 1 at 03:20 |
| Binance | about 11 | 6 isolated minutes between 17:52 and 20:57 |
| OKX | 0 | — |

Outside the 00:15:40 event, late updates were rare. Each one excludes the books of its
exchange for about 1.5 s. During the event, the MEXC streams were 3.8 to 8.9 s late
on average, so the MEXC books would very likely have been excluded, and the two false
alerts of 00:15:49 not sent. This is an estimate from the metrics: it cannot be checked
update by update.

After deployment on 2026-11-26 at 12:51 UTC, the 15 books were valid about 17 s after
the start. Binance then had a delay of its own from 12:53 to 12:54:
- its updates arrived late: up to 6.3 s in the `/health` readings, p99 2.1 s over
  2 minutes, while the p99 of the other exchanges stayed under 0.33 s;
- its books were excluded (`lagging`) and `/health` was `degraded`;
- Binance closed the connection at 12:54:12 (code 1006), and the books were valid again
  at 12:54:20.

Binance already had such delays earlier that day, before the deployment: about 140
updates were later than 1 s between 12:14 and 12:24, when the previous version still
used those books.

`/health` shows `freshness: "lagging"`, the `lag_ms` of each book and `lagging` per
exchange. `arb_book_valid` is 0 for an excluded book. A book of a connected exchange
excluded for longer than `book_invalid_alert_after_s` gives a system alert with the
reason "stream late".

### Bitfinex excluded (D19)

The project owner excluded Bitfinex: its book messages carry no exchange timestamp, so
the delayed-stream check above and the latency measurement are impossible for it. The
reason, the documentation checked and the conditions for re-enabling it are in
[EXCLUDED_EXCHANGES.md](EXCLUDED_EXCHANGES.md). The configuration now refuses
`bitfinex: { enabled: true }`.

Effect on the monitored set:
- Five exchanges remained: Binance, OKX, Bybit, Phemex and MEXC (15 books, 60 ordered
  pairs), until KuCoin was added (below).
- Bitfinex had zero fees. Without it, the cheapest pairs are MEXC (0.05 %) with an
  exchange at 0.1 %. With 2 bps of rebalancing, these pairs need a gross gap of
  about 27 bps to reach 10 bps net.
- All five opportunities of the run were MEXC → Bitfinex. Without Bitfinex, the best
  sampled net spread of the run was +8.20 bps (SOL MEXC → OKX and MEXC → Bybit), below
  the 10 bps threshold. The run would very likely have given no alert. The samples are
  taken once per second, so a shorter peak cannot be excluded.

### KuCoin added (D20)

At the owner's request, KuCoin replaces Bitfinex: six exchanges again, 18 books and 90
ordered pairs. KuCoin was not part of the 12-hour run; it was checked from the test
server on 2026-11-26.

| | |
|---|---|
| Order book channel | `/spotMarket/level2Depth50`: the complete 50 best levels, pushed every 100 ms when they change, with the matching engine's timestamp. The incremental channel needs a private snapshot endpoint (API key), so it is not used |
| Limits | at most 800 connections per IP, 100 client messages per 10 s and 400 topics per connection; public REST pool 2000/30s per IP (HTTP 429, code 429000). Used: 1 connection, 3 topics, 1 ping every 9 s |
| Fees | VIP 0, Spot Class A (BTC, ETH, SOL): 0.1 % maker and taker. The cheapest pairs (MEXC with a 0.1 % exchange) still need about 27 bps of gross gap |
| Lag, 60 s on the channel alone | p50 129–146 ms, p99 139–233 ms, none above 1 s (about 1,700 pushes) |
| Lag, first minutes in the engine | p50 120 ms, p95 173 ms, p99 212 ms, none above 1 s |
| Startup | KuCoin connected 3.8 s after the start; the 18 books valid at about +14 s |
| Live tests | books consistent, timestamps present, prices within 1 % of the other exchanges |

The run's data cannot say how KuCoin would have changed its opportunities: KuCoin
prices were not recorded.

### Thirteen assets (D21, D22)

At the owner's request, ten assets were added to BTC, ETH and SOL: XRP, BNB, TRX, LINK,
TAO, SUI, NEAR, ADA, AVAX and ARB, against USDT. They were not part of the 12-hour run.
Details and sources: [DECISIONS.md](DECISIONS.md) D21 and D22.

| | |
|---|---|
| Markets | all listed and active on the six exchanges, except `TAO/USDT` on Bybit: 77 books, 380 ordered pairs. A market an exchange does not list is not monitored there and is not a failure (D21) |
| Fees | 0.1 % taker everywhere, except MEXC: 0.05 %, and 0 on `XRP/USDT` (to verify). Gross gap needed for 10 bps net: 32 bps, 27 bps with MEXC, 22 bps for XRP with MEXC |
| Limits | 13 subscriptions on one connection per exchange, below every published limit; Binance snapshots 13 × weight 50 at each start |
| Startup | the 77 books valid at +13.4 s |
| Steady state | no book invalid over 2 minutes of `/health` readings every 0.5 s |
| Engine | 57 to 69 % of one core (about 14 % with 3 assets); 0.59 ms per book update on average |
| Storage | about 1.7 GB a day of spread samples at 1 Hz, 52 GB for 30 days. The retention is now 2 days, at most about 5.1 GB (D24) |

Three problems appeared only with quieter markets, and were fixed before the commit:
- **MEXC.** ccxt asked for a snapshot only after 25 pushes, which a quiet market did not
  reach in 30 s. The whole MEXC session restarted every 30 s. It is now requested on the
  first push.
- **Binance.** ccxt opened one connection per symbol, so a quiet market's connection
  delivered nothing and its book was stale up to 16 % of the time (TRX). All Binance
  symbols now share one connection, as on the other exchanges.
- **Phemex.** A subscription snapshot carries the time of the book's last change, up to
  5.7 s old on quiet markets, so the delayed-stream check (D18) excluded these books after
  the start. The first book of a synchronisation is no longer judged by its own lag.

Found at the same time, and fixed: **KuCoin could not be replayed** (since D20). Its
connection URL carries a token obtained over REST, which recordings did not hold. They
hold it since recording format 2 (D23). The replay fixture, recorded again with the six
exchanges, rebuilds its 18 books identically, KuCoin included.
