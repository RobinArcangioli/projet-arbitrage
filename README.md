# Cross-exchange crypto arbitrage monitor — phase 1

Watches live public order books of `BTC/USDT`, `ETH/USDT` and `SOL/USDT` on several
exchanges and detects inter-exchange arbitrage opportunities net of all fees, using the
real depth of the books. **It never places orders and uses no private API key.**
USDT is the single reference currency: every amount is expressed in USDT
(see [docs/DECISIONS.md](docs/DECISIONS.md)).

> Status: **milestone 1 (foundation)** — configuration, structured logs, Docker stack,
> Binance connector with live `BTC/ETH/SOL-USDT` books, `/health` and `/metrics`.
> Detection, Telegram alerts and storage arrive in later milestones.

## Requirements

- Docker Engine (or Docker Desktop) with the Compose plugin (v2.24+).
- For development: [uv](https://docs.astral.sh/uv/) (Python 3.12 is used automatically).
- A synchronised system clock (NTP): exchange-to-local latency measurements compare the
  exchange timestamps with the local clock. On Linux: `timedatectl status` should show
  `System clock synchronized: yes`.

## Quick start (Docker)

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
- `.env` — secrets only, never committed (see `.env.example`).

## Development

```bash
make install     # uv sync
make ci          # ruff + mypy --strict + pytest (offline)
make test-live   # tests against the real exchanges (network)
make run         # run the engine on the host, reads .env
```

## Project layout

```
config/            configuration (YAML)
docs/              design decisions
src/arbitrage/
  config.py        configuration models and loading
  models.py        OrderBook, BookLevel, connector events
  connectors/      MarketDataConnector interface, ccxt connector, exchange profiles
  orderbook/       in-memory book store (validity, freshness)
  dispatcher.py    fan-out of connector events
  metrics.py       Prometheus metrics
  health.py        /health and /metrics HTTP server
tests/unit/        offline tests
tests/integration/ live tests (marked `live`)
```

## Exchange API references

| Exchange | WebSocket documentation used |
|---|---|
| Binance (spot) | https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams |

Other exchanges are added in milestone 2.
