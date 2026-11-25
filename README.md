# Cross-exchange crypto arbitrage monitor — phase 1

Watches live public order books of `BTC/USDT`, `ETH/USDT` and `SOL/USDT` on several
exchanges and detects inter-exchange arbitrage opportunities net of all fees, using the
real depth of the books. **It never places orders and uses no private API key.**
USDT is the single reference currency: every amount is expressed in USDT
(see [docs/DECISIONS.md](docs/DECISIONS.md)).

> Status: **milestone 5 (observability and tools)**: live `BTC/ETH/SOL-USDT` books on
> Binance, OKX, Bybit, Phemex, MEXC and Bitfinex, detection of opportunities net of fees
> (VWAP over the real depth, maximum profitable size, lifecycle `[threshold : max]` +
> duration). Each opportunity sends a Telegram alert when it opens and when it closes
> (anti-spam, Telegram rate limits), along with system alerts. Opportunities, net spread
> samples (1 Hz) and connector events are recorded in PostgreSQL, with summary views.
> Prometheus and Grafana dashboards (live and history). Raw market data can be recorded
> and replayed offline as a detection backtest comparing several thresholds.

## Requirements

- Docker Engine (or Docker Desktop) with the Compose plugin (v2.24+).
- For development: [uv](https://docs.astral.sh/uv/) (Python 3.12 is used automatically).
- A synchronised system clock (NTP): exchange-to-local latency measurements compare the
  exchange timestamps with the local clock. On Linux: `timedatectl status` should show
  `System clock synchronized: yes`.

## Test server (OVH VPS)

The engine is deployed and tested on a remote VPS, driven over SSH from the development
machine: **nothing runs or listens locally**. The endpoints stay bound to `127.0.0.1` on
the server and are queried through SSH. Requirements on the development machine: `ssh`
access to the server (key-based, non-interactive), `rsync`, `make`, `python3`.

```bash
make vps-check       # prerequisites: docker, compose, NTP, disk, port, exchange reachability
make vps-env-init    # once: create the server .env (mode 600) from .env.example
make vps-env-edit    # edit the server .env (Telegram token and chat id)
make vps-test        # ruff + mypy --strict + offline tests, in a container on the server
make vps-test-live   # live tests against the real exchanges, from the server
make vps-bench       # detection engine time per book update, on the server
make vps-deploy      # copy the working tree, build the image, (re)start the stack
make vps-ps          # STATUS shows "(healthy)" while /health answers HTTP 200
make vps-health      # JSON status of every exchange and book
make vps-metrics     # Prometheus metrics (arb_*)
make vps-report      # latency, book update intervals, engine time, best net spreads
make vps-logs        # follow the JSON logs (Ctrl-C to quit)
make vps-netcut      # cut the engine network for OUTAGE_S seconds (default 30), then check recovery
make vps-telegram-chat-id  # list the chats that wrote to the bot, with their id
make vps-telegram-test     # send a Telegram test message with the server .env
make vps-db-summary  # opportunities, samples, connector events and disk usage in the database
make vps-db-shell    # psql on the history database
make vps-tunnel      # Grafana on 127.0.0.1:13000 and Prometheus on :19090, here, via SSH
make vps-grafana-password  # choose the Grafana admin password (asked here, hidden)
make vps-grafana-check     # Prometheus targets, Grafana data sources, every dashboard query
make vps-record DURATION=10m   # record raw market data on the server, detached from SSH
make vps-recordings  # list the recordings on the server, with the ones in progress
make vps-record-stop # stop the recordings in progress now (files closed properly)
make vps-replay FILE=<name> ARGS="--thresholds 10 30 0.3%"   # backtest a server recording
make vps-pull-recording FILE=<name>   # copy a server recording into data/recordings/
make vps-restart     # restart the engine (reloads config/)
make vps-down        # stop and remove the stack
make vps-ssh         # shell in the project directory on the server
```

- Default target: `ubuntu@vps-ovh`, project in `~/arbitrage`. Override with
  `REMOTE_HOST=user@host` and `REMOTE_DIR=dir`.
- Docker commands run through `sudo` (set `REMOTE_SUDO=` if the remote user is in the
  `docker` group).
- `vps-sync` (used by `vps-deploy`, `vps-test`, `vps-test-live`) mirrors the working tree
  with `rsync --delete`, excluding what `.gitignore` excludes. The server `.env` and
  `data/` are never overwritten nor deleted.
- The deployed revision (`git describe --always --dirty`) appears in the logs, in
  `/health` and in the `arb_build_info` metric.
- `vps-test` also starts a throwaway PostgreSQL (in memory) for the database tests, and
  removes it afterwards.
- The server stack includes Prometheus and Grafana (compose profile `monitoring`; set
  `REMOTE_PROFILES=` to leave them out).

## Quick start (local Docker)

The same stack can run on any Docker host (it publishes `127.0.0.1:8100`):

```bash
cp .env.example .env      # then fill in TELEGRAM_*, and POSTGRES_PASSWORD
make up                   # build and start in the background
make ps                   # STATUS shows "(healthy)" while /health answers HTTP 200
make health               # JSON status of every exchange and book
make metrics              # Prometheus metrics (arb_*)
make logs                 # JSON logs
make down
```

The stack has two services: `engine` and `postgres` (PostgreSQL 16, data in the
`arbitrage-postgres-data` volume). The engine refuses to start if `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_CHAT_ID` or `POSTGRES_PASSWORD` is missing. `make up-monitoring` also starts
Prometheus and Grafana (they need `GRAFANA_ADMIN_PASSWORD` and `GRAFANA_DB_PASSWORD`).

Endpoints (bound to `127.0.0.1` only):

| URL | Content |
|---|---|
| `http://127.0.0.1:8100/health` | `ok` / `starting` / `degraded` / `down` (HTTP 503), per-book state |
| `http://127.0.0.1:8100/metrics` | Prometheus metrics |
| `127.0.0.1:5432` | PostgreSQL (`arbitrage` database and user) |
| `http://127.0.0.1:3000` | Grafana (profile `monitoring`) |
| `http://127.0.0.1:9090` | Prometheus (profile `monitoring`) |

The host ports can be changed with `ENGINE_HTTP_PORT`, `POSTGRES_HOST_PORT`,
`GRAFANA_HOST_PORT` and `PROMETHEUS_HOST_PORT` in `.env`.
`/health` also reports the Telegram queue (`telegram`) and the database writer
(`storage`: connected, buffered and written rows, last error).

## Configuration

- `config/config.yaml` — every non-secret setting, validated at startup (an invalid value
  stops the service with an explicit message). It is mounted read-only in the container:
  edit it and run `docker compose restart engine`.
- `config/fees.yaml` — spot trading fees per exchange (lowest tier of the official
  schedules), each with its source URL and verification date; `to_verify: true` marks
  rates to confirm (currently Phemex and MEXC, logged as `fees_to_verify` at startup).
  The service refuses to start if an enabled exchange has no fees.
- `.env` — secrets only, never committed (see `.env.example`).

## Detection

For each symbol and each ordered pair of exchanges (buy on A, sell on B, both directions),
the engine evaluates, at every update of one of the two books:

- the **net spread at the reference size** (`reference_trade_size_usdt`): VWAP of A's
  asks and B's bids for the same amount, taker fees on both legs, amortised rebalancing
  cost (`rebalancing_cost_bps`); compared with the thresholds `min_net_profit_bps` and
  `min_net_profit_usdt`;
- the **maximum profitable size**, walking both books up to `max_trade_size_usdt`.

Amounts respect each market's amount step and minimums. Only valid books are used (fresh,
not crossed, synchronised). An opportunity starts when the net spread reaches the
threshold, ends when it falls below for longer than `close_grace_ms`, and is reported
only if it lasted at least `min_persistence_ms`, as
`BTC/USDT | buy mexc -> sell bybit | [10 bps : 34 bps] | 2400 ms`. The exact conventions
are in [docs/DECISIONS.md](docs/DECISIONS.md) D12.

