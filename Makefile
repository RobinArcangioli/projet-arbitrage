SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose
# Every profile, so that `down` and `ps` also cover Prometheus and Grafana.
COMPOSE_ALL := $(COMPOSE) --profile monitoring
ENGINE_HTTP_PORT ?= $(shell grep -E '^ENGINE_HTTP_PORT=' .env 2>/dev/null | cut -d= -f2)
ENGINE_HTTP_PORT := $(or $(ENGINE_HTTP_PORT),8100)
PROMETHEUS_HOST_PORT ?= $(shell grep -E '^PROMETHEUS_HOST_PORT=' .env 2>/dev/null | cut -d= -f2)
PROMETHEUS_HOST_PORT := $(or $(PROMETHEUS_HOST_PORT),9090)

.PHONY: help
help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

# ---- local development (uv) ----------------------------------------------------------

.PHONY: install
install: ## Install the locked dependencies into .venv
	uv sync --frozen

.PHONY: lint
lint: ## Ruff lint + format check
	uv run ruff check src tests scripts
	uv run ruff format --check src tests scripts

.PHONY: format
format: ## Apply ruff formatting and safe fixes
	uv run ruff format src tests scripts
	uv run ruff check --fix src tests scripts

.PHONY: typecheck
typecheck: ## Mypy (strict)
	uv run mypy

.PHONY: test
test: ## Unit + offline integration tests
	uv run pytest

.PHONY: test-live
test-live: ## Tests against real exchanges (network required)
	uv run pytest -m live

.PHONY: ci
ci: ## Local CI: lint, format check, type check, offline tests
	scripts/ci.sh

.PHONY: bench
bench: ## Detection engine time per book update (target < 1 ms)
	uv run python scripts/engine_benchmark.py

.PHONY: dashboards
dashboards: ## Regenerate the Grafana dashboards (monitoring/grafana/dashboards/*.json)
	uv run python -m arbitrage.monitoring.dashboards

.PHONY: record
record: ## Record raw market data here (ARGS="--duration 10m --assets BTC")
	uv run python scripts/record.py $(ARGS)

.PHONY: replay
replay: ## Backtest a recording (FILE=data/recordings/x.jsonl.gz ARGS="--thresholds 10 30")
	uv run python scripts/replay.py $(FILE) $(ARGS)

.PHONY: run
run: .env ## Run the engine on the host (without Docker)
	uv run python -m arbitrage

# ---- Docker --------------------------------------------------------------------------

.env:
	@echo "Missing .env — create it with: cp .env.example .env  (then fill in the values)" >&2
	@exit 1

.PHONY: build
build: ## Build the engine image
	$(COMPOSE) build

.PHONY: up
up: .env ## Build and start the engine and PostgreSQL in the background
	$(COMPOSE) up -d --build

.PHONY: up-monitoring
up-monitoring: .env ## Same, plus Prometheus and Grafana (profile monitoring)
	$(COMPOSE_ALL) up -d --build

.PHONY: down
down: ## Stop and remove the stack, monitoring included (named volumes are kept)
	$(COMPOSE_ALL) down

.PHONY: logs
logs: ## Follow the logs of all services
	$(COMPOSE_ALL) logs -f --tail=200

.PHONY: ps
ps: ## Show service status (including health)
	$(COMPOSE_ALL) ps

.PHONY: monitoring-check
monitoring-check: .env ## Check Prometheus targets, Grafana and every dashboard query
	python3 scripts/grafana_check.py

.PHONY: health
health: ## Query the engine /health endpoint
	@curl -fsS http://127.0.0.1:$(ENGINE_HTTP_PORT)/health | python3 -m json.tool

.PHONY: metrics
metrics: ## Show the engine arb_* metrics
	@curl -fsS http://127.0.0.1:$(ENGINE_HTTP_PORT)/metrics | grep -E '^arb_' | grep -v '_created'

.PHONY: telegram-test
telegram-test: .env ## Send a Telegram test message with the .env token and chat id
	$(COMPOSE) run --rm --no-deps engine python -m arbitrage.alerts.cli test

.PHONY: telegram-chat-id
telegram-chat-id: .env ## List the chats that wrote to the bot, with their TELEGRAM_CHAT_ID
	$(COMPOSE) run --rm --no-deps engine python -m arbitrage.alerts.cli chat-id

.PHONY: db-shell
db-shell: ## psql shell on the history database
	$(COMPOSE) exec postgres psql -U arbitrage -d arbitrage

.PHONY: db-summary
db-summary: ## Opportunities, samples, connector events and disk usage in the database
	$(COMPOSE) exec -T postgres psql -U arbitrage -d arbitrage -P pager=off -q -f - < scripts/db_summary.sql

.PHONY: run-report
run-report: ## Report on a run of the local stack (START=2026-11-25T17:41:38Z or START=1h, END=now)
	python3 scripts/run_report.py --start $(or $(START),1h) $(if $(END),--end $(END)) \
		--prometheus http://127.0.0.1:$(PROMETHEUS_HOST_PORT) $(ARGS)

