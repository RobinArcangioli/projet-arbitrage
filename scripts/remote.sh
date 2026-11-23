#!/usr/bin/env bash
# Deployment and tests on the remote test server (OVH VPS), driven over SSH.
#
# Nothing listens on the local machine: every endpoint stays bound to 127.0.0.1 on the
# server and is queried through SSH.
#
# Usage: scripts/remote.sh <command> [args]     (or the `make vps-*` targets)
#
# Settings (environment variables):
#   REMOTE_HOST   SSH destination            (default: ubuntu@vps-ovh)
#   REMOTE_DIR    project dir, relative to the remote home (default: arbitrage)
#   REMOTE_SUDO   prefix for docker commands (default: sudo; empty if in the docker group)
#   ENGINE_PORT   engine HTTP port on the server, bound to 127.0.0.1 (default: 8100)
set -euo pipefail

REMOTE_HOST="${REMOTE_HOST:-ubuntu@vps-ovh}"
REMOTE_DIR="${REMOTE_DIR:-arbitrage}"
REMOTE_SUDO="${REMOTE_SUDO-sudo}"
ENGINE_PORT="${ENGINE_PORT:-8100}"
TEST_IMAGE="arbitrage-engine:test"
TEST_DB="arbitrage-test-db"          # throwaway PostgreSQL for the database tests
TEST_NETWORK="arbitrage-test"
NETWORK="arbitrage-backend"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)

# Run a command in the remote project directory.
remote() { ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "cd ~/$REMOTE_DIR && $*"; }
remote_tty() { ssh -t "${SSH_OPTS[@]}" "$REMOTE_HOST" "cd ~/$REMOTE_DIR && $*"; }
compose() { remote "$REMOTE_SUDO docker compose $*"; }
revision() { git -C "$ROOT" describe --always --dirty 2>/dev/null || echo unknown; }
info() { printf '\033[36m==> %s\033[0m\n' "$*"; }

cmd_check() {
    info "Checking prerequisites on $REMOTE_HOST"
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" \
        "PORT=$ENGINE_PORT SUDO='$REMOTE_SUDO' bash -s" <<'EOF'
set -u
fail=0
ok() { printf '  [ok]   %s\n' "$*"; }
ko() { printf '  [FAIL] %s\n' "$*"; fail=1; }
warn() { printf '  [warn] %s\n' "$*"; }

. /etc/os-release && ok "OS: $PRETTY_NAME, $(nproc) vCPU, $(free -h | awk '/Mem:/{print $2}') RAM"
if $SUDO docker version --format '{{.Server.Version}}' >/dev/null 2>&1; then
    ok "docker $($SUDO docker version --format '{{.Server.Version}}')"
else
    ko "docker is not usable (with prefix '$SUDO')"
fi
cv=$($SUDO docker compose version --short 2>/dev/null || echo 0)
if [ "$(printf '%s\n2.24.0\n' "$cv" | sort -V | head -1)" = "2.24.0" ]; then
    ok "docker compose $cv"
else
    ko "docker compose >= 2.24 required (found $cv)"
fi
[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = "yes" ] \
    && ok "clock synchronised (NTP), timezone $(timedatectl show -p Timezone --value)" \
    || ko "clock not NTP-synchronised: latency measurements would be wrong"
free_gb=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
if [ "$free_gb" -lt 2 ]; then ko "only ${free_gb} GB free on /"
elif [ "$free_gb" -lt 5 ]; then warn "only ${free_gb} GB free on / (images need ~1 GB)"
else ok "${free_gb} GB free on /"; fi
holder=$(sudo ss -ltnpH "sport = :$PORT" 2>/dev/null | sed -n 's/.*users:(("\([^"]*\)".*/\1/p' | head -1)
if [ -z "$holder" ]; then ok "port 127.0.0.1:$PORT free"
elif [ "$holder" = "docker-proxy" ] && $SUDO docker ps --format '{{.Names}}' | grep -qx arbitrage-engine-1; then
    ok "port $PORT used by arbitrage-engine-1"
else ko "port $PORT already used by $holder"; fi
for u in "binance https://api.binance.com/api/v3/ping" \
         "okx https://www.okx.com/api/v5/public/time" \
         "bybit https://api.bybit.com/v5/market/time" \
         "phemex https://api.phemex.com/public/time" \
         "mexc https://api.mexc.com/api/v3/ping" \
         "bitfinex https://api-pub.bitfinex.com/v2/platform/status"; do
    set -- $u
    r=$(curl -s -o /dev/null -m 10 -w '%{http_code} %{time_connect}' "$2" || echo "000 -")
    [ "${r%% *}" = "200" ] && ok "$1 reachable (TCP connect ${r#* }s)" || ko "$1 unreachable ($r)"
done
exit $fail
EOF
}