The threshold is **net**: `min_net_profit_bps: 10` is what remains after taker fees on
both legs and rebalancing. With the current fees, the price difference between the two
books must reach about 17 bps (Bitfinex and MEXC) to 32 bps (two exchanges at 0.1 %).

Engine metrics: `arb_engine_update_seconds` (time per book update, target < 1 ms on
average), `arb_net_spread_bps{symbol,buy_exchange,sell_exchange}` (current net spread at
the reference size, NaN when not evaluable), `arb_opportunities_open`,
`arb_opportunities_total{...,outcome="recorded"|"too_short"}`, `arb_engine_errors_total`.

## Telegram alerts

Set up once:

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and put its token in
   `TELEGRAM_BOT_TOKEN`.
2. Send any message to the bot (or add it to a group and write there), then run
   `make telegram-chat-id` (`make vps-telegram-chat-id`). It prints
   `TELEGRAM_CHAT_ID=<id>` for each chat that wrote to the bot in the last 24 hours.
3. Put that id in `TELEGRAM_CHAT_ID` and check with `make telegram-test`
   (`make vps-telegram-test`).

Messages:

- an opening alert (net spread and profit at the reference size, VWAPs, fees, maximum
  profitable size, book ages) and a closing alert (range `[threshold : max]`, duration,
  peak) per opportunity;