# ---- servers (over SSH; nothing listens locally) ------------------------------------
# Each server is described in servers/<name>.env; the default is sg, the Singapore VPS
# (docs/DECISIONS.md D25, D26). VPS=<name> picks another one for one command
# (make vps-deploy VPS=ovh); make vps-use VPS=<name> keeps the choice for the next ones.
# vps-run-report, vps-grafana-* and vps-tunnel need the monitoring profile, which only
# runs on the OVH server.

REMOTE := scripts/remote.sh

.PHONY: vps-check vps-env-init vps-env-edit vps-sync vps-deploy vps-test vps-test-live vps-bench \
	vps-telegram-test vps-telegram-chat-id vps-db-shell vps-db-summary \
	vps-health vps-metrics vps-report vps-run-report vps-account-check vps-netcut vps-ps vps-logs vps-restart vps-down vps-ssh \
	vps-grafana-check vps-grafana-password vps-tunnel \
	vps-record vps-recordings vps-record-stop vps-replay vps-pull-recording
vps-servers: ## VPS: list the servers (servers/*.env), marking the one in use
	@$(REMOTE) servers
vps-use: ## VPS: use the server VPS=<name> for the next vps-* commands (saved in .vps)
	@$(REMOTE) use $(VPS)
vps-check: ## VPS: check prerequisites (docker, NTP, disk, port, exchanges)
	@$(REMOTE) check
vps-env-init: ## VPS: create the server .env from .env.example (once)
	@$(REMOTE) env-init
vps-env-edit: ## VPS: edit the server .env (secrets)
	@$(REMOTE) env-edit
vps-sync: ## VPS: copy the working tree to the server
	@$(REMOTE) sync
vps-deploy: ## VPS: sync, build and (re)start the stack
	@$(REMOTE) deploy
vps-test: ## VPS: lint, type check and offline tests in a container on the server
	@$(REMOTE) test
vps-test-live: ## VPS: live exchange tests from the server
	@$(REMOTE) test-live
vps-bench: ## VPS: detection engine time per book update, on the server
	@$(REMOTE) bench
vps-telegram-test: ## VPS: send a Telegram test message (server .env)
	@$(REMOTE) telegram-test
vps-telegram-chat-id: ## VPS: list the chats that wrote to the bot (to fill TELEGRAM_CHAT_ID)
	@$(REMOTE) telegram-chat-id
vps-db-shell: ## VPS: psql shell on the history database
	@$(REMOTE) db-shell
vps-db-summary: ## VPS: opportunities, samples and connector events in the database
	@$(REMOTE) db-summary
vps-health: ## VPS: engine /health
	@$(REMOTE) health
vps-metrics: ## VPS: engine arb_* metrics
	@$(REMOTE) metrics
vps-report: ## VPS: latency, book update intervals, engine time, spreads, opportunities
	@$(REMOTE) report
vps-run-report: ## VPS: report on a live run (START=2026-11-25T17:41:38Z or START=12h, END=now)
	@$(REMOTE) run-report --start $(or $(START),1h) $(if $(END),--end $(END)) $(ARGS)
vps-account-check: ## VPS: read-only check of the execution accounts (ARGS=--record: balances to the ledger)
	@$(REMOTE) account-check $(ARGS)
vps-grafana-check: ## VPS: Prometheus targets, Grafana data sources, every dashboard query
	@$(REMOTE) grafana-check
vps-grafana-password: ## VPS: choose the Grafana admin password (asked here, hidden)
	@$(REMOTE) grafana-password
vps-tunnel: ## VPS: open Grafana (127.0.0.1:13000) and Prometheus (:19090) here, via SSH
	@$(REMOTE) tunnel
vps-record: ## VPS: record on the server, detached from SSH (DURATION=10m, ARGS="--assets BTC")
	@$(REMOTE) record --duration $(or $(DURATION),60) $(ARGS)
vps-recordings: ## VPS: list the recordings on the server, with the ones in progress
	@$(REMOTE) recordings
vps-record-stop: ## VPS: stop the recordings in progress now (files closed properly)
	@$(REMOTE) record-stop
vps-replay: ## VPS: backtest a server recording (FILE=name ARGS="--thresholds 10 30 0.3%")
	@$(REMOTE) replay $(FILE) $(ARGS)
vps-pull-recording: ## VPS: copy a server recording into data/recordings/ (FILE=name)
	@$(REMOTE) pull-recording $(FILE)
vps-netcut: ## VPS: simulate a network outage of the engine (OUTAGE_S=30)
	@$(REMOTE) netcut $(or $(OUTAGE_S),30)
vps-ps: ## VPS: service status
	@$(REMOTE) status
vps-logs: ## VPS: follow the logs (Ctrl-C to quit)
	@$(REMOTE) logs
vps-restart: ## VPS: restart the engine (reloads config/)
	@$(REMOTE) restart
vps-down: ## VPS: stop and remove the stack
	@$(REMOTE) down
vps-ssh: ## VPS: shell in the project directory
	@$(REMOTE) ssh