cmd_sync() {
    info "Syncing $(revision) to $REMOTE_HOST:~/$REMOTE_DIR"
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "mkdir -p ~/$REMOTE_DIR"
    # Mirrors .gitignore. Excluded files (.env, data/) are never sent nor deleted remotely.
    rsync -az --delete \
        --include='.env.example' --exclude='.env' --exclude='.env.*' \
        --exclude='.git/' --exclude='.venv/' --exclude='__pycache__/' \
        --exclude='.mypy_cache/' --exclude='.pytest_cache/' --exclude='.ruff_cache/' \
        --exclude='data/' \
        -e "ssh ${SSH_OPTS[*]}" "$ROOT/" "$REMOTE_HOST:$REMOTE_DIR/"
}

cmd_env_init() {
    # Creates the remote .env (mode 600) from .env.example if it does not exist yet, with a
    # random PostgreSQL password generated on the server. Then add a POSTGRES_PASSWORD to an
    # existing .env that lacks one. Telegram values are filled in with `make vps-env-edit`.
    remote "if [ -f .env ]; then echo '.env already exists on the server'; else
        install -m 600 .env.example .env && echo 'created .env (edit it with: make vps-env-edit)'; fi
        if ! grep -qE '^POSTGRES_PASSWORD=.+' .env; then
            password=\$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
            if grep -q '^POSTGRES_PASSWORD=' .env; then
                sed -i \"s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=\$password/\" .env
            else
                printf '\\nPOSTGRES_PASSWORD=%s\\n' \"\$password\" >> .env
            fi
            echo 'generated a random POSTGRES_PASSWORD in .env'
        fi"
}

cmd_env_edit() { remote_tty "\${EDITOR:-nano} .env"; }

require_env() {
    remote "test -f .env" || {
        echo "No .env on the server: run 'make vps-env-init' first." >&2
        exit 1
    }
}

cmd_deploy() {
    cmd_sync
    require_env
    info "Building and starting the stack (revision $(revision))"
    remote "$REMOTE_SUDO env GIT_REVISION=$(revision) docker compose up -d --build --remove-orphans"
    compose ps
}

cmd_test() {
    cmd_sync
    info "Building the test image on the server"
    remote "$REMOTE_SUDO docker build --quiet --target test -t $TEST_IMAGE . >/dev/null"
    info "Starting a throwaway PostgreSQL (in memory) for the database tests"
    remote "$REMOTE_SUDO docker network create $TEST_NETWORK >/dev/null 2>&1 || true
        $REMOTE_SUDO docker rm -f $TEST_DB >/dev/null 2>&1 || true
        $REMOTE_SUDO docker run -d --rm --name $TEST_DB --network $TEST_NETWORK \
            --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=test postgres:16-alpine >/dev/null
        for i in \$(seq 1 60); do
            $REMOTE_SUDO docker exec $TEST_DB pg_isready -q -h 127.0.0.1 -U postgres && break
            sleep 1
        done"
    info "Running lint, type check and tests (database tests included) on the server"
    local status=0
    remote "$REMOTE_SUDO docker run --rm --network $TEST_NETWORK \
        -e ARB_TEST_DATABASE_URL=postgresql://postgres:test@$TEST_DB:5432/postgres \
        $TEST_IMAGE scripts/ci.sh $*" || status=$?
    remote "$REMOTE_SUDO docker rm -f $TEST_DB >/dev/null 2>&1 || true"
    return "$status"
}

cmd_test_live() {
    cmd_sync
    remote "$REMOTE_SUDO docker build --quiet --target test -t $TEST_IMAGE . >/dev/null"
    info "Running live exchange tests from the server"
    remote "$REMOTE_SUDO docker run --rm $TEST_IMAGE uv run --frozen pytest -m live $*"
}

