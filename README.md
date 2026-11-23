# Cross-exchange crypto arbitrage monitor — phase 1

Watches live public order books of `BTC/USDT`, `ETH/USDT` and `SOL/USDT` on several
exchanges and detects inter-exchange arbitrage opportunities net of all fees, using the
real depth of the books. **It never places orders and uses no private API key.**
USDT is the single reference currency: every amount is expressed in USDT
(see [docs/DECISIONS.md](docs/DECISIONS.md)).

> Status: **milestone 3 (detection engine)**: live `BTC/ETH/SOL-USDT` books on Binance,
> OKX, Bybit, Phemex, MEXC and Bitfinex, market discovery with trading constraints, and
> detection of opportunities net of fees (VWAP over the real depth, maximum profitable
> size, reliability filters, lifecycle `[threshold : max]` + duration). Opportunities are
> logged (`opportunity_opened` / `opportunity_closed`); Telegram alerts and storage arrive
> in milestone 4.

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
make vps-env-edit    # edit the server .env (real Telegram values needed from milestone 4)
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

## Quick start (local Docker)

The same stack can run on any Docker host (it publishes `127.0.0.1:8100`):

```bash
cp .env.example .env      # then fill in TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
make up                   # build and start in the background
make ps                   # STATUS shows "(healthy)" while /health answers HTTP 200
make health               # JSON status of every exchange and book
make metrics              # Prometheus metrics (arb_*)
make logs                 # JSON logs
make down
```

The service refuses to start if `TELEGRAM_BOT_TOKEN` or `TELEGRAM_CHAT_ID` is missing.
Until Telegram alerts exist (milestone 4) any non-empty value works.

Endpoints (bound to `127.0.0.1` only):

| URL | Content |
|---|---|
| `http://127.0.0.1:8100/health` | `ok` / `starting` / `degraded` / `down` (HTTP 503), per-book state |
| `http://127.0.0.1:8100/metrics` | Prometheus metrics |

The host port can be changed with `ENGINE_HTTP_PORT` in `.env`.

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

Engine metrics: `arb_engine_update_seconds` (time per book update, target < 1 ms on
average), `arb_net_spread_bps{symbol,buy_exchange,sell_exchange}` (current net spread at
the reference size, NaN when not evaluable), `arb_opportunities_open`,
`arb_opportunities_total{...,outcome="recorded"|"too_short"}`, `arb_engine_errors_total`.

## Development

```bash
make install     # uv sync
make ci          # ruff + mypy --strict + pytest (offline)
make bench       # detection engine time per book update (CPU only, no network)
make test-live   # tests against the real exchanges (network)
make run         # run the engine on the host, reads .env (listens on 8100)
```

## Project layout

```
config/            configuration (YAML)
docs/              design decisions
src/arbitrage/
  config.py        configuration models and loading
  fees.py          fee schedule (config/fees.yaml) and the FeeProvider interface
  models.py        OrderBook, BookLevel, connector events
  connectors/      MarketDataConnector interface, ccxt connector, exchange profiles
  orderbook/       in-memory book store (validity, freshness)
  engine/          detection: book math (VWAP), market constraints, economics,
                   pair evaluation, opportunity lifecycle, event-driven engine, sinks
  dispatcher.py    fan-out of connector events (store, metrics, engine)
  metrics.py       Prometheus metrics
  health.py        /health and /metrics HTTP server
  healthcheck.py   container health probe
scripts/           ci.sh (lint, types, tests), remote.sh (VPS deployment and tests),
                   market_report.py (metrics summary), engine_benchmark.py
tests/unit/        offline tests
tests/integration/ live tests (marked `live`)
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
