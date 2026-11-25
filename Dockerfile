# syntax=docker/dockerfile:1.7

# ---- build stage: resolve the locked dependencies into a virtualenv ------------------
FROM python:3.12-slim-trixie AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# ---- test stage: dev dependencies + test suite (make vps-test) ----------------------
FROM builder AS test
RUN uv sync --frozen
COPY config ./config
COPY tests ./tests
COPY scripts ./scripts
# Read by the dashboard tests (data sources, home dashboard); not in the runtime image.
COPY monitoring ./monitoring
COPY docker-compose.yml ./
CMD ["scripts/ci.sh"]

# ---- runtime stage (default target): slim image, non-root user -----------------------
FROM python:3.12-slim-trixie AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC \
    ARB_CONFIG_PATH=/app/config/config.yaml

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app config ./config

USER app

EXPOSE 8100

HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-m", "arbitrage.healthcheck"]

# Git revision of the deployed code (set by scripts/remote.sh), shown in logs and metrics.
ARG GIT_REVISION=unknown
ENV ARB_REVISION=${GIT_REVISION}
LABEL org.opencontainers.image.revision=${GIT_REVISION}

# SIGTERM triggers a clean shutdown (connections closed, books invalidated).
STOPSIGNAL SIGTERM
CMD ["python", "-m", "arbitrage"]