- system alerts: an exchange disconnected for 30 s, a book unusable for 60 s, and their
  recoveries, grouped over 15 s;
- start and stop messages.

After a pair closes, its new opportunities are not alerted during `cooldown_s` (still
recorded). Sending follows the Telegram limits (1 message per second,
`max_messages_per_minute`, waits on HTTP 429). Rules: [docs/DECISIONS.md](docs/DECISIONS.md)
D13.

Metrics:

- `arb_telegram_messages_total{kind,outcome}`
- `arb_telegram_retries_total{reason}`
- `arb_telegram_queue_size`
- `arb_opportunity_alerts_total{outcome}`

## History (PostgreSQL)

| Table / view | Content |
|---|---|
| `opportunities` | one row per finished opportunity: `[threshold_bps : max_net_bps]` (`net_bps_range`), start, end, duration, close reason, context of the peak |
| `spread_samples` (`spread_samples_view`) | net spread at the reference size of every pair, every second, even below the threshold (NULL when not evaluable); one partition per day, kept `spread_samples_retention_days` |
| `connector_events` | connections, disconnections, resynchronisations |
| `opportunity_summary`, `opportunity_summary_by_asset` | count, median and max duration, median, p90 and max of `max_net_bps` |
| `opportunity_max_net_bps_distribution` | opportunities per 5 bps bucket of `max_net_bps` |

```bash
make vps-db-summary   # summary, latest opportunities, best pairs of the last hour, disk usage
make vps-db-shell     # psql, e.g. SELECT * FROM opportunity_summary;
```

The schema is created and upgraded by versioned migrations
(`src/arbitrage/storage/migrations/`) when the engine connects. If PostgreSQL is
unreachable, the engine keeps running and buffers the rows (bounded). Measured volume:
about 400 MB a day of samples with 90 pairs, about 12 GB for the default 30 days. Lower
`spread_samples_retention_days` on a small disk. Design: [docs/DECISIONS.md](docs/DECISIONS.md)
D14.

Metrics:

- `arb_storage_connected`
- `arb_storage_buffered_rows{table}`
- `arb_storage_rows_written_total{table}`
- `arb_storage_rows_dropped_total{table,reason}`

## Monitoring (Prometheus and Grafana)

On the VPS, open the web interfaces through an SSH tunnel, then browse
`http://127.0.0.1:13000` (Grafana, user `admin`) and `http://127.0.0.1:19090`
(Prometheus):