cmd_bench() {
    cmd_sync
    remote "$REMOTE_SUDO docker build --quiet --target test -t $TEST_IMAGE . >/dev/null"
    info "Measuring the detection engine time per book update on the server"
    remote "$REMOTE_SUDO docker run --rm $TEST_IMAGE uv run --frozen python scripts/engine_benchmark.py $*"
}

cmd_telegram_test() {
    require_env
    compose "run --rm --no-deps engine python -m arbitrage.alerts.cli test"
}

cmd_telegram_chat_id() {
    require_env
    compose "run --rm --no-deps engine python -m arbitrage.alerts.cli chat-id"
}

cmd_db_shell() { remote_tty "$REMOTE_SUDO docker compose exec postgres psql -U arbitrage -d arbitrage"; }

cmd_db_summary() {
    compose "exec -T postgres psql -U arbitrage -d arbitrage -P pager=off -q -f -" \
        < "$ROOT/scripts/db_summary.sql"
}

cmd_health() {
    remote "curl -sS -m 5 http://127.0.0.1:$ENGINE_PORT/health" | python3 -m json.tool
}

# /health read from inside the container: works even when its network is cut.
health_inside() {
    compose "exec -T engine python -m arbitrage.healthcheck --print"
}

health_summary() {
    python3 "$ROOT/scripts/health_summary.py"
}

cmd_metrics() {
    remote "curl -fsS -m 5 http://127.0.0.1:$ENGINE_PORT/metrics" | grep -E '^arb_' | grep -v '_created'
}

cmd_report() {
    remote "curl -fsS -m 5 http://127.0.0.1:$ENGINE_PORT/metrics" | python3 "$ROOT/scripts/market_report.py"
}

cmd_netcut() {
    # Simulates a network outage of the engine container, then restores it (even on Ctrl-C).
    local seconds="${1:-30}"
    local container
    container=$(compose "ps -q engine")
    [ -n "$container" ] || { echo "engine container is not running" >&2; exit 1; }
    restore() {
        info "Restoring the network"
        remote "$REMOTE_SUDO docker network connect $NETWORK $container" 2>/dev/null || true
    }
    trap restore EXIT
    info "Cutting the engine network for ${seconds}s"
    remote "$REMOTE_SUDO docker network disconnect $NETWORK $container"
    sleep "$seconds"
    info "Health at the end of the outage (read inside the container)"
    health_inside | health_summary || true
    restore
    trap - EXIT
    info "Waiting 45s for reconnection"
    sleep 45
    remote "curl -sS -m 5 http://127.0.0.1:$ENGINE_PORT/health" | health_summary
}

cmd_status() { compose ps; }
cmd_logs() { compose "logs --tail=${TAIL:-200} ${FOLLOW:--f}"; }
cmd_down() { compose down; }
cmd_restart() { compose "restart engine"; }
cmd_ssh() { remote_tty "exec bash -l"; }

usage() {
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
    echo "Commands: check sync env-init env-edit deploy test test-live bench telegram-test"
    echo "          telegram-chat-id db-shell db-summary health metrics report"
    echo "          netcut [seconds] status logs down restart ssh"
}

command="${1:-}"
shift || true
case "$command" in
    check) cmd_check ;;
    sync) cmd_sync ;;
    env-init) cmd_env_init ;;
    env-edit) cmd_env_edit ;;
    deploy) cmd_deploy ;;
    test) cmd_test "$@" ;;
    test-live) cmd_test_live "$@" ;;
    bench) cmd_bench "$@" ;;
    telegram-test) cmd_telegram_test ;;
    telegram-chat-id) cmd_telegram_chat_id ;;
    db-shell) cmd_db_shell ;;
    db-summary) cmd_db_summary ;;
    health) cmd_health ;;
    metrics) cmd_metrics ;;
    report) cmd_report ;;
    netcut) cmd_netcut "$@" ;;
    status) cmd_status ;;
    logs) cmd_logs ;;
    down) cmd_down ;;
    restart) cmd_restart ;;
    ssh) cmd_ssh ;;
    *) usage; [ -z "$command" ] || exit 2 ;;
esac
