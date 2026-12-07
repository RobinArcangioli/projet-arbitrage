#!/usr/bin/env bash
# Deployment and tests on a remote server, driven over SSH.
#
# Nothing listens on the local machine: every endpoint stays bound to 127.0.0.1 on the
# server and is queried through SSH.
#
# Usage: scripts/remote.sh <command> [args]     (or the `make vps-*` targets)
#
# Servers (docs/DECISIONS.md D25): each file servers/<name>.env describes one server with
# KEY=VALUE lines (REMOTE_HOST, REMOTE_PROFILES). The server used is, in this order:
#   1. VPS=<name> in the environment, for one command   (make vps-deploy VPS=ovh);
#   2. the name saved in .vps by `use <name>`, until changed   (make vps-use VPS=ovh);
#   3. sg, the Singapore VPS.
# Adding a server is adding a servers/<name>.env file.
#
# Settings (environment variables; they win over the server file):
#   REMOTE_HOST   SSH destination
#   REMOTE_DIR    project dir, relative to the remote home (default: arbitrage)
#   REMOTE_SUDO   prefix for docker commands (default: sudo; empty if in the docker group)
#   ENGINE_PORT   engine HTTP port on the server, bound to 127.0.0.1 (default: 8100)
#   REMOTE_PROFILES  compose profiles enabled on the server: monitoring adds Prometheus
#                 and Grafana, empty runs the engine and PostgreSQL only
#   GRAFANA_PORT, PROMETHEUS_PORT  their ports on the server (defaults: 3000, 9090)
#   TUNNEL_GRAFANA_PORT, TUNNEL_PROMETHEUS_PORT  local ends of `tunnel` (13000, 19090)
#   EXCHANGE_KEYS_FILE  private API keys of the execution exchanges on the server, relative
#                 to the remote home (default: .arbitrage-secrets/exchange-keys.env, D36)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVERS_DIR="$ROOT/servers"
DEFAULT_VPS="sg"
CHOICE_FILE="$ROOT/.vps"             # choice saved by `use`; local, not committed

server_names() { (cd "$SERVERS_DIR" && ls -1 -- *.env 2>/dev/null | sed 's/\.env$//' | tr '\n' ' '); }
server_host() { grep -m1 '^REMOTE_HOST=' "$SERVERS_DIR/$1.env" | cut -d= -f2-; }

# Reads servers/<name>.env (KEY=VALUE lines, # comments). A variable already set in the
# environment wins over the file.
load_server() {
    local file="$SERVERS_DIR/$1.env" key value
    if [ ! -f "$file" ]; then
        echo "Unknown server '$1': no servers/$1.env. Known: $(server_names)" >&2
        exit 2
    fi
    while IFS='=' read -r key value || [ -n "$key" ]; do
        case "$key" in '' | '#'*) continue ;; esac
        if [[ ! "$key" =~ ^[A-Z_][A-Z0-9_]*$ ]]; then
            echo "servers/$1.env: invalid line '$key=$value'" >&2
            exit 2
        fi
        [ -n "${!key+set}" ] || printf -v "$key" '%s' "$value"
    done < "$file"
}

if [ -z "${VPS:-}" ] && [ -f "$CHOICE_FILE" ]; then VPS="$(tr -d '[:space:]' < "$CHOICE_FILE")"; fi
VPS="${VPS:-$DEFAULT_VPS}"
load_server "$VPS"

: "${REMOTE_HOST:?servers/$VPS.env sets no REMOTE_HOST}"
REMOTE_DIR="${REMOTE_DIR:-arbitrage}"
REMOTE_SUDO="${REMOTE_SUDO-sudo}"
ENGINE_PORT="${ENGINE_PORT:-8100}"
REMOTE_PROFILES="${REMOTE_PROFILES-monitoring}"
GRAFANA_PORT="${GRAFANA_PORT:-3000}"
PROMETHEUS_PORT="${PROMETHEUS_PORT:-9090}"
EXCHANGE_KEYS_FILE="${EXCHANGE_KEYS_FILE:-.arbitrage-secrets/exchange-keys.env}"
TEST_IMAGE="arbitrage-engine:test"
TEST_DB="arbitrage-test-db"          # throwaway PostgreSQL for the database tests
TEST_NETWORK="arbitrage-test"
NETWORK="arbitrage-backend"
RECORDER="arbitrage-record"          # name prefix of the detached recorder containers

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)

