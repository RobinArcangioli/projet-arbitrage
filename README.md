# Cross-exchange crypto arbitrage monitor — phase 1

Watches the live public order books of 12 assets against USDC (BTC, ETH, SOL, XRP, BNB,
LINK, TAO, SUI, NEAR, ADA, AVAX, ARB; TRX dropped, D34) and detects inter-exchange arbitrage
opportunities net of all fees, using the real depth of the books. Each exchange is tagged
with the server that monitors it ([Servers](#servers)):

- **Strasbourg** (`ovh`): exchanges authorised under MiCA: OKX, Bullish, Gate EU and
  Bybit EU (D30 to D32). A market an exchange does not list in USDC is not monitored
  there (`TAO/USDC` on Bybit EU), nor a market skipped in the configuration (Bullish: LINK
  and NEAR, empty books, and ADA, inactive): 41 books and 104 ordered pairs.
- **Singapore** (`sg`): Binance, MEXC (not authorised under MiCA in Europe, D30) and
  Bybit.
- **Suspended**: Phemex; KuCoin, left by the owner on 2026-12-07 (D36). **Excluded**
  ([docs/EXCLUDED_EXCHANGES.md](docs/EXCLUDED_EXCHANGES.md)): Bitfinex (no timestamp),
  Kraken and Coinbase (fees far too high), WhiteBIT (unstable stream).

- Each opportunity sends a Telegram alert when it opens and when it closes.
- Each opportunity is recorded in PostgreSQL with its range `[threshold : max]` and its
  duration.
- Prometheus and Grafana show the state of the exchanges, the books, the spreads and the
  engine.

**In `alert_only` mode, the default, the monitor never places orders and reads no
private API key.** Phase 2 code lives apart, in `src/arbitrage/execution/`: the account
check ([Phase 2 account check](#phase-2-account-check), D38) and, in `live` mode only, the
execution engine of one link ([Phase 2 execution](#phase-2-execution), D39). USDC is the
single reference currency: every amount is in USDC, and only identical `<asset>/USDC`
markets are compared (D28).

> Status: **phase 1 complete (milestone 6)**. Results of the end-to-end run, API limits,
> measured latencies and assumptions: [docs/PHASE1_REPORT.md](docs/PHASE1_REPORT.md).
> Design decisions: [docs/DECISIONS.md](docs/DECISIONS.md).
> Phase 2 (December 2026 to January 2027, real orders on one link, trades first, automated
> transfers later): roadmap in [docs/PHASE2_ROADMAP.md](docs/PHASE2_ROADMAP.md); link
> `SOL/USDC` between Bullish and Gate EU (D35), executed from Strasbourg (D36), 15 bps net,
> market orders (D37). State on 2026-12-07:
> [docs/SESSION_REPORT_2026-12-07.md](docs/SESSION_REPORT_2026-12-07.md). Milestone 2.2
> (foundations: guardrails, configuration, read-only account check, ledger) done on
> 2026-12-07 (D38). Milestone 2.3 (real positions: execution engine, kill switch,
> Telegram commands, daily report) done on 2026-12-07 (D39) and deployed in `alert_only`;
> the owner switches real orders on.

Contents:
- [Requirements](#requirements)
- [Installation](#installation)
- [Deployment on a remote server](#deployment-on-a-remote-server)
- [Daily use](#daily-use)
- [How detection works](#how-detection-works)
- [Configuration reference](#configuration-reference)
- [Exchanges](#exchanges)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Requirements

- Docker Engine (or Docker Desktop) with the Compose plugin, v2.24 or later
  (`docker compose version`).
- 2 GB of RAM (the four containers use about 900 MB) and 8 GB of free disk. The net
  spread history grows by about 470 MB a day on Strasbourg (104 pairs); with the shipped
  retention of 2 days it takes at most about 1.4 GB. Choose
  `spread_samples_retention_days` for the disk available (see [Storage](#storage)).
- 1 CPU core for the engine, which runs on one core. On the Strasbourg server (2 vCPUs),
  seven exchanges used 90 to 95 % of it on 2026-12-04, Kraken and Coinbase half of that
  (D29); OKX, Bitstamp, Bullish and Gate EU about 34 % on 2026-12-05 (D31).
  `arb_event_loop_delay_seconds` shows when the engine is too busy to read the messages
  in time.
- Outbound HTTPS and WebSocket access to the exchanges of the server and to
  `api.telegram.org`.
- A **synchronised system clock (NTP)**. Latency measurements compare the exchanges'
  timestamps with the local clock. On Linux, `timedatectl status` must show
  `System clock synchronized: yes`.
- A Telegram account, to create the alert bot.
- Development only: [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 itself).

Everything runs in containers. The published ports are bound to `127.0.0.1` only.

## Installation

### 1. Get the code

```bash
git clone <repository URL> arbitrage
cd arbitrage
```

### 2. Create the Telegram bot

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot` and choose a
   name and a username ending in `bot`. BotFather replies with a token such as
   `123456789:AA...`: this is `TELEGRAM_BOT_TOKEN`. Keep it secret, since anyone holding it
   controls the bot.
2. Open your new bot (link `t.me/<username>` in BotFather's reply), press **Start** and
   send it any message. To receive the alerts in a group instead, add the bot to the
   group and write a message there.

The chat id is read in step 4, once `.env` holds the token.

### 3. Fill in `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env`:

| Variable | Required | Value |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | token from BotFather |
| `TELEGRAM_CHAT_ID` | yes | filled in step 4 |
| `POSTGRES_PASSWORD` | yes | any strong password, e.g. `python3 -c 'import secrets; print(secrets.token_urlsafe(24))'` |
| `GRAFANA_ADMIN_PASSWORD` | with Grafana | password of the Grafana `admin` user (applied on Grafana's first start) |
| `GRAFANA_DB_PASSWORD` | with Grafana | password of the read-only database role used by Grafana (no `$`) |
| `PROMETHEUS_RETENTION_TIME`, `PROMETHEUS_RETENTION_SIZE` | no | `15d`, `2GB` |
| `ENGINE_HTTP_PORT`, `POSTGRES_HOST_PORT`, `GRAFANA_HOST_PORT`, `PROMETHEUS_HOST_PORT` | no | host ports on `127.0.0.1`: `8100`, `5432`, `3000`, `9090` |

`.env` holds secrets only. It is ignored by git and never copied to a server by the
deployment scripts. All other settings are in `config/` (see the
[configuration reference](#configuration-reference)).

### 4. Find the chat id and test the bot

```bash
make telegram-chat-id    # prints TELEGRAM_CHAT_ID=<id> for each chat that wrote to the bot
```

Put the id in `TELEGRAM_CHAT_ID`. Private chats have a positive id, groups a negative
one. Then send a test message:

```bash
make telegram-test       # "✅ TEST | Telegram alerts work: ..."
```

`make telegram-chat-id` lists the chats that wrote to the bot in the last 24 hours. If
the list is empty, write to the bot again.

### 5. Start

```bash
make up              # engine + PostgreSQL
make up-monitoring   # the same, plus Prometheus and Grafana (recommended)
```

The first build downloads the images and the Python dependencies (a few minutes). The
services restart automatically (`restart: unless-stopped`), including after a reboot of
the host.

### 6. Check that it works

Within a minute of the start:

1. **Telegram** shows the start message:
   ```
   [Strasbourg] ▶️ SYSTEM | Arbitrage monitor started (alert only: no order is ever sent)
   Revision 4f34ebd | OKX, Bullish, Gate EU, Bybit EU | BTC, ETH, SOL, XRP, BNB, LINK, TAO, SUI, NEAR, ADA, AVAX, ARB vs USDC
   Alerts: net ≥ 0.10% and ≥ 0.50 USDC on 500 USDC, lasting ≥ 300 ms | cooldown 60 s
   ```
   The label in brackets is the server's (`ARB_SERVER`); a local `make up` monitors every
   enabled exchange and sends no label.
2. **`make ps`** shows the engine `(healthy)`.
3. **`make health`** returns `"status": "ok"` and the valid books: on Strasbourg
   `"books_valid": 45, "books_total": 45` (4 exchanges × 13 symbols, less the markets an
   exchange does not list in USDC or skips, listed under `exchanges.<id>.not_listed`).
   During the first 60 s the status may be `starting`.
4. **`make metrics`** shows `arb_book_valid{exchange="...",symbol="..."} 1.0` for every
   book, and `arb_connector_connected 1.0` for every exchange.
5. **Grafana** (`make up-monitoring` only): open `http://127.0.0.1:3000` and log in as
   `admin` with `GRAFANA_ADMIN_PASSWORD`. The home dashboard *Arbitrage — live* shows
   the exchanges, books and spreads. `make monitoring-check` runs every dashboard query
   and reports any failure.

Stop with `make down`. Named volumes, and therefore the history, are kept.

## Deployment on a remote server

The same compose stack runs on any Docker host. `scripts/remote.sh` (the `make vps-*`
targets) drives a server over SSH from the development machine. Nothing listens on the
development machine. The endpoints stay bound to `127.0.0.1` on the server and are read
through SSH.

You need, on the development machine: key-based non-interactive `ssh` access to the
server, `rsync`, `make` and `python3`.

### Servers

Each server is described by a file `servers/<name>.env`, with its SSH destination and
its compose profiles:

| Name | Label | File | SSH destination | Stack | Exchanges |
|---|---|---|---|---|---|
| `sg` (default) | Singapore | `servers/sg.env` | `ubuntu@vps-sg` (OVH Singapore, 7.6 GiB RAM) | engine, PostgreSQL, Prometheus, Grafana | Binance, MEXC, Bybit (not redeployed since D26; stopped since 2026-12-05) |
| `ovh` | Strasbourg | `servers/ovh.env` | `ubuntu@vps-ovh` (OVH Strasbourg, 2 vCPUs, 3.8 GB RAM) | engine, PostgreSQL, Prometheus, Grafana | OKX, Bullish, Gate EU, Bybit EU |

The servers and their labels are listed under `servers:` in `config/config.yaml`, and
each exchange is tagged with one (`exchanges.<id>.server`). The commands set
`ARB_SERVER` to the server's name for the engine, the tests and the tools: each server
monitors only the exchanges tagged with its name, and its Telegram messages start with
its label (`[Strasbourg] ...`). Without `ARB_SERVER` (local runs and replays) every
enabled exchange is used (D29).

```bash
make vps-servers            # list the servers, marking the one in use
make vps-deploy VPS=ovh     # any vps-* command on another server, this time only
make vps-use VPS=ovh        # use ovh for the next vps-* commands (saved in .vps)
make vps-use VPS=sg         # back to Singapore
```

To add a server, add a `servers/<name>.env` file with `REMOTE_HOST` and
`REMOTE_PROFILES`, list it under `servers:` and tag its exchanges. Every `vps-*` command
first prints the server it acts on. Each server keeps its own `.env` and its own data:
switching only changes where the commands go. Since each exchange has one server, two
servers never alert on the same pair.

### First deployment

```bash
make vps-check       # docker, compose, NTP, disk, ports, reachability of the exchanges
make vps-env-init    # create the server .env (mode 600) and generate its passwords
make vps-env-edit    # put TELEGRAM_BOT_TOKEN in the server .env
make vps-telegram-chat-id   # after writing to the bot; then set TELEGRAM_CHAT_ID
make vps-telegram-test
make vps-deploy      # copy the working tree, build, (re)start the stack
make vps-health
```

### Commands

All server commands:

```bash
make vps-servers     # the servers (servers/*.env) and the one in use
make vps-use VPS=<name>   # use that server for the next commands
make vps-deploy      # copy the working tree, build the image, (re)start the stack
make vps-ps          # STATUS shows "(healthy)" while /health answers HTTP 200
make vps-health      # JSON status of every exchange and book
make vps-metrics     # Prometheus metrics (arb_*)
make vps-report      # latency, book update intervals, engine time, best net spreads (now)
make vps-run-report START=12h          # report on a run over a time window (see below)
make vps-logs        # follow the JSON logs (Ctrl-C to quit)
make vps-restart     # restart the engine (reloads config/, not .env)
make vps-down        # stop and remove the stack (volumes kept)
make vps-db-summary  # opportunities, samples, connector events and disk usage
make vps-db-shell    # psql on the history database
make vps-tunnel      # Grafana on 127.0.0.1:13000 and Prometheus on :19090, here, via SSH
make vps-grafana-password  # choose the Grafana admin password (asked here, hidden)
make vps-grafana-check     # Prometheus targets, Grafana data sources, every dashboard query
make vps-telegram-chat-id  # chats that wrote to the bot, with their id
make vps-telegram-test     # Telegram test message with the server .env
make vps-test        # ruff + mypy --strict + all offline and database tests, on the server
make vps-test-live   # tests against the real exchanges, from the server
make vps-account-check ARGS=--record  # phase 2 accounts: balances, fees, rules (read-only)
make vps-bench       # detection engine time per book update, on the server
make vps-netcut      # cut the engine's network for OUTAGE_S seconds (default 30)
make vps-record DURATION=10m   # record raw market data on the server, detached from SSH
make vps-recordings  # list the recordings, with the ones in progress
make vps-record-stop # stop the recordings in progress (files closed properly)
make vps-replay FILE=<name> ARGS="--thresholds 10 30"   # backtest a server recording
make vps-pull-recording FILE=<name>   # copy a server recording into data/recordings/
make vps-ssh         # shell in the project directory on the server
```

Settings (environment variables of `make`):

| Variable | Default | Meaning |
|---|---|---|
| `VPS` | `.vps`, else `sg` | server used, by the name of its `servers/<name>.env` file |
| `REMOTE_HOST` | from the server file | SSH destination |
| `REMOTE_DIR` | `arbitrage` | project directory, relative to the remote home |
| `REMOTE_SUDO` | `sudo` | prefix of docker commands; empty if the user is in the `docker` group |
| `REMOTE_PROFILES` | from the server file | compose profiles on the server; empty: engine and PostgreSQL only |

A variable set in the environment wins over the server file.

Notes:
- `vps-deploy`, `vps-test` and `vps-test-live` mirror the working tree with
  `rsync --delete`, excluding what `.gitignore` excludes. The server `.env` and `data/`
  are never overwritten nor deleted.
- The deployed revision (`git describe --always --dirty`) appears in the logs, in
  `/health`, in the `arb_build_info` metric and in the Telegram start message.
- After a change of the server `.env`, run `make vps-deploy`, which recreates the
  container. `vps-restart` keeps the old environment.

## Daily use

### Telegram alerts

Opening of an opportunity (values at the reference size, then the maximum profitable
size):

```
[Strasbourg] 🟢 ARB OPEN BTC | net +0.21% | +1.05 USDC on 500 USDC (reference size)
BUY   OKX       BTC/USDC  VWAP 97,000.00  (taker 0.10%)
SELL  Bybit EU  BTC/USDC  VWAP 97,562.60  (taker 0.25%)
Gross +0.58% | Fees −0.35% | Rebalancing −0.02%
Max profitable size: 0.21 BTC = +31.50 USDC net (limited by book depth) | Book age: 40 ms / 85 ms
Requires: USDC on OKX, BTC on Bybit EU
```

Closing (the range is `[threshold : maximum net spread observed]`):

```
[Strasbourg] ⚪ ARB CLOSED BTC | OKX → Bybit EU
Range: [0.10% : 0.21%] (threshold : max observed, net of fees)
Duration: 2.4 s | Peak at 21:14:03.512 UTC | Max profitable size at peak: 0.21 BTC
```

The figures above are illustrative. Percentages are net spreads (0.10 % = 10 bps). On a
server, every message starts with its label.

System messages:
- an exchange disconnected for `disconnect_alert_after_s` (30 s), then reconnected;
- a book unusable for `book_invalid_alert_after_s` (60 s), then usable again;
- start and stop of the monitor.

Changes within 15 s are grouped in one message:

```
[Strasbourg] 🔴 SYSTEM | Bybit EU disconnected for 30.0 s: its books are excluded | last error: ...
[Strasbourg] 🟢 SYSTEM | Bybit EU reconnected after 42.0 s
```

Anti-spam rules:
- After a pair closes, its new opportunities are not alerted for `cooldown_s`. They are
  still recorded, and the next alert counts them.
- Sending follows the Telegram limits: 1 message per second, `max_messages_per_minute`,
  and the wait asked by HTTP 429 responses.

Details: [docs/DECISIONS.md](docs/DECISIONS.md) D13.

### Opportunities in the database

```bash
make db-summary      # (make vps-db-summary) summary per pair, latest opportunities,
                     # best pairs of the last hour, connector events, disk usage
make db-shell        # (make vps-db-shell) psql
```

| Table / view | Content |
|---|---|
| `opportunities` | one row per finished opportunity: `[threshold_bps : max_net_bps]` (`net_bps_range`), start, end, `duration_ms`, close reason, context of the peak (VWAPs, fees, book ages, maximum profitable size) |
| `spread_samples_view` | net spread at the reference size of every pair (symbol, buy and sell exchange), every second, even below the threshold; NULL when not evaluable |
| `connector_events` | connections, disconnections, resynchronisations, with reason and detail |
| `opportunity_summary`, `opportunity_summary_by_asset` | count, median and max duration, median, p90 and max of `max_net_bps` |
| `opportunity_max_net_bps_distribution` | opportunities per 5 bps bucket of `max_net_bps` |

Examples:

```sql
-- Latest opportunities, with their range and duration
SELECT symbol, buy_exchange, sell_exchange, net_bps_range, duration_ms, started_at
FROM opportunities ORDER BY started_at DESC LIMIT 20;

-- Summary per asset and pair of exchanges
SELECT * FROM opportunity_summary ORDER BY opportunities DESC;

-- Best net spread per pair over the last hour
SELECT symbol, buy_exchange, sell_exchange, max(net_bps) AS max_bps
FROM spread_samples_view WHERE sampled_at > now() - interval '1 hour'
GROUP BY 1, 2, 3 ORDER BY max_bps DESC NULLS LAST LIMIT 10;
```

Every timestamp is UTC. Amounts are in USDC since migration `0002_usdc_reference`
(2026-12-04): older rows hold USDT amounts, and their `symbol` (`BTC/USDT`) says so
(D28). PostgreSQL is also reachable from the host on `127.0.0.1:5432` (user and database
`arbitrage`, password `POSTGRES_PASSWORD`).

The engine creates and upgrades the schema with versioned migrations
(`src/arbitrage/storage/migrations/`). When PostgreSQL is unreachable, the engine keeps
running and buffers the rows in memory, up to a bound. Design: D14.

### Grafana dashboards

Locally: `http://127.0.0.1:3000`. On a server, run `make vps-tunnel` (it keeps running)
and open `http://127.0.0.1:13000`. Log in as `admin`.

| Dashboard | Source | Content |
|---|---|---|
| Arbitrage — live (home) | Prometheus | exchanges connected, valid books, latency, book age, reconnections and resyncs, best net spread per symbol and per pair, engine time, opportunities, Telegram, database |
| Arbitrage — history | PostgreSQL | opportunities in the time range (count, durations, max net spread, per hour, distribution, summary per pair, latest), net spread samples, time above the threshold, connector events |

Notes:
- The dashboards are generated by `src/arbitrage/monitoring/dashboards.py`. Change the
  code, then run `make dashboards`; the tests fail when the committed JSON is out of
  date.
- Grafana reads PostgreSQL as the read-only role `grafana_reader`.
- Prometheus keeps 15 days or 2 GB of metrics.
- Design: D15.

### Health and metrics

`GET /health` (`make health`) gives a global `status`:

| Status | Meaning | HTTP |
|---|---|---|
| `ok` | every book is valid | 200 |
| `starting` | first 60 s, until every book has been valid once | 200 |
| `degraded` | some books are valid, others not | 200 |
| `down` | no valid book | 503 |

A market that an exchange does not list (`TAO/USDC` on Bybit EU), or that the
configuration skips there (`LINK/USDC` on Bullish, D31), is not monitored there: it
appears in that exchange's `not_listed` list, outside `books` and the counts (D21).

Per exchange, `/health` gives the connection `state`, `reconnects`, `last_error`, the
age of the last message, and `lagging` (its stream arrives late, D18). Per book, it gives
`valid`, `reason`, `freshness` (`updated`, `quiet`, `lagging` or `stale`), age, `lag_ms`
(exchange timestamp to receive time of the last update), best bid and ask, and the
market constraints. It also reports
the Telegram queue and the database writer. The container health check uses it:
`(healthy)` in `make ps`.

Main metrics on `/metrics` (`make metrics`):

| Metric | Content |
|---|---|
| `arb_connector_connected{exchange}`, `arb_connector_reconnects_total` | connection state, session restarts |
| `arb_ws_messages_total{exchange}` | WebSocket frames received |
| `arb_exchange_latency_seconds{exchange}` | exchange event time → local receipt (histogram) |
| `arb_book_valid`, `arb_book_age_seconds{exchange,symbol}` | book usable for detection, time since its last update |
| `arb_book_update_interval_seconds`, `arb_book_resyncs_total{reason}` | time between two updates, resynchronisations |
| `arb_engine_update_seconds` | engine time per book update (target < 1 ms on average) |
| `arb_event_loop_delay_seconds` | delay of an event loop timer beyond its due time, measured every 250 ms: how long a received frame may wait while the engine is busy (part of the measured latency) |
| `arb_net_spread_bps{symbol,buy_exchange,sell_exchange}` | current net spread at the reference size |
| `arb_opportunities_open`, `arb_opportunities_total{outcome}` | open opportunities; finished ones, recorded or too short |
| `arb_opportunity_alerts_total`, `arb_telegram_messages_total`, `arb_telegram_queue_size` | alerts and Telegram sending |
| `arb_storage_connected`, `arb_storage_rows_written_total`, `arb_storage_rows_dropped_total` | database writer |
| `arb_build_info{version,revision,mode}` | deployed revision |

### Report on a run

`run-report` summarises a past or running window. It reads Prometheus, PostgreSQL and
the engine logs:

```bash
make vps-run-report START=2026-11-25T17:41:38Z END=2026-11-26T05:41:38Z
make vps-run-report START=12h          # the last 12 hours
make run-report START=1h               # local stack (profile monitoring)
```

The report contains:
- Scrapes and engine restarts.
- Per exchange: time connected, reconnections, message rate, latency p50, p95, p99 and
  mean.
- Per book: update rate, share of time valid, age, time between updates, resyncs.
- Engine time per update, and the event loop delay.
- Opportunities: recorded, too short, alerted, per pair and the highest ones.
- Net spread per pair: best value and when, share of samples at or above 0 and the
  threshold.
- Connector events.
- Warnings and rate-limit messages in the logs.
- Rows written and dropped, Telegram messages.

### Recording, replay and backtest

A recording holds the raw WebSocket frames, REST snapshots and markets of a period:
about 250 MB an hour for 6 exchanges × 3 symbols, several times more with the 12 assets
(record a subset with `--assets`). For KuCoin it also holds the answer of the REST
request that gives the connection its token (recording format 2, D23). Older
recordings (format 1) do not, and their replays leave KuCoin out. A replay feeds the
recorded data, with no network, through the same connectors and detection engine. It
checks that every live book is rebuilt identically, then reports what each threshold
would have detected.

```bash
make vps-record DURATION=30m             # on the server, into ~/arbitrage/data/recordings/
make vps-recordings                      # list them; "recording" while in progress
make vps-record-stop                     # end the recordings in progress early
make vps-replay FILE=20261125T145423Z.jsonl.gz ARGS="--thresholds 10 30 0.3%"
make vps-pull-recording FILE=20261125T145423Z.jsonl.gz   # then replay it locally:
make replay FILE=data/recordings/20261125T145423Z.jsonl.gz ARGS="--thresholds 10 30"
make record ARGS="--duration 10m --assets BTC"           # record locally
```

Replay options (`ARGS`):

| Option | Effect |
|---|---|
| `--thresholds 10 30 0.3%` | thresholds to compare, in bps or percent (default: `min_net_profit_bps`) |
| `--exchanges binance okx`, `--symbols BTC/USDC` | replay a subset of the recording |
| `--speed 0` | as fast as possible (default); `1` = real time, `10` = 10 times faster |
| `--telegram` | send the first threshold's alerts to Telegram, prefixed `REPLAY ·` (needs `TELEGRAM_*` in the environment) |
| `--json report.json` | also write the report as JSON |
| `--pairs 10` | pairs listed per threshold |

Recording options: `--duration 10m`, `--exchanges ...`, `--assets BTC ETH`. On the
server, the recorder runs detached: losing the SSH connection does not stop it. Its log
and summary are in `data/recordings/<name>.log`.

Reading the report:
- It gives, per threshold and per pair: opportunities, time open, durations, best net
  spread, theoretical profit and the alerts that would have been sent.
- It lists the best net spread of each pair whatever the threshold, i.e. how close the
  market came.
- Profits are upper bounds: no execution latency, no liquidity taken by others, no
  balances or transfers.
- Thresholds under `min_net_profit_usdc` / `reference_trade_size_usdc` (10 bps by
  default) behave like that value.
- A replay uses the exchanges of the recording, whichever server recorded them.
- `replay` exits with code 1 when a book is not rebuilt identically.

A replay is CPU-bound: about 3 times faster than real time on a desktop, about real time
on a 2-vCPU server. Replay long recordings locally. Design: D16.

### Phase 2 account check

Phase 2 trades `SOL/USDC` between Bullish and Gate EU from Strasbourg
([docs/PHASE2_ROADMAP.md](docs/PHASE2_ROADMAP.md)). The exchange keys are kept out of the
repository and out of `.env`, in `~/.arbitrage-secrets/exchange-keys.env` on the server
(directory 700, file 600). The server's own script `~/.arbitrage-secrets/enter-keys.sh`
asks for each value at a hidden prompt and never shows it:

```bash
ssh -t ubuntu@vps-ovh bash .arbitrage-secrets/enter-keys.sh
```

The file holds `GATEEU_API_KEY`, `GATEEU_API_SECRET`, `BULLISH_HMAC_PUBLIC_KEY` and
`BULLISH_HMAC_SECRET`. The account check reads it in a one-off container; the engine gets
it only in `live` mode ([Phase 2 execution](#phase-2-execution)).

```bash
make vps-account-check VPS=ovh               # read-only report
make vps-account-check VPS=ovh ARGS=--record # also writes the balances to exec_balances
```

For each exchange it shows the free and locked USDC and SOL, the account's own taker and
maker fees, and the market rules (minimum quantity, steps, minimum notional, market
orders), then the position's SOL quantity. Errors: a taker fee different from
`config/fees.yaml`, market orders not accepted, less than one position of free USDC or
SOL, a position below a market minimum. Warnings: less than half of the allocation,
funds locked. Exit code 0 (no error), 1 (errors) or 2 (the check could not run: keys,
configuration, exchange unreachable). The ledger tables (`exec_balances`,
`exec_positions`, `exec_orders`, `exec_fills`) are described in D38.

### Phase 2 execution

In `live` mode the engine of the Strasbourg server also trades the link (D39). On every
book change of the link it checks both directions and opens a position of 50 USDC when:

- both books are valid and their last update arrived within 500 ms of the exchange's
  timestamp;
- the net spread at 50 USDC is at least 15 bps, taker fees included;
- both prices are within 100 bps of the median mid price of OKX and Bybit EU;
- the engine's holdings cover it (at most 100 USDC and 100 USDC of SOL per exchange).

Both legs are market, fill-or-kill orders, sent together. A leg left alone is sent again
once, otherwise the filled leg is undone; the link then pauses for 30 minutes. Balances
are reconciled after each position and every minute.

**Switching real orders on is the owner's decision.** Check the accounts, set
`app.mode: live` in `config/config.yaml`, then deploy (not `vps-restart`: the keys are
passed when the container is created):

```bash
make vps-account-check VPS=ovh
```

```bash
make vps-deploy VPS=ovh
```

`vps-deploy` refuses to go live without the keys file. Telegram then shows `LIVE: real
orders on SOL/USDC Bullish <-> Gate EU`, the state and the holdings. To switch off, set
`app.mode: alert_only` and deploy again. The other servers only alert, whatever the mode.

**Telegram commands**, accepted from the owner's chat only (commands sent while the engine
was not running are dropped):

| Command | Effect |
|---|---|
| `/status` | state, holdings, today's result, blocked directions, last position |
| `/stop` | kill switch: no new position |
| `/resume` | account check, positions left open closed as settled, new holdings, trading again |
| `/report` | report on the last 24 hours |

**Kill switch** (no new position until `/resume`): `/stop`, a balance gap above
0.5 USDC, a position left unresolved (partial fill, unknown order state, failed undo), two
legs left alone within 24 hours, 5 API errors within 10 minutes, a ledger write that
fails. It survives a restart. After an unresolved position, settle it on the exchanges by
hand before `/resume`. **Pauses:** 30 minutes after a leg left alone; until midnight UTC
after 5 USDC of realised loss in a day.

**Daily report** at 07:00 UTC on the previous UTC day: positions by outcome, arbitrage
result, detected and realised spread, legs filled and median latencies per exchange, fees,
holdings and SOL revaluation. Every order and fill is in the ledger (`exec_orders`,
`exec_fills`); `exec_events` keeps starts, stops, resumes, pauses, balance gaps and
reports. `/health` gains an `execution` block: state, positions by outcome, reasons for
not trading, holdings.

## How detection works

For each symbol and each ordered pair of exchanges (buy on A, sell on B, both
directions), the engine re-evaluates the pair at every update of one of its two books.

It computes:
- the **net spread at the reference size** (`reference_trade_size_usdc`): VWAP of A's
  asks and B's bids for the same amount, taker fees on both legs, amortised rebalancing
  cost (`rebalancing_cost_bps`);
- the **maximum profitable size**, walking both books up to `max_trade_size_usdc`.

Amounts respect each market's amount step and minimums. Only valid books are used:
synchronised, not crossed, and fresh. A book is fresh when updated within
`max_book_age_ms`, or unchanged while every connection of its exchange keeps delivering
frames (D11). A fresh book is still excluded when its stream arrives late: its last
update came more than `max_exchange_lag_ms` after the exchange timestamp, or another book
of the same exchange received such a late update within `max_book_age_ms` (D18). The
first book after a (re)synchronisation is not judged by its own lag: a subscription
snapshot may carry the time of the book's last change (Phemex, D22).

Lifecycle of an opportunity:
1. It opens when the net spread reaches **both** `min_net_profit_bps` and
   `min_net_profit_usdc`.
2. It closes when the spread stays below for longer than `close_grace_ms`.
3. It is alerted and recorded only if it lasted at least `min_persistence_ms`, as
   `BTC/USDC | buy mexc -> sell okx | [10 bps : 34 bps] | 2400 ms`.

The threshold is **net**: `min_net_profit_bps: 10` is what remains after taker fees on
both legs and rebalancing. With the current fees, the gross price difference between the
two books must reach, at Strasbourg, about 22 bps between Bullish (0.005 %) and OKX or
Gate EU (0.10 %), 32 bps between OKX and Gate EU, 38 bps between Bullish and Bybit EU
(0.25 %) and 47 bps between Bybit EU and OKX or Gate EU; at Singapore about 22 bps
between MEXC (no fee on these pairs) and Binance or Bybit, and 32 bps between Binance and
Bybit. Exact conventions: D12.

## Configuration reference

### `config/config.yaml`

Every non-secret setting. It is validated at startup: an unknown key or an invalid value
stops the engine with an explicit message (`make logs`). The file is mounted read-only in
the container; after a change, run `docker compose restart engine` (`make vps-restart`).

| Key | Default | Meaning |
|---|---|---|
| `app.log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`; logs are JSON lines on stdout |
| `app.mode` | `alert_only` | `alert_only`; `live`: real orders on the execution link, from its server only, switched on by the owner ([Phase 2 execution](#phase-2-execution)) |
| `http.host`, `http.port` | `0.0.0.0`, `8100` | `/health` and `/metrics` inside the container (the port must match `docker-compose.yml`) |
| `servers` | `ovh: Strasbourg`, `sg: Singapore` | servers (name of `servers/<name>.env`) and the label that heads their Telegram messages |
| `exchanges.<id>.enabled` | see the file | `okx`, `bullish`, `gateeu`, `bybiteu`, `binance`, `mexc`, `bybit`; `phemex` and `kucoin` are suspended (`false`); `bitfinex`, `bitstamp`, `kraken`, `coinbase` and `whitebit` are excluded and refused when enabled ([docs/EXCLUDED_EXCHANGES.md](docs/EXCLUDED_EXCHANGES.md)) |
| `exchanges.<id>.server` | `okx`, `bullish`, `gateeu`, `bybiteu`: `ovh`; `binance`, `mexc`, `bybit`: `sg` | the server that monitors the exchange (`ARB_SERVER`); required for an enabled exchange |
| `exchanges.<id>.skip_assets` | `bullish`: `[LINK, NEAR, ADA]`; empty elsewhere | assets listed by the exchange but not monitored there (empty book, inactive market): handled like a market the exchange does not list (D31) |
| `assets` | 12 assets, `[BTC, ETH, SOL, XRP, ...]` | markets `<asset>/USDC` on every enabled exchange that lists them; TRX is not monitored (D34) |
| `reference_currency` | `USDC` | single reference currency, the only accepted value (D28) |
| `connectors.initial_sync_timeout_s` | `30` | maximum wait for the markets and first snapshot of a (re)sync |
| `connectors.silence_timeout_s` | `20` | no message at all from an exchange for this long: reconnect |
| `connectors.book_silence_timeout_s` | `90` | no update of one book for this long: reconnect |
| `connectors.reconnect_initial_delay_s`, `reconnect_max_delay_s` | `1`, `60` | exponential backoff with jitter between reconnections |
| `connectors.healthy_session_s` | `60` | a session this long resets the backoff |
| `connectors.max_resyncs_per_minute` | `5` | more sequence gaps than this on one book: reconnect |
| `connectors.rest_timeout_s` | `10` | timeout of REST calls (markets, snapshots) |
| `detection.order_book_depth` | `20` | levels kept per side |
| `detection.max_book_age_ms` | `1500` | freshness limit of a book (see D11) |
| `detection.max_exchange_lag_ms` | `1000` | an update received this long after its exchange timestamp excludes its book, and its exchange's books for `max_book_age_ms` (see D18) |
| `detection.min_net_profit_bps` | `10` | threshold on the net spread at the reference size, lower bound of the recorded range |
| `detection.min_net_profit_usdc` | `0.5` | threshold on the net profit at the reference size (0.5 USDC on 500 USDC: 10 bps, D33) |
| `detection.min_persistence_ms` | `300` | shorter opportunities are neither alerted nor recorded |
| `detection.close_grace_ms` | `200` | shorter dips below the threshold do not close an opportunity |
| `detection.reference_trade_size_usdc` | `500` | size of the reference evaluation (buy notional, before fees; 5,000 until D33) |
| `detection.max_trade_size_usdc` | `50000` | cap of the maximum profitable size |
| `detection.rebalancing_cost_bps` | `2` | amortised cost of rebalancing inventories, withdrawal fees included |
| `fees_file` | `fees.yaml` | fee schedule, relative to the configuration file |
| `execution.symbol`, `exchanges` | `SOL/USDC`, `[bullish, gateeu]` | phase 2 link (D35): a monitored `<asset>/USDC` market, two enabled exchanges of the same server; optional section (absent: no execution) |
| `execution.allocation_usdc`, `position_usdc` | `200`, `50` | capital per exchange and position size (D37); two positions must fit the allocation |
| `execution.min_net_profit_bps` | `15` | execution threshold, net at the position size; not below `detection.min_net_profit_bps` |
| `execution.daily_loss_limit_usdc` | `5` | realised loss per UTC day that pauses execution until midnight UTC |
| `execution.blocked_alert_after_h` | `24` | alert when a direction stays blocked by inventory this long |
| `execution.leg_alone_kill_switch.max_events`, `window_h`, `pause_min` | `2`, `24`, `30` | legs left alone that trigger the kill switch; pause after each one |
| `execution.api_errors_kill_switch.max_errors`, `window_min` | `5`, `10` | orders rejected or unanswered that trigger the kill switch |
| `execution.max_lag_ms` | `500` | execution freshness: each book's last update received at most this long after its exchange timestamp |
| `execution.price_coherence.reference_exchanges`, `max_deviation_bps` | `[okx, bybiteu]`, `100` | both legs' prices within this of the median mid price of these exchanges (same server, not the link's) |
| `execution.balance_tolerance_usdc` | `0.5` | gap between expected and read balances that triggers the kill switch |
| `execution.reconcile_interval_s` | `60` | balances read and sessions renewed this often; a failed start retried this often |
| `execution.order_timeout_s` | `10` | an order with no final state within this is `unknown` (kill switch) |
| `execution.daily_report_hour_utc` | `7` | hour of the daily Telegram report |
| `alerts.telegram.send_on_open`, `send_on_close` | `true` | opening and closing alerts |
| `alerts.telegram.cooldown_s` | `60` | no new opening alert for a pair within this after it closes |
| `alerts.telegram.max_messages_per_minute` | `20` | sending rate limit |
| `alerts.telegram.disconnect_alert_after_s` | `30` | system alert when an exchange stays disconnected this long |
| `alerts.telegram.book_invalid_alert_after_s` | `60` | system alert when a book of a connected exchange stays unusable this long |
| `alerts.telegram.system_alert_group_s` | `15` | system changes within this window form one message |
| `alerts.telegram.queue_max_size` | `500` | messages waiting; newer ones are dropped beyond this |
| `alerts.telegram.max_message_age_s` | `600` | a message not sent within this is dropped |
| `storage.postgres.host`, `port`, `database`, `user` | `postgres`, `5432`, `arbitrage`, `arbitrage` | database (password: `POSTGRES_PASSWORD`) |
| `storage.postgres.connect_timeout_s` | `10` | connection timeout |
| `storage.spread_sample_hz` | `1` | net spread samples per pair and second |
| `storage.spread_samples_retention_days` | `2` | days of samples kept before the current one (about 470 MB a day with the 104 pairs of Strasbourg, 1.7 GB with 380; see [Storage](#storage)) |
| `storage.max_buffered_spread_samples`, `max_buffered_records` | `100000`, `10000` | rows kept in memory while the database is unreachable |

### `config/fees.yaml`

Spot trading fees per exchange, as rates (`0.001` = 0.1 %). The values are the lowest
tier of each official schedule, without token discounts. The engine charges the taker
rate on both legs.

```yaml
exchanges:
  mexc:
    taker: 0
    maker: 0
    source: https://api.mexc.com/api/v3/exchangeInfo
    verified: 2026-12-04
    to_verify: true        # rate not read on the fee page itself: check it on your account
    note: ...
    markets:               # optional per-market override
      BTC/USDC: { taker: 0.0005, maker: 0, source: https://..., verified: 2026-12-04 }
```

The engine refuses to start if an enabled exchange has no entry. Entries marked
`to_verify` (currently MEXC and Bybit) are logged as `fees_to_verify` and listed in the
start message. Phemex and KuCoin, suspended, have no entry until their USDC rates are
checked.

Taker rates of the `<asset>/USDC` pairs (lowest tier, checked 2026-12-04; Bullish, Gate
EU and Bybit EU 2026-12-05; Bybit 2026-11-26):

| Exchange | Taker | Note |
|---|---|---|
| OKX | 0.10 % | Strasbourg |
| Bullish | 0.005 % | Strasbourg; "Individual", standard markets; 0.02 % on the "token markets" LINK, SUI, NEAR, AVAX (maker rebate 0.015 %) |
| Gate EU | 0.10 % | Strasbourg; VIP 0 (maker 0.10 %) |
| Bybit EU | 0.25 % | Strasbourg; VIP 0, one rate for maker and taker orders since 2026-10-05 (0.20 % from 250,000 EUR of assets) |
| MEXC | 0 % | Singapore; zero-fee pairs in `exchangeInfo` (to verify) |
| Binance | 0.095 % | Singapore; "USDC Promo" (maker 0.10 %) |
| Bybit | 0.10 % | Singapore; to verify |

With the 2 bps rebalancing cost, 10 bps net needs a gross difference of about 22 bps
between Bullish and OKX or Gate EU, 32 bps between OKX and Gate EU, 38 bps between
Bullish and Bybit EU, 47 bps between Bybit EU and OKX or Gate EU; 22 bps between MEXC and
Binance or Bybit, and 32 bps between Binance and Bybit. The entries of the excluded
exchanges are kept: Bitstamp 0.40 %, Kraken 0.80 %, Coinbase 0.50 %, WhiteBIT 0.10 %
(whose fee page states that new registrations of EU and EEA residents are suspended under
MiCA until WhiteBIT EU opens).

### Storage

`spread_samples` takes about 52 bytes per sample on disk (measured on 2026-12-06: 518 MB
for a whole day of the 116 pairs of D32, 10,022,400 samples). One sample per ordered pair
and per second gives:

| Assets | Pairs | Per day | Retention 2 days (shipped) | 30 days |
|---|---|---|---|---|
| 3 (BTC, ETH, SOL) | 90 | about 400 MB | at most about 1.2 GB | about 12 GB |
| 13, seven exchanges (Strasbourg, 2026-12-04) | 380 | about 1.7 GB | at most about 5.1 GB | about 52 GB |
| 13, OKX and Bitstamp (Strasbourg, D30) | 8 | about 37 MB | at most about 110 MB | about 1.1 GB |
| 13, OKX, Bitstamp, Bullish and Gate EU (Strasbourg, D31) | 78 | about 360 MB | at most about 1.1 GB | about 11 GB |
| 13, OKX, Bullish, Gate EU and Bybit EU (Strasbourg, D32) | 116 | 518 MB (measured) | at most about 1.6 GB | about 16 GB |
| 12 (no TRX), OKX, Bullish, Gate EU and Bybit EU (Strasbourg, shipped) | 104 | about 470 MB | at most about 1.4 GB | about 14 GB |

A whole day is dropped, hourly, once it is older than the retention: with 2 days, the
current day and the 2 days before it are kept. The shipped value fits the test server
(about 8 GB free, D24); raise it only where the disk allows. `make db-summary` shows the
sizes.

### `.env`

Secrets and host ports only; see [step 3](#3-fill-in-env) and `.env.example`. A change
needs the container to be recreated (`make up`, or `make vps-deploy` on a server).
`docker compose restart` keeps the old values. The exchange keys of phase 2 are not in
`.env`: see [Phase 2 account check](#phase-2-account-check).

## Exchanges

The exchanges are reached through [ccxt](https://github.com/ccxt/ccxt) (pinned version),
on their public spot market data, with no API key. Each connector's settings,
and the documented facts they rely on, are in
[src/arbitrage/connectors/exchanges.py](src/arbitrage/connectors/exchanges.py).

| Exchange | Order book stream | Integrity check | Documentation used |
|---|---|---|---|
| Binance (Singapore) | `<symbol>@depth@100ms` + 1000-level REST snapshot, every symbol on one connection | update ids `U`/`u` (ccxt), book resync | https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams |
| OKX | `books` (400 levels, 100 ms) | `seqId`/`prevSeqId` (ccxt), book resync | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel |
| MEXC (Singapore) | `spot@public.aggre.depth.v3.api.pb@100ms@<symbol>` (protobuf) + 5000-level REST snapshot | `fromVersion`/`toVersion` (this project), session restart | https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/diffdepth-stream |
| Bullish | `l2Orderbook` on `/trading-api/v1/market-data/orderbook` (complete top 100 in every message), every symbol on one connection | none needed: every message is a complete book | https://docs.exchange.bullish.com/websocket/public/market-data/orderbook |
| Gate EU | `spot.order_book` on `wss://api.gateeu.com/ws/v4/` (complete top 20 in every message; this project, ccxt uses the update channel and a REST snapshot) | none needed: every message is a complete book | https://www.gate.com/en-eu/docs/developers/apiv4/ws/en/ |
| Bybit EU | `orderbook.50.<symbol>` on `wss://stream.bybit.eu/v5/public/spot` (snapshot, then changes), like Bybit | none published (see Bybit); crossed book and silence checks | https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook |
| Bitstamp (excluded) | `order_book_<market>` (complete top 100 in every message; this project, ccxt only has the diff channel) | none needed: every message is a complete book; a crossed book is invalid until the next message | https://www.bitstamp.net/websocket/v2/ |
| Kraken (excluded) | WebSocket v2 `book`, depth 25 | CRC32 `checksum` of the top 10 (this project; ccxt disables it), session restart | https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book |
| Coinbase (excluded) | Advanced Trade `level2` (full depth) + `heartbeats`; updates dated by their `event_time` | `sequence_num` per connection (this project), session restart | https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/websocket/level2 |
| WhiteBIT (excluded) | `depth_subscribe` (100 levels) on `wss://wss.whitebit.com/ws` | `update_id`/`past_update_id` (this project), session restart | https://docs.whitebit.com/websocket/market-streams/depth |
| Bybit (Singapore) | `orderbook.50.<symbol>` (20 ms) | none published (snapshots reset the book) | https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook |
| Phemex (suspended) | `orderbook.subscribe` (30 levels, 20 ms; scaled integers) | none published (snapshot every 60 s) | https://phemex-docs.github.io/#spot-websocket-api |
| KuCoin (suspended) | `/spotMarket/level2Depth50:<symbol>` (complete top 50 every 100 ms) | none needed: every push is a complete book | https://www.kucoin.com/docs-new/3470070w0 |

Phemex and KuCoin are suspended since 2026-12-04 (too little interest). Bitstamp, Kraken
and Coinbase are excluded since 2026-12-05 (fees too high), and WhiteBIT (unstable
stream) ([docs/EXCLUDED_EXCHANGES.md](docs/EXCLUDED_EXCHANGES.md)). Their connectors and
tests are kept. Coinbase's `-USDC` products return the data of the matching `-USD`
products ("the same data as the matching -USD product"): its USDC books are its USD
books.

**Excluded: Bitfinex** (2026-11-26). Its book messages carry no exchange timestamp, so a
delayed stream cannot be detected and its latency cannot be measured. The connector code
is kept, but the configuration refuses `bitfinex: { enabled: true }`. The reason, the
documentation checked and the conditions for re-enabling it are in
[docs/EXCLUDED_EXCHANGES.md](docs/EXCLUDED_EXCHANGES.md).

Bullish, Gate EU and Bybit EU are authorised under MiCA (BaFin, MFSA and FMA; D31,
D32). Bybit EU has order books of its own, deeper than bybit.com's; its API keys are
reserved to "API broker" applications, which does not concern public market data.
Bullish Europe uses
Bullish's single order book; Gate EU has order books of its own, thinner than gate.com's
(10 to 20 levels per side on 2026-12-05). Bullish's best levels are small: its 20 best
`BTC/USDC` asks held about 1,000 USDC on 2026-12-05, so with `detection.order_book_depth`
20 its pairs had a net spread at the 5,000 USDC reference size only 3 to 4 % of the time
(D31); the 500 USDC of D33 fit in them (every Bullish pair is evaluated in the replay
fixture). In the first two hours of D31, Gate EU's stream stopped for more than 20 s seven
times (session restarts).

Symbols are normalised by ccxt and checked at every connection. `BTC/USDC` must resolve
to an active spot market quoted in USDC: `BTCUSDC`, `BTC-USDC`, `BTC_USDC`, `btcusdc` or
`XBTUSDC`. The
trading constraints of each market
(price and amount precision, minimum amount, minimum cost) are logged
(`market_discovered`) and shown in `/health`.

Markets of the 12 assets in USDC (2026-12-04): OKX, Binance and MEXC list all 12;
Bybit 11 (no `TAO/USDC`); and, excluded, WhiteBIT and Coinbase 12, Bitstamp 4 (BTC, ETH,
SOL, XRP), Kraken 8 (no TAO, SUI, NEAR, ARB). On 2026-12-05: Gate EU 12; Bybit EU 11 (no
`TAO/USDC`); Bullish 9 (no BNB, TAO, ARB), of which 6 are monitored (BTC, ETH, SOL, XRP,
SUI, AVAX). A market that an exchange does not list is not monitored there, and no
arbitrage of that asset involves that exchange. It is not a failure: `symbol_not_listed`
warning at each connection, no system alert, no spread samples for its pairs,
`not_listed` in `/health` (D21). A market that is listed but inactive is a failure:
`symbol_unavailable` error, book unusable. `exchanges.<id>.skip_assets` lists assets an
exchange lists but should not be monitored on (an empty book, which would restart the
session every `book_silence_timeout_s`, or an inactive market): they are handled as not
listed (D31). Bullish skips LINK and NEAR (books without any order for days on
2026-12-05) and ADA (inactive).

## Troubleshooting

| Symptom | Check / fix |
|---|---|
| The engine restarts in a loop | `make logs`: a configuration error names the invalid key; a missing `TELEGRAM_*` or `POSTGRES_PASSWORD` is reported as such |
| No Telegram message | Run `make telegram-test`. **HTTP 401**: wrong or revoked token; create or fix the token, then recreate the container (`make up`, `make vps-deploy`). **HTTP 403**: press Start in the bot, or add it back to the group. **HTTP 400 chat not found**: wrong `TELEGRAM_CHAT_ID`; see `make telegram-chat-id` |
| `.env` change ignored | `restart` keeps the old environment: `make up` (`make vps-deploy`) |
| `/health` is `degraded` or `down` | `make health`: `exchanges.<id>.last_error` and `books.<symbol>.reason`; `make logs` for `connector_disconnected` and `reconnect_scheduled` |
| An exchange never connects | `make vps-check` tests the reachability of every exchange; some refuse some countries or hosting providers. Disable it with `enabled: false` |
| Books `lagging` in `/health` | the exchange's stream arrives more than `max_exchange_lag_ms` late (network or exchange side); see `lag_ms` and the latency panel. The books come back once updates arrive in time |
| `exchange '...' cannot be enabled` | expected for Bitfinex, Kraken, Coinbase and WhiteBIT: they are excluded ([docs/EXCLUDED_EXCHANGES.md](docs/EXCLUDED_EXCHANGES.md)); set `enabled: false` |
| `an enabled exchange needs a server` or `unknown server` | tag it: `exchanges.<id>.server` with a name listed under `servers:` |
| Negative or odd latencies | the clock is not synchronised: `timedatectl status` |
| Port already in use | change `ENGINE_HTTP_PORT`, `POSTGRES_HOST_PORT`, `GRAFANA_HOST_PORT` or `PROMETHEUS_HOST_PORT` in `.env` |
| The engine cannot log in to PostgreSQL after a change of `POSTGRES_PASSWORD` | the password is set when the volume is created: `ALTER USER arbitrage PASSWORD '...'` in `make db-shell`, or keep the old one |
| Grafana login refused | `GRAFANA_ADMIN_PASSWORD` applies on the first start only: `make vps-grafana-password` |
| Disk filling up | the samples take about 470 MB a day with 104 pairs (1.7 GB with 380): lower `spread_samples_retention_days` ([Storage](#storage)); `make db-summary` shows the sizes |
| `symbol_not_listed` in the logs | expected for the markets an exchange does not list in USDC (e.g. `TAO/USDC` on Bybit EU) or skips (`exchanges.<id>.skip_assets`): they are not monitored there |
| One exchange's session restarts every 90 s (`no <symbol> order book update within 90 s`) | a listed market with no order at all sends nothing: add its asset to `exchanges.<id>.skip_assets` (D31) |
| No opportunity for hours | normal on liquid pairs: the net threshold needs a gross difference of 22 bps at least at Strasbourg (Bullish against OKX or Gate EU; 47 bps with Bybit EU against OKX or Gate EU) and at Singapore. The best net spreads per pair (`make vps-run-report`, Grafana) show how close the market came |

## Development

```bash
make install     # uv sync
make ci          # ruff + mypy --strict + pytest (offline)
make test        # pytest (offline)
make test-live   # tests against the real exchanges (network)
make bench       # detection engine time per book update (CPU only)
make dashboards  # regenerate the Grafana dashboards
make replay FILE=tests/fixtures/recording_7x3_20s.jsonl.gz   # offline backtest
make run         # run the engine on the host, reads .env (listens on 8100)
make help        # every target
```

The database tests (marked `db`) need `ARB_TEST_DATABASE_URL`; `make vps-test` runs them
against a throwaway PostgreSQL. A guardrail test (`tests/unit/test_execution_guardrails.py`,
D38, D39) keeps private API calls in `src/arbitrage/execution/` and key settings in its
`credentials.py`, allows order calls only in `execution/orders.py` (two endpoints, market
and fill-or-kill), and refuses any withdrawal or transfer call (until 2.6).

Project layout:

```
config/            configuration (YAML)
docs/              design decisions, phase 1 report
monitoring/        Prometheus configuration, Grafana provisioning and dashboards (JSON),
                   read-only database role for Grafana
src/arbitrage/
  config.py        configuration models and loading
  fees.py          fee schedule (config/fees.yaml) and the FeeProvider interface
  models.py        OrderBook, BookLevel, connector events
  connectors/      MarketDataConnector interface, ccxt connector, exchange profiles
  orderbook/       in-memory book store (validity, freshness)
  engine/          detection: book math (VWAP), market constraints, economics,
                   pair evaluation, opportunity lifecycle, event-driven engine, sinks
  alerts/          Telegram client, send queue (rate limits), message templates,
                   opportunity alerts (cooldown), system alerts, CLI (test, chat-id)
  storage/         PostgreSQL writer, records, spread sampler, phase 2 ledger,
                   migrations (SQL)
  execution/       phase 2: keys (credentials.py), account reads, account check, CLI;
                   in live mode: order gateways (orders.py), decision, position,
                   inventory, risk, engine, Telegram commands, daily report
  monitoring/      Grafana dashboards, generated in code
  replay/          recording format, recorder, replay of ccxt instances, player,
                   backtest (several thresholds), report, CLI
  dispatcher.py    fan-out of connector events (store, metrics, engine)
  metrics.py       Prometheus metrics
  health.py        /health and /metrics HTTP server
  healthcheck.py   container health probe
scripts/           ci.sh (lint, types, tests), remote.sh (server deployment and tests),
                   market_report.py (current metrics), run_report.py (report on a run),
                   db_summary.sql, engine_benchmark.py, record.py, replay.py,
                   grafana_check.py, grafana_password.py
tests/unit/        offline tests
tests/integration/ replay of a real recording (offline), live tests (marked `live`),
                   PostgreSQL tests (marked `db`)
tests/fixtures/    20 s recordings in USDC of BTC, ETH and SOL: seven exchanges (2026-12-04;
                   replays leave the excluded ones out) and the four Strasbourg exchanges
                   (2026-12-05)
```
