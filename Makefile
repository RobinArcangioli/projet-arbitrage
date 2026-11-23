SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose
ENGINE_HTTP_PORT ?= $(shell grep -E '^ENGINE_HTTP_PORT=' .env 2>/dev/null | cut -d= -f2)
ENGINE_HTTP_PORT := $(or $(ENGINE_HTTP_PORT),8100)

.PHONY: help
help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# ---- local development (uv) ----------------------------------------------------------

.PHONY: install
install: ## Install the locked dependencies into .venv
	uv sync --frozen

.PHONY: lint
lint: ## Ruff lint + format check
	uv run ruff check src tests
	uv run ruff format --check src tests

.PHONY: format
format: ## Apply ruff formatting and safe fixes
	uv run ruff format src tests
	uv run ruff check --fix src tests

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
ci: lint typecheck test ## Local CI: lint, type check, tests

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
up: .env ## Build and start the stack in the background
	$(COMPOSE) up -d --build

.PHONY: down
down: ## Stop and remove the stack (named volumes are kept)
	$(COMPOSE) down

.PHONY: logs
logs: ## Follow the logs of all services
	$(COMPOSE) logs -f --tail=200

.PHONY: ps
ps: ## Show service status (including health)
	$(COMPOSE) ps

.PHONY: health
health: ## Query the engine /health endpoint
	@curl -fsS http://127.0.0.1:$(ENGINE_HTTP_PORT)/health | python3 -m json.tool

.PHONY: metrics
metrics: ## Show the engine arb_* metrics
	@curl -fsS http://127.0.0.1:$(ENGINE_HTTP_PORT)/metrics | grep -E '^arb_' | grep -v '_created'