# Run a command in the remote project directory.
remote() { ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "cd ~/$REMOTE_DIR && $*"; }
remote_tty() { ssh -t "${SSH_OPTS[@]}" "$REMOTE_HOST" "cd ~/$REMOTE_DIR && $*"; }
# COMPOSE_PROFILES: https://docs.docker.com/compose/how-tos/environment-variables/envvars/
# ARB_SERVER: the engine monitors the exchanges tagged with this server (D29).
compose() { remote "$REMOTE_SUDO env ARB_SERVER=$VPS COMPOSE_PROFILES=$REMOTE_PROFILES docker compose $*"; }
revision() { git -C "$ROOT" describe --always --dirty 2>/dev/null || echo unknown; }
info() { printf '\033[36m==> %s\033[0m\n' "$*"; }

cmd_check() {
    info "Checking prerequisites on $REMOTE_HOST"
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" \
        "PORTS='$ENGINE_PORT:engine $GRAFANA_PORT:grafana $PROMETHEUS_PORT:prometheus' SUDO='$REMOTE_SUDO' bash -s" <<'EOF'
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
for entry in $PORTS; do
    port=${entry%%:*} service=${entry#*:}
    holder=$(sudo ss -ltnpH "sport = :$port" 2>/dev/null | sed -n 's/.*users:(("\([^"]*\)".*/\1/p' | head -1)
    if [ -z "$holder" ]; then ok "port 127.0.0.1:$port free ($service)"
    elif [ "$holder" = "docker-proxy" ] && $SUDO docker ps --format '{{.Names}}' | grep -qx "arbitrage-$service-1"; then
        ok "port $port used by arbitrage-$service-1"
    else ko "port $port already used by $holder (needed by $service)"; fi
done
for u in "binance https://api.binance.com/api/v3/ping" \
         "okx https://www.okx.com/api/v5/public/time" \
         "bybit https://api.bybit.com/v5/market/time" \
         "mexc https://api.mexc.com/api/v3/ping" \
         "bitstamp https://www.bitstamp.net/api/v2/ticker/btcusdc/" \
         "kraken https://api.kraken.com/0/public/Time" \
         "coinbase https://api.coinbase.com/api/v3/brokerage/time" \
         "whitebit https://whitebit.com/api/v4/public/time"; do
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
        --exclude='data/' --exclude='.vps' \
        -e "ssh ${SSH_OPTS[*]}" "$ROOT/" "$REMOTE_HOST:$REMOTE_DIR/"
}

cmd_env_init() {
    # Creates the remote .env (mode 600) from .env.example if it does not exist yet, then
    # generates on the server every password that is missing or empty (PostgreSQL, Grafana
    # admin, Grafana read-only database role); existing values are kept and none is printed.
    # Telegram values are filled in with `make vps-env-edit`. token_urlsafe never yields `$`.
    remote "if [ -f .env ]; then echo '.env already exists on the server'; else
        install -m 600 .env.example .env && echo 'created .env (edit it with: make vps-env-edit)'; fi
        for name in POSTGRES_PASSWORD GRAFANA_ADMIN_PASSWORD GRAFANA_DB_PASSWORD; do
            grep -qE \"^\$name=.+\" .env && continue
            password=\$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
            if grep -q \"^\$name=\" .env; then
                sed -i \"s/^\$name=.*/\$name=\$password/\" .env
            else
                printf '\\n%s=%s\\n' \"\$name\" \"\$password\" >> .env
            fi
            echo \"generated a random \$name in .env\"
        done"
}

cmd_env_edit() { remote_tty "\${EDITOR:-nano} .env"; }

require_env() {
    remote "test -f .env" || {
        echo "No .env on the server: run 'make vps-env-init' first." >&2
        exit 1
    }
}

# app.mode in config/config.yaml (the copy deployed).
live_mode() {
    grep -Eq '^[[:space:]]+mode:[[:space:]]*live([[:space:]]|$)' "$ROOT/config/config.yaml"
}

# Server that sends the real orders: the one monitoring the execution link (D36).
execution_server() {
    (cd "$ROOT" && uv run --frozen --quiet python -c 'from pathlib import Path
from arbitrage.config import load_config
print(load_config(Path("config/config.yaml")).execution_server or "")')
}

cmd_deploy() {
    cmd_sync
    require_env
    # The engine gets the exchange keys in live mode only (docs/DECISIONS.md D39).
    local keys=""
    if live_mode && [ "$(execution_server)" = "$VPS" ]; then
        remote "test -f ~/$EXCHANGE_KEYS_FILE" || {
            echo "Live mode, but no keys file ~/$EXCHANGE_KEYS_FILE on the server." >&2
            exit 1
        }
        keys="ARB_EXCHANGE_KEYS_FILE=\$HOME/$EXCHANGE_KEYS_FILE"
        info "LIVE mode: real orders on the execution link; the engine gets the exchange keys"
    fi
    info "Building and starting the stack (revision $(revision))"
    remote "$REMOTE_SUDO env GIT_REVISION=$(revision) ARB_SERVER=$VPS $keys \
        COMPOSE_PROFILES=$REMOTE_PROFILES docker compose up -d --build --remove-orphans"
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
    remote "$REMOTE_SUDO docker run --rm -e ARB_SERVER=$VPS $TEST_IMAGE uv run --frozen pytest -m live $*"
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

cmd_run_report() {
    # Report on a live run over a window (--start, --end): Prometheus, PostgreSQL and the
    # engine logs, read on the server with its python3 (stdlib only; the script is piped).
    remote "python3 - --prometheus http://127.0.0.1:$PROMETHEUS_PORT \
        --docker-prefix='$REMOTE_SUDO' $*" < "$ROOT/scripts/run_report.py"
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

# One-off engine container (latest synced code) with the server's recordings directory.
# Runs as the SSH user so that the files it writes stay readable and removable over SSH.
replay_tool() {
    remote "mkdir -p data/recordings && $REMOTE_SUDO env ARB_SERVER=$VPS docker compose run --rm --no-deps \
        --user \$(id -u):\$(id -g) -v \$PWD/data/recordings:/app/data/recordings \
        engine python -m arbitrage.replay $*"
}

cmd_account_check() {
    # Read-only check of the execution accounts (milestone 2.2, D38): balances, account fees,
    # market rules. The keys file stays on the server and reaches the container through
    # --env-file only (never a command line, a log or the repository); .env gives
    # POSTGRES_PASSWORD for --record, which writes the balances to the ledger.
    build_engine
    info "Checking the execution accounts from $VPS"
    remote "test -f ~/$EXCHANGE_KEYS_FILE || { echo 'No keys file ~/$EXCHANGE_KEYS_FILE on the server' >&2; exit 2; }; \
        $REMOTE_SUDO docker run --rm --network $NETWORK --env-file .env --env-file ~/$EXCHANGE_KEYS_FILE \
        -e ARB_SERVER=$VPS -e ARB_CONFIG_PATH=/app/config/config.yaml -v \$PWD/config:/app/config:ro \
        arbitrage-engine:local python -m arbitrage.execution check $*"
}

build_engine() {
    cmd_sync
    info "Building the engine image (revision $(revision))"
    remote "$REMOTE_SUDO env GIT_REVISION=$(revision) docker compose build --quiet engine"
}

# A recording runs detached on the server (`docker compose run --detach`): losing the SSH
# connection does not stop it. Container arbitrage-record-<name>, output
# data/recordings/<name>.jsonl.gz, log and summary in data/recordings/<name>.log.
cmd_record() {
    build_engine
    local name file log
    name="$(date -u +%Y%m%dT%H%M%SZ)"
    file="data/recordings/$name.jsonl.gz"
    log="data/recordings/$name.log"
    info "Starting the recorder on the server, detached from this terminal"
    remote "mkdir -p data/recordings && $REMOTE_SUDO env ARB_SERVER=$VPS docker compose run --detach --rm --no-deps \
        --name $RECORDER-$name --user \$(id -u):\$(id -g) \
        -v \$PWD/data/recordings:/app/data/recordings engine \
        sh -c 'exec python -m arbitrage.replay record --output $file \"\$@\" >$log 2>&1' \
        record $* >/dev/null"
    echo "  recording: $file (an SSH disconnection does not stop it)"
    echo "  progress:  make vps-recordings"
    echo "  stop now:  make vps-record-stop   (the file is closed properly)"
}

cmd_recordings() {
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" \
        "cd ~/$REMOTE_DIR && SUDO='$REMOTE_SUDO' RECORDER='$RECORDER' bash -s" <<'EOF'
set -u
running=$($SUDO docker ps --filter "name=$RECORDER-" --format '{{.Names}}')
shopt -s nullglob
for container in $running; do  # started, file not created yet
    name=${container#"$RECORDER-"}
    [ -e "data/recordings/$name.jsonl.gz" ] || printf '%s  %6s  %s\n' "$name.jsonl.gz" - starting
done
files=(data/recordings/*.jsonl.gz)
[ ${#files[@]} -gt 0 ] || [ -n "$running" ] || { echo "No recording yet."; exit 0; }
for file in "${files[@]}"; do
    name=$(basename "$file" .jsonl.gz)
    log="data/recordings/$name.log"
    size=$(du -h "$file" | cut -f1)
    if grep -qx "$RECORDER-$name" <<<"$running"; then
        state="recording, last write $(date -u -r "$file" +%H:%M:%S) UTC"
    elif [ -f "$log" ] && grep -q '^Recorded ' "$log"; then
        state=$(grep '^Recorded ' "$log" | tail -n 1)
    elif [ -f "$log" ]; then
        state="ended without its summary: see $log"
    elif [ $(( $(date +%s) - $(date -r "$file" +%s) )) -lt 60 ]; then
        state="being written by a recorder attached to a terminal (no log)"
    else
        state="recorded attached to a terminal (no log)"
    fi
    printf '%s  %6s  %s\n' "$name.jsonl.gz" "$size" "$state"
done
EOF
}

cmd_record_stop() {
    info "Stopping the recorders running on the server"
    remote "ids=\$($REMOTE_SUDO docker ps -q --filter name=$RECORDER-); \
        if [ -n \"\$ids\" ]; then $REMOTE_SUDO docker stop -t 30 \$ids >/dev/null; \
        echo '  stopped: each recording ends with its summary (make vps-recordings)'; \
        else echo '  no recorder running'; fi"
}

cmd_replay() {
    local file="${1:-}"
    [ -n "$file" ] || { echo "usage: remote.sh replay FILE [options]" >&2; exit 2; }
    shift
    build_engine
    info "Replaying $file on the server"
    replay_tool replay "data/recordings/$(basename "$file")" "$@"
}

cmd_pull_recording() {
    local file="${1:-}"
    [ -n "$file" ] || { echo "usage: remote.sh pull-recording FILE" >&2; exit 2; }
    mkdir -p "$ROOT/data/recordings"
    rsync -az --progress -e "ssh ${SSH_OPTS[*]}" \
        "$REMOTE_HOST:$REMOTE_DIR/data/recordings/$(basename "$file")" "$ROOT/data/recordings/"
}

cmd_grafana_check() {
    # Run on the server with its python3 (stdlib only), against the deployed files.
    remote "python3 - $*" < "$ROOT/scripts/grafana_check.py"
}

cmd_grafana_password() {
    # Asks here (hidden, twice) for a new password of the Grafana `admin` user, then applies
    # it on the server through Grafana's API and records it in the server .env. It only
    # travels on the SSH channel's stdin: never in a command line, a log or the output.
    local password confirm
    IFS= read -rsp "New Grafana admin password (12+ characters): " password; echo
    IFS= read -rsp "Repeat it: " confirm; echo
    [ "$password" = "$confirm" ] || { echo "The two entries differ." >&2; exit 1; }
    rsync -az -e "ssh ${SSH_OPTS[*]}" "$ROOT/scripts/grafana_check.py" \
        "$ROOT/scripts/grafana_password.py" "$REMOTE_HOST:$REMOTE_DIR/scripts/"
    printf '%s\n' "$password" | remote "python3 scripts/grafana_password.py"
}

cmd_tunnel() {
    # Forwards Grafana and Prometheus to this machine (127.0.0.1 only) until Ctrl-C.
    local grafana="${TUNNEL_GRAFANA_PORT:-13000}" prometheus="${TUNNEL_PROMETHEUS_PORT:-19090}"
    info "Grafana:    http://127.0.0.1:$grafana  (user admin; choose its password with: make vps-grafana-password)"
    info "Prometheus: http://127.0.0.1:$prometheus"
    info "Ctrl-C to close the tunnel"
    ssh -N "${SSH_OPTS[@]}" -o ExitOnForwardFailure=yes \
        -L "127.0.0.1:$grafana:127.0.0.1:$GRAFANA_PORT" \
        -L "127.0.0.1:$prometheus:127.0.0.1:$PROMETHEUS_PORT" "$REMOTE_HOST"
}

cmd_status() { compose ps; }
cmd_logs() { compose "logs --tail=${TAIL:-200} ${FOLLOW:--f}"; }
cmd_down() { compose down; }
cmd_restart() { compose "restart engine"; }
cmd_ssh() { remote_tty "exec bash -l"; }

cmd_servers() {
    local file name profiles
    for file in "$SERVERS_DIR"/*.env; do
        name="$(basename "$file" .env)"
        profiles="$(grep -m1 '^REMOTE_PROFILES=' "$file" | cut -d= -f2-)"
        printf '%s %-6s %-20s profiles: %s\n' "$([ "$name" = "$VPS" ] && echo '*' || echo ' ')" \
            "$name" "$(server_host "$name")" "${profiles:-(engine and PostgreSQL only)}"
    done
    echo "* = server used now. Change it with: make vps-use VPS=<name>"
}

cmd_use() {
    local name="${1:-}"
    if [ -z "$name" ] || [ ! -f "$SERVERS_DIR/$name.env" ]; then
        echo "Usage: use <name>   (known: $(server_names))" >&2
        exit 2
    fi
    printf '%s\n' "$name" > "$CHOICE_FILE"
    info "Server used from now on: $name ($(server_host "$name")), saved in .vps"
}

usage() {
    awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"
    echo "Commands: check sync env-init env-edit deploy test test-live bench telegram-test"
    echo "          telegram-chat-id db-shell db-summary health metrics report"
    echo "          run-report --start TIME|DURATION [--end TIME] account-check [--record]"
    echo "          grafana-check grafana-password tunnel"
    echo "          record [options] recordings record-stop replay FILE [options] pull-recording FILE"
    echo "          netcut [seconds] status logs down restart ssh"
    echo "          servers use NAME"
}

# Bash reads a script while running it: the whole run is one parsed line (main, then
# exit), so editing this file during a long command (tunnel, logs, test) is harmless.
main() {
    local command="${1:-}"
    shift || true
    case "$command" in
        '' | servers | use) ;;
        *) printf '\033[2m[server %s: %s]\033[0m\n' "$VPS" "$REMOTE_HOST" >&2 ;;
    esac
    case "$command" in
        servers) cmd_servers ;;
        use) cmd_use "$@" ;;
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
        run-report) cmd_run_report "$@" ;;
        account-check) cmd_account_check "$@" ;;
        netcut) cmd_netcut "$@" ;;
        grafana-check) cmd_grafana_check "$@" ;;
        grafana-password) cmd_grafana_password ;;
        record) cmd_record "$@" ;;
        recordings) cmd_recordings ;;
        record-stop) cmd_record_stop ;;
        replay) cmd_replay "$@" ;;
        pull-recording) cmd_pull_recording "$@" ;;
        tunnel) cmd_tunnel ;;
        status) cmd_status ;;
        logs) cmd_logs ;;
        down) cmd_down ;;
        restart) cmd_restart ;;
        ssh) cmd_ssh ;;
        *) usage; [ -z "$command" ] || exit 2 ;;
    esac
}

main "$@"; exit $?