```bash
make vps-tunnel            # keeps running; Ctrl-C closes the tunnel
make vps-grafana-password  # set or change the Grafana admin password (hidden prompt)
make vps-grafana-check     # every target up, every data source healthy, every panel query OK
```

| Dashboard | Source | Content |
|---|---|---|
| Arbitrage — live (home) | Prometheus | exchanges connected, valid books, latency, book age, reconnections and resyncs, best net spread per symbol and per pair, engine time, opportunities, Telegram, database |
| Arbitrage — history | PostgreSQL | opportunities in the time range (count, durations, max net spread, per hour, distribution, summary per pair, latest), net spread samples, time above the threshold, connector events |

The dashboards are generated by `src/arbitrage/monitoring/dashboards.py`: change the code,
then run `make dashboards` (the tests fail when the committed JSON is out of date).
Grafana reads PostgreSQL as the read-only role `grafana_reader`. Prometheus keeps 15
days or 2 GB (`PROMETHEUS_RETENTION_TIME`, `PROMETHEUS_RETENTION_SIZE`). Design:
[docs/DECISIONS.md](docs/DECISIONS.md) D15.

## Recording, replay and backtest

A recording holds the raw WebSocket frames, the REST snapshots and the markets of a
period, about 250 MB an hour for 6 exchanges × 3 symbols. A replay feeds them, with no
network, through the same connectors and detection engine. It checks that every book of
the live run is rebuilt identically, then reports what each threshold would have
detected:

```bash
make vps-record DURATION=30m             # on the server, into ~/arbitrage/data/recordings/
make vps-recordings                      # list them; "recording" while in progress
make vps-record-stop                     # end the recordings in progress early
make vps-replay FILE=20261125T145423Z.jsonl.gz ARGS="--thresholds 10 30 0.3%"
make vps-pull-recording FILE=20261125T145423Z.jsonl.gz   # or replay it here:
make replay FILE=data/recordings/20261125T145423Z.jsonl.gz ARGS="--thresholds 10 30"
```

Replay options (`ARGS`):

| Option | Effect |
|---|---|
| `--thresholds 10 30 0.3%` | thresholds to compare, in bps or percent (default: `min_net_profit_bps`) |
| `--exchanges binance okx`, `--symbols BTC/USDT` | replay a subset of the recording |
| `--speed 0` | as fast as possible (default); `1` = real time, `10` = 10 times faster |
| `--telegram` | send the first threshold's alerts to Telegram, prefixed `REPLAY ·` (off by default; needs `TELEGRAM_*` in the environment, as in the server `.env`) |
| `--json report.json` | also write the report as JSON |
| `--pairs 10` | pairs listed per threshold |

Recording options: `--duration 10m`, `--exchanges ...`, `--assets BTC ETH`. On the
server, the recorder runs detached (`docker compose run --detach`): closing the terminal
or losing the SSH connection does not stop it. Its log and final summary are in
`data/recordings/<name>.log`.

The report gives, per threshold and per pair:
- opportunities, per hour, time open, median and longest duration, best net spread;
- the theoretical profit at opening, at the reference size and at the maximum profitable
  size;
- the alerts that would have been sent.

It also lists the best net spread observed for each pair, whatever the threshold: how
close the market came to a threshold that gave nothing.

Profits are upper bounds: there is no execution latency, liquidity taken by others,
balances or transfers. An opportunity also needs `min_net_profit_usdt` at the reference
size: with 5 USDT on 5,000 USDT, thresholds under 10 bps change nothing. `replay` exits
with code 1 when a book is not rebuilt identically. A replay is CPU-bound:
- about 3 times faster than real time on a desktop;
- about real time on the VPS.

Pull long recordings and replay them locally. Design and limits:
[docs/DECISIONS.md](docs/DECISIONS.md) D16.

## Development

