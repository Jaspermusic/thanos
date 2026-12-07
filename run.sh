#!/usr/bin/env bash
# Start/stop Thanos - no Docker required. Runs entirely with `uv` (backend)
# and `npm` (frontend build) as native host processes. The backend is a
# single FastAPI process that serves BOTH the REST/WS API (under /api,
# /ws) AND the built React app itself (everything else) - one process,
# one port, nothing else to run or install.
#
# Your data lives in ./thanos_data/ (a plain folder in this project). NONE
# of these commands ever touch it - the only way to lose data is to
# delete that folder yourself.
#
# Usage:
#   ./run.sh start     # install deps (if needed), build frontend, start backend
#   ./run.sh stop      # stop the backend process, gracefully
#   ./run.sh restart    # stop, then start again
#   ./run.sh status     # show whether Thanos is running/healthy right now
#   ./run.sh logs        # tail the running app's log (Ctrl+C to exit)
#
# Bare `./run.sh` (no argument) is the same as `./run.sh start`.
#
# Deployment mode (append to any command):
#   ./run.sh start --server   # shared multi-user deployment (the default)
#   ./run.sh start --local    # single-account copy for your own machine
#
# The two modes are the SAME application - local mode just switches off the
# parts that only make sense with several people (users, teams, audit log,
# team sharing) and stops asking you which application a task belongs to.
# See backend/app/features.py for the exact matrix.
#
# They are kept strictly apart on disk and on the network:
#   * local mode stores everything in ./thanos_data_local/, NOT ./thanos_data/,
#     so starting a local copy can never read, move or damage the data of a
#     server deployment living in the same checkout;
#   * local mode binds to 127.0.0.1 only, so a laptop copy is not silently
#     published to the whole office network.
# Whichever mode you start with, use the same flag for stop/status/logs -
# they address different instances with different data directories.
#
# Requires on PATH: uv (https://docs.astral.sh/uv/). On a Linux x86_64
# server without node/npm, this script downloads a portable Node.js build
# into ./.thanos-tools/ on first run (no root, nothing installed
# system-wide) - if node/npm are already on PATH, or the platform isn't
# Linux x86_64, that download is skipped and you'll need them yourself.
# Nothing else - no Docker, no root, no system packages to install.

set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
ROOT="$(pwd)"

# --- Command + mode parsing -------------------------------------------------
# Flags may appear anywhere ("./run.sh --local start" and "./run.sh start
# --local" both work) because insisting on one order is the kind of detail
# that makes a tool annoying to live with.
COMMAND=""
MODE="server"
for arg in "$@"; do
  case "$arg" in
    --local)  MODE="local" ;;
    --server) MODE="server" ;;
    -h|--help)
      COMMAND="help"
      ;;
    -*)
      echo "error: unknown option '$arg'" >&2
      echo "Usage: $0 {start|stop|restart|status|logs} [--local|--server]" >&2
      exit 1
      ;;
    *)
      if [[ -n "$COMMAND" ]]; then
        echo "error: more than one command given ('$COMMAND' and '$arg')" >&2
        exit 1
      fi
      COMMAND="$arg"
      ;;
  esac
done
COMMAND="${COMMAND:-start}"

BACKEND_DIR="$ROOT/backend"
FRONTEND_DIR="$ROOT/frontend"

# Each mode owns a completely separate data directory. This is the single
# most important safety property of local mode: someone experimenting with
# `--local` on a machine that also hosts the shared server must not be able
# to touch the shared database, and a local copy's own data must survive
# whatever happens to the server's.
if [[ "$MODE" == "local" ]]; then
  DATA_DIR="$ROOT/thanos_data_local"
  # Loopback only. A personal copy has one account and is not hardened for
  # exposure; binding 0.0.0.0 would quietly publish it to the whole network.
  BIND_HOST="127.0.0.1"
else
  DATA_DIR="$ROOT/thanos_data"
  BIND_HOST="0.0.0.0"
fi