```bash
make install     # uv sync
make ci          # ruff + mypy --strict + pytest (offline)
make bench       # detection engine time per book update (CPU only, no network)
make test-live   # tests against the real exchanges (network)
make telegram-test  # send a Telegram test message with the .env values
make db-summary     # database summary (local stack)
make dashboards  # regenerate the Grafana dashboards from src/arbitrage/monitoring/
make monitoring-check  # Prometheus targets, Grafana and every dashboard query (local stack)
make record ARGS="--duration 60"   # record here (network)
make replay FILE=tests/fixtures/recording_6x3_20s.jsonl.gz   # offline backtest
make run         # run the engine on the host, reads .env (listens on 8100)
```

## Project layout

```
config/            configuration (YAML)
docs/              design decisions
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
  storage/         PostgreSQL writer, records, spread sampler, migrations (SQL)
  monitoring/      Grafana dashboards, generated in code
  replay/          recording format, recorder, replay of ccxt instances, player,
                   backtest (several thresholds), report, CLI
  dispatcher.py    fan-out of connector events (store, metrics, engine)
  metrics.py       Prometheus metrics
  health.py        /health and /metrics HTTP server
  healthcheck.py   container health probe
scripts/           ci.sh (lint, types, tests), remote.sh (VPS deployment and tests),
                   market_report.py (metrics summary), engine_benchmark.py,
                   db_summary.sql (database summary), record.py, replay.py,
                   grafana_check.py, grafana_password.py
tests/unit/        offline tests
tests/integration/ replay of a real recording (offline), live tests (marked `live`),
                   PostgreSQL tests (marked `db`, need ARB_TEST_DATABASE_URL; run by
                   `make vps-test`)
tests/fixtures/    20 s recording of the six exchanges (replay tests)
```

## Exchanges

All six exchanges are reached through [ccxt](https://github.com/ccxt/ccxt) (pinned
version) on their public spot market data; no API key is used. Each connector's settings,
and the documented facts they rely on, are in
[src/arbitrage/connectors/exchanges.py](src/arbitrage/connectors/exchanges.py).

| Exchange | Order book stream | Integrity check | Documentation used |
|---|---|---|---|
| Binance | `<symbol>@depth@100ms` + 1000-level REST snapshot | update ids `U`/`u` (ccxt), book resync | https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams |
| OKX | `books` (400 levels, 100 ms) | `seqId`/`prevSeqId` (ccxt), book resync | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel |
| Bybit | `orderbook.50.<symbol>` (20 ms) | none published (snapshots reset the book) | https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook |
| Phemex | `orderbook.subscribe` (30 levels, 20 ms; scaled integers) | none published (snapshot every 60 s) | https://phemex-docs.github.io/#spot-websocket-api |
| MEXC | `spot@public.aggre.depth.v3.api.pb@100ms@<symbol>` (protobuf) + 5000-level REST snapshot | `fromVersion`/`toVersion` (this project), session restart | https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/diffdepth-stream |
| Bitfinex | `book` P0/F0, 25 levels | CRC32 checksum of the top 25 levels (ccxt), session restart | https://docs.bitfinex.com/reference/ws-public-books |

Symbols are normalised by ccxt and checked at every connection: `BTC/USDT` must resolve
to an active spot market quoted in USDT (`BTCUSDT`, `BTC-USDT`, `sBTCUSDT`, or `tBTCUST`
on Bitfinex, which calls Tether `UST`). The trading constraints of each market (price
and amount precision, minimum amount, minimum cost in USDT) are logged
(`market_discovered`) and shown in `/health`.

A book is used only while it is fresh: updated within `max_book_age_ms`, or unchanged
but carried by connections that are all still delivering frames (see
[docs/DECISIONS.md](docs/DECISIONS.md) D11). `/health` shows each book's `freshness`
(`updated`, `quiet` or `stale`).

`make vps-report` summarises, per exchange, the latency between the exchange's event time
and local receipt and the time between two updates of each book, then the engine time per
update, the best current net spreads and the finished opportunities per pair.