LOG_FILE="$DATA_DIR/logs/app.log"
# The backend's own size-rotated structured log. Keep this name in sync with
# THANOS_LOG_FILE in backend/app/config.py.
APP_LOG_FILE="$DATA_DIR/logs/thanos.log"
PID_FILE="$DATA_DIR/thanos.pid"

# Load .env BEFORE computing PORT so THANOS_PORT set in the .env file itself
# (not just an already-exported shell variable) actually takes effect - this
# used to be sourced only much later, inside do_start, well after PORT had
# already been pinned to its default.
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi
# Each mode gets its own port, and - importantly - its own override variable.
# THANOS_PORT belongs to the server deployment and is routinely pinned in
# .env; if local mode honoured it too, both modes would land on 8080 and
# `./run.sh stop --local` would clean up "the stray listener on 8080", i.e.
# it would kill the shared server. Local mode therefore reads only
# THANOS_LOCAL_PORT, so a server .env can never redirect it.
if [[ "$MODE" == "local" ]]; then
  PORT="${THANOS_LOCAL_PORT:-8081}"
else
  PORT="${THANOS_PORT:-8080}"
fi
# The backend reads THANOS_PORT for its own bookkeeping, so keep the exported
# value consistent with the port we are actually about to bind.
export THANOS_PORT="$PORT"

# Node.js is the one tool this script CAN fetch for itself without root or
# any system package manager: nodejs.org ships portable, pre-built tarballs
# that just need extracting. uv is deliberately NOT auto-installed the same
# way - its own installer is a "curl | sh" that writes to the user's shell
# profile and $HOME, which is a much bigger thing to do on someone's behalf
# without asking, whereas this only ever touches a folder inside the repo.
NODE_VERSION="20.18.1"
TOOLS_DIR="$ROOT/.thanos-tools"
LOCAL_NODE_BIN="$TOOLS_DIR/node-v${NODE_VERSION}-linux-x64/bin"

# Prepend a previously auto-installed Node onto PATH before checking what's
# available, so a second run (or `stop`/`status` in the same shell session)
# picks it up without downloading again.
if [[ -x "$LOCAL_NODE_BIN/node" ]]; then
  PATH="$LOCAL_NODE_BIN:$PATH"
fi

install_node_locally() {
  # Only Linux x86_64 servers get an automatic download - that covers the
  # SRE server fleet this app actually runs on. Anything else (a Mac
  # laptop running --local, an arm64 box) gets the old clear error instead
  # of a download that would silently fail to match the platform.
  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"
  if [[ "$os" != "Linux" || ( "$arch" != "x86_64" && "$arch" != "amd64" ) ]]; then
    return 1
  fi
  command -v curl >/dev/null 2>&1 || return 1

  local archive="node-v${NODE_VERSION}-linux-x64.tar.xz"
  local url="https://nodejs.org/dist/v${NODE_VERSION}/${archive}"
  echo "==> node/npm not found - downloading a local copy (v${NODE_VERSION}) into .thanos-tools/ ..." >&2
  mkdir -p "$TOOLS_DIR"
  local tmp
  tmp="$(mktemp -d)"
  # A partial download or interrupted extraction must not leave something
  # that looks installed - `-x` above only trusts a directory whose `bin/`
  # already exists, so a clean failure here is safe to retry next run.
  if ! curl -fsSL "$url" -o "$tmp/$archive"; then
    rm -rf "$tmp"
    return 1
  fi
  if ! tar -xJf "$tmp/$archive" -C "$TOOLS_DIR"; then
    rm -rf "$tmp"
    return 1
  fi
  rm -rf "$tmp"
  [[ -x "$LOCAL_NODE_BIN/node" ]] || return 1
  PATH="$LOCAL_NODE_BIN:$PATH"
  echo "==> node $(node --version) / npm $(npm --version) ready (used only by this script, nothing installed system-wide)" >&2
  return 0
}

require_tools() {
  local missing=()
  command -v uv >/dev/null 2>&1 || missing+=("uv (https://docs.astral.sh/uv/getting-started/installation/)")
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    install_node_locally || true
  fi
  command -v node >/dev/null 2>&1 || missing+=("node (v20+)")
  command -v npm >/dev/null 2>&1 || missing+=("npm")
  if [[ ${#missing[@]} -gt 0 ]]; then
    echo "error: missing required tool(s):" >&2
    for m in "${missing[@]}"; do echo "  - $m" >&2; done
    exit 1
  fi
}

require_env() {
  if [[ ! -f .env ]]; then
    echo "error: .env not found. Copy .env.example to .env and set THANOS_SECRET_KEY /" >&2
    echo "       THANOS_SEED_ADMIN_PASSWORD (and optionally the SNOW_* credentials) first:" >&2
    echo "" >&2
    echo "       cp .env.example .env" >&2
    echo '       python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # for THANOS_SECRET_KEY' >&2
    exit 1
  fi
}

# Trusts the pidfile only if it points at a live process that still actually
# looks like our uvicorn server - guards against a stale pidfile whose PID
# has since been recycled by the OS for a completely unrelated process
# (which would otherwise make `start` wrongly refuse to run, or `stop` send
# a signal to the wrong process entirely).
is_running() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null)" || return 1
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if [[ -r "/proc/$pid/cmdline" ]]; then
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q "uvicorn" || return 1
  fi
  return 0
}

# Best-effort: find whatever is actually listening on $PORT right now (there
# may be no tracking pidfile for it at all - e.g. a previous run that crashed
# without cleaning up, or a process started outside this script) and kill it,
# so start/restart never fails with a silent "address already in use".
kill_stray_port_listener() {
  command -v ss >/dev/null 2>&1 || return 0
  local listener_pid
  # Match the port at the END of the local-address field. The previous
  # pattern was ":$PORT " with a trailing space, which can never match: awk
  # has already stripped the whitespace that separated the fields, so $4 is
  # "0.0.0.0:8080" with nothing after it. This function had therefore never
  # found anything in its life, which is why the "address already in use"
  # case it was written to prevent could still happen. Anchoring with "$"
  # also stops ":808" matching ":8080".
  listener_pid="$(ss -ltnp 2>/dev/null | awk -v port=":$PORT" '$4 ~ port"$"' | grep -oP 'pid=\K[0-9]+' | sort -u | head -1 || true)"
  [[ -n "${listener_pid:-}" ]] || return 0

  # Only ever kill something that is demonstrably one of ours. This used to
  # kill whatever held the port, full stop - which on a shared server means
  # a mistyped THANOS_PORT, or someone else's service that happened to grab
  # 8080 first, gets terminated by a command whose author only meant to
  # start Thanos. Refuse and explain instead: failing to start is a bad
  # afternoon, killing an unrelated production process is a bad week.
  if [[ -r "/proc/$listener_pid/cmdline" ]] \
     && ! tr '\0' ' ' <"/proc/$listener_pid/cmdline" 2>/dev/null | grep -q "uvicorn"; then
    echo "error: port $PORT is held by pid $listener_pid, which is not a Thanos/uvicorn process." >&2
    echo "       Refusing to kill it. Stop that process yourself, or set THANOS_PORT to a free port." >&2
    exit 1
  fi

  # Second guard, specific to having two modes: even a genuine uvicorn may be
  # the OTHER mode's instance (someone set both ports the same by hand). The
  # ports are separated precisely to avoid this, but "we told them not to"
  # is not a safety mechanism - check the other mode's pid file directly.
  local other_pid_file other_pid
  if [[ "$MODE" == "local" ]]; then
    other_pid_file="$ROOT/thanos_data/thanos.pid"
  else
    other_pid_file="$ROOT/thanos_data_local/thanos.pid"
  fi
  if [[ -f "$other_pid_file" ]]; then
    other_pid="$(cat "$other_pid_file" 2>/dev/null || true)"
    # Compare against the process group too: run.sh starts uvicorn under
    # setsid via `uv run`, so the listener is a child of the recorded pid
    # rather than the pid itself.
    if [[ -n "$other_pid" ]] \
       && { [[ "$other_pid" == "$listener_pid" ]] \
            || [[ "$(ps -o pgid= -p "$listener_pid" 2>/dev/null | tr -d ' ')" == "$other_pid" ]]; }; then
      echo "error: port $PORT is held by the other Thanos instance (pid $other_pid)." >&2
      if [[ "$MODE" == "local" ]]; then
        echo "       Refusing to touch it. Set THANOS_LOCAL_PORT to a free port," >&2
        echo "       or stop that instance with: ./run.sh stop --server" >&2
      else
        echo "       Refusing to touch it. Set THANOS_PORT to a free port," >&2
        echo "       or stop that instance with: ./run.sh stop --local" >&2
      fi
      exit 1
    fi
  fi

  echo "    found a stray Thanos process still listening on port $PORT (pid $listener_pid) - stopping it..."
  kill -TERM "$listener_pid" 2>/dev/null || true
  sleep 1
  kill -KILL "$listener_pid" 2>/dev/null || true
}

wait_for_port_free() {
  command -v ss >/dev/null 2>&1 || return 0
  for _ in $(seq 1 10); do
    ss -ltn 2>/dev/null | grep -q ":$PORT " || return 0
    sleep 0.5
  done
}

do_start() {
  require_tools
  require_env

  if is_running; then
    echo "Thanos is already running (pid $(cat "$PID_FILE")). Use './run.sh restart' to restart it."
    exit 0
  fi

  # Defensive cleanup: a previous run that crashed/was killed without going
  # through do_stop (or anything else bound to this port) would otherwise
  # make uvicorn fail to bind further down with a confusing error, and would
  # explain a "restart" that appears to do nothing because the old process
  # never actually died.
  kill_stray_port_listener
  wait_for_port_free

  mkdir -p "$DATA_DIR/logs" "$ROOT/backups"

  echo "==> Installing/syncing backend dependencies (uv)..."
  (cd "$BACKEND_DIR" && uv sync --frozen --no-dev)

  echo "==> Building frontend (npm)..."
  (
    cd "$FRONTEND_DIR"
    # Reinstall when the lockfile is newer than what is installed, not just
    # when node_modules is missing. After a `git pull` that bumps a
    # dependency, the old check saw a populated node_modules and skipped -
    # so the build either failed with an error about a package that is
    # right there in package.json, or quietly produced a bundle from the
    # previous versions. `npm ci` is the right verb here: it installs
    # exactly the lockfile, and this is a deploy, not development.
    if [[ ! -d node_modules ]] || [[ package-lock.json -nt node_modules ]]; then
      if [[ -f package-lock.json ]]; then
        npm ci
      else
        npm install
      fi
    fi
    npm run build
  )

  if [[ "$MODE" == "local" ]]; then
    echo "==> Starting Thanos (local mode) on http://127.0.0.1:$PORT ..."
  else
    echo "==> Starting Thanos on port $PORT..."
  fi
  # Re-source .env (already loaded once at the top of this script to pick up
  # THANOS_PORT) and override the few vars that need to point at this
  # project's own folders regardless of what's in .env (keeps .env focused
  # on secrets/credentials only).
  set -a
  # shellcheck disable=SC1091
  source .env
  THANOS_DATABASE_URL="sqlite+aiosqlite:///$DATA_DIR/thanos.db"
  THANOS_LOGS_DIR="$DATA_DIR/logs"
  # The backend writes its structured JSON log to its own size-rotated file
  # ($DATA_DIR/logs/thanos.log). Suppressing the console copy keeps that
  # high-volume per-request output from also pouring into app.log through
  # the redirect below, which has no rotation and would grow until it
  # filled the disk. What still lands in app.log is the uvicorn startup
  # banner and any unhandled traceback - low-volume, and exactly what you
  # want './run.sh logs' to show you when a start fails.
  THANOS_LOG_CONSOLE="false"
  THANOS_ENVIRONMENT="production"
  THANOS_CORS_ORIGINS="[\"http://localhost:$PORT\"]"
  # The deployment mode the backend reads (app/config.py -> app/features.py).
  # Exported from here rather than .env so the flag you typed always wins:
  # a stale THANOS_MODE left in .env must never silently turn a `--server`
  # start into a local one, or vice versa.
  THANOS_MODE="$MODE"
  set +a

  # Launched via setsid so the whole tree it spawns (uv run's own process
  # plus the actual uvicorn/python child it forks) shares one process group
  # rooted at this PID - do_stop can then reliably kill everything with one
  # signal to that group, instead of only killing the outer "uv run"
  # wrapper and leaving the real server process running as an orphan.
  # --no-access-log: uvicorn's access log writes one line per request to
  # stdout, which the redirect below appends to app.log forever with no
  # rotation. It is also pure duplication - Thanos's own middleware already
  # records method, path, status AND duration for every request, into the
  # size-rotated thanos.log. Turning it off is what actually makes app.log
  # bounded; without it the file still grows with traffic, just more slowly.
  # --workers 1: explicit, not just the default - login throttling, the
  # script-run registry and the scheduler all live in this one process's
  # memory (see app/main.py's _check_single_worker), so more than one
  # worker here would silently fragment that state across processes.
  #
  # `python -m uvicorn` rather than the `uvicorn` console script: the script
  # is a tiny file whose shebang hard-codes an absolute path to .venv/bin/python.
  # Move or rename the project folder and that shebang dangles, the script
  # becomes unexecutable, and `uv run uvicorn` quietly falls through to whatever
  # `uvicorn` happens to be on PATH (e.g. a system-wide one on another Python)
  # - which then fails on `import structlog` with none of the project's
  # dependencies in sight. Going through the interpreter resolved by `uv run`
  # keeps the module lookup inside the project environment, always.
  local uvicorn_args=(-m uvicorn app.main:app --host "$BIND_HOST" --port "$PORT" --no-access-log --workers 1)
  local launcher=(uv run python "${uvicorn_args[@]}")
  if command -v setsid >/dev/null 2>&1; then
    launcher=(setsid uv run python "${uvicorn_args[@]}")
  fi
  (
    cd "$BACKEND_DIR"
    exec "${launcher[@]}"
  ) >>"$LOG_FILE" 2>&1 &
  echo $! >"$PID_FILE"

  echo "==> Waiting for the health check..."
  local healthy=0
  for _ in $(seq 1 30); do
    if curl -sf "http://localhost:$PORT/health" >/dev/null 2>&1; then
      healthy=1
      break
    fi
    # No point waiting out the full 30s if the process has already died -
    # uvicorn exits immediately on a bad config or a failed startup task.
    is_running || break
    sleep 1
  done

  if ! is_running; then
    echo "error: Thanos failed to start - check the log:" >&2
    echo "       tail -50 $LOG_FILE" >&2
    exit 1
  fi

  # The process being alive is not the same as the app working: a failed
  # database migration or a bad setting leaves uvicorn up and every request
  # failing. Reporting "Thanos is up" in that state sends people off to use
  # an app that is broken, and hides the log line that would have explained
  # it. Say what is actually true and exit non-zero so a deploy script notices.
  if [[ "$healthy" -ne 1 ]]; then
    echo "error: Thanos started (pid $(cat "$PID_FILE")) but never became healthy on port $PORT." >&2
    echo "       It is still running, so inspect it and stop it deliberately:" >&2
    echo "       tail -50 $LOG_FILE" >&2
    echo "       ./run.sh stop" >&2
    exit 1
  fi

  echo ""
  echo "Thanos is up:"
  echo "  App      : http://localhost:$PORT"
  echo "  API docs : http://localhost:$PORT/docs"
  echo ""
  # Print the paths and commands for the mode actually started. Hardcoding
  # ./thanos_data/ and a bare `./run.sh stop` here would send someone in
  # local mode to the wrong directory and to the wrong instance.
  echo "Mode        : $MODE"
  echo "Data folder : ${DATA_DIR#"$ROOT"/}/"
  echo "Log file    : ${LOG_FILE#"$ROOT"/}"
  echo "Stop with   : ./run.sh stop --$MODE"
  echo "Status      : ./run.sh status --$MODE"
  echo "Tail logs   : ./run.sh logs --$MODE"
}

do_stop() {
  if ! is_running; then
    echo "Thanos is not running."
    rm -f "$PID_FILE"
    kill_stray_port_listener
    return 0
  fi

  local pid
  pid="$(cat "$PID_FILE")"
  echo "==> Stopping Thanos (pid $pid, data in $DATA_DIR is untouched)..."
  # Signal the whole process group (setsid made $pid its leader), not just
  # that single PID - "uv run" forks the actual uvicorn/python process as a
  # child rather than exec'ing into it, so killing only the outer PID could
  # leave the real server (and the port it's bound to) running as an orphan.
  # Fall back to a plain single-PID kill if process-group signalling isn't
  # available for some reason.
  kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true

  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done

  if kill -0 "$pid" 2>/dev/null; then
    echo "    still running after 10s, forcing..."
    kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    sleep 0.5
  fi

  rm -f "$PID_FILE"
  # Belt-and-braces: if anything is still bound to the port (a leaked child
  # the group signal somehow missed), clean it up too so the next start
  # never fails with "address already in use".
  kill_stray_port_listener
  wait_for_port_free
  echo "Stopped. Start again with: ./run.sh start --$MODE"
}

do_status() {
  if is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    if curl -sf "http://localhost:$PORT/health" >/dev/null 2>&1; then
      echo "  thanos     running    pid=$pid  health=healthy  port=$PORT"
    else
      echo "  thanos     running    pid=$pid  health=unresponsive  port=$PORT"
    fi
  else
    echo "  thanos     stopped"
    # A very easy mistake is to start one mode and then query the other, and
    # "stopped" on its own looks alarmingly like data loss. Say so plainly.
    local other_pid_file
    if [[ "$MODE" == "local" ]]; then
      other_pid_file="$ROOT/thanos_data/thanos.pid"
    else
      other_pid_file="$ROOT/thanos_data_local/thanos.pid"
    fi
    if [[ -f "$other_pid_file" ]] && kill -0 "$(cat "$other_pid_file" 2>/dev/null || echo 0)" 2>/dev/null; then
      if [[ "$MODE" == "local" ]]; then
        echo "  (a --server instance IS running - query it with: ./run.sh status --server)"
      else
        echo "  (a --local instance IS running - query it with: ./run.sh status --local)"
      fi
    fi
  fi
  echo ""
  echo "Mode        : $MODE"
  echo "Data folder : $DATA_DIR"
  echo "Startup log : $LOG_FILE"
  echo "Request log : $APP_LOG_FILE (size-rotated)"
}

do_logs() {
  # Two files, two purposes: app.log holds the uvicorn banner and any
  # unhandled traceback (what you need when a start fails), thanos.log holds
  # the rotated structured request log (what you need when the app is up).
  # Following only one of them hides half the story, so tail whichever
  # exist. `tail -f` prints a "==> name <==" header per file, which also
  # makes it obvious which stream a line came from.
  local files=()
  [[ -f "$LOG_FILE" ]] && files+=("$LOG_FILE")
  [[ -f "$APP_LOG_FILE" ]] && files+=("$APP_LOG_FILE")
  if [[ ${#files[@]} -eq 0 ]]; then
    echo "No log files yet in $DATA_DIR/logs - start Thanos first with './run.sh start'." >&2
    exit 1
  fi
  tail -f "${files[@]}"
}

case "$COMMAND" in
  start)
    do_start
    ;;
  stop)
    do_stop
    ;;
  restart)
    do_stop
    do_start
    ;;
  status)
    do_status
    ;;
  logs)
    do_logs
    ;;
  help)
    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|logs} [--local|--server]" >&2
    exit 1
    ;;
esac
