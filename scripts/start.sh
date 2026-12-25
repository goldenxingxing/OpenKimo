#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# ============================================================
# Argument parsing
# ============================================================

MODE="${MODE:-}"
# Remembered separately so load_env cannot overwrite them; see below.
CLI_MODE=""
CLI_PORT=""
CLI_HOST=""

is_loopback_host() {
    case "$1" in
        127.0.0.1|localhost|::1|"[::1]") return 0 ;;
        *) return 1 ;;
    esac
}

print_help() {
    cat <<EOF
Usage: $0 [OPTIONS]

Unified startup script for kimo-agent (Docker or local mode).

Options:
  --mode=docker|local   Force a specific mode (overrides MODE env var)
  --port=PORT           Web server port (local mode only, overrides KIMO_WEB_PORT)
  --host=HOST           Web server bind host (local mode only, overrides KIMO_WEB_HOST;
                        defaults to 127.0.0.1; a non-loopback host requires a strong
                        KIMO_WEB_SESSION_TOKEN)
  -h, --help            Show this help message

Mode detection order:
  1. --mode flag
  2. MODE environment variable
  3. Auto-detect: use Docker if available, otherwise local

Examples:
  $0                          # auto-detect
  $0 --mode=local             # force local mode
  $0 --mode=local --port=8080 # local mode on port 8080
  MODE=local $0               # same as --mode=local
  $0 --mode=docker            # force docker-compose up
EOF
}

for arg in "$@"; do
    case "$arg" in
        --mode=*)
            mode_value="${arg#--mode=}"
            # `--mode=` (empty) used to leave MODE empty, after which load_env
            # or auto-detection silently picked a mode (possibly docker).
            case "$mode_value" in
                docker|local) ;;
                *)
                    echo "ERROR: --mode must be 'docker' or 'local' (got '$mode_value')."
                    exit 1
                    ;;
            esac
            MODE="$mode_value"
            CLI_MODE="$mode_value"
            ;;
        --port=*)
            port_value="${arg#--port=}"
            # `--port=` and `--port=abc` reached uvicorn as-is and failed there,
            # after the banner had already said it was starting.
            if ! [[ "$port_value" =~ ^[0-9]+$ ]] || [ "${#port_value}" -gt 5 ] || [ "$port_value" -lt 1 ] || [ "$port_value" -gt 65535 ]; then
                echo "ERROR: --port must be a number between 1 and 65535 (got '$port_value')."
                exit 1
            fi
            CLI_PORT="$port_value"
            ;;
        --host=*)
            host_value="${arg#--host=}"
            if [ -z "$host_value" ]; then
                echo "ERROR: --host requires a value."
                exit 1
            fi
            CLI_HOST="$host_value"
            ;;
        -h|--help)  print_help; exit 0 ;;
        *)          echo "Unknown option: $arg"; print_help; exit 1 ;;
    esac
done

# ============================================================
# Load .env
# ============================================================

load_env() {
    local env_file="$PROJECT_DIR/.env"
    if [ -f "$env_file" ]; then
        echo "Loading $env_file"
        set -o allexport
        # shellcheck disable=SC1090
        source "$env_file"
        set +o allexport
    fi
}

# ============================================================
# Mode detection
# ============================================================

detect_mode() {
    if [ -n "$MODE" ]; then
        return
    fi
    if command -v docker &>/dev/null && docker info &>/dev/null 2>&1; then
        MODE="docker"
    else
        MODE="local"
    fi
}

# ============================================================
# Docker mode
# ============================================================

start_docker() {
    echo "========================================"
    echo "  kimo-agent starting (Docker mode)..."
    echo "========================================"

    if ! command -v docker &>/dev/null; then
        echo "ERROR: docker command not found. Install Docker or use --mode=local."
        exit 1
    fi

    if ! docker info &>/dev/null 2>&1; then
        echo "ERROR: Docker daemon is not running."
        exit 1
    fi

    # Prefer 'docker compose' (v2) over 'docker-compose' (v1)
    if docker compose version &>/dev/null 2>&1; then
        COMPOSE_CMD="docker compose"
    elif command -v docker-compose &>/dev/null; then
        COMPOSE_CMD="docker-compose"
    else
        echo "ERROR: Neither 'docker compose' nor 'docker-compose' found."
        exit 1
    fi

    cd "$PROJECT_DIR"
    echo "Running: $COMPOSE_CMD up"
    echo ""
    exec $COMPOSE_CMD up
}

# ============================================================
# Local mode
# ============================================================

start_local() {
    echo "========================================"
    echo "  kimo-agent starting (local mode)..."
    echo "========================================"

    # Run from the project root (like docker mode) so relative paths are
    # stable; Python is additionally started with PYTHONSAFEPATH=1 below so
    # the caller's directory never shadows project modules on sys.path.
    cd "$PROJECT_DIR"

    # Validate Python
    if ! command -v python3 &>/dev/null && ! command -v python &>/dev/null; then
        echo "ERROR: Python not found. Install Python 3.12+ and kimo-cli dependencies."
        exit 1
    fi
    PYTHON="${PYTHON:-$(command -v python3 || command -v python)}"

    # Validate that the interpreter can actually start the server. `import
    # kimo_cli` alone is not enough: its __init__ only imports stdlib `typing`,
    # so it succeeds on a fresh checkout without uvicorn/fastapi and the real
    # failure would only appear after the startup banner.
    python_probe='import sys; assert sys.version_info >= (3, 12), f"Python >= 3.12 is required, got {sys.version.split()[0]}"; import uvicorn; from kimo_cli.web.app import create_app'

    # Validate kimo_cli is importable; add repo src to PYTHONPATH if needed
    PROBE_OUTPUT=""
    if ! PROBE_OUTPUT=$(env PYTHONSAFEPATH=1 "$PYTHON" -c "$python_probe" 2>&1); then
        KIMO_SRC="$PROJECT_DIR/src"
        # ${PYTHONPATH:+:...}: with PYTHONPATH unset, "$KIMO_SRC:" ends in a
        # colon, and an empty path entry means the current directory — here
        # whatever directory the user ran this script from, so a stray
        # types.py or queue.py there would shadow the stdlib.
        if [ -d "$KIMO_SRC" ] && PROBE_OUTPUT=$(env PYTHONSAFEPATH=1 PYTHONPATH="$KIMO_SRC${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON" -c "$python_probe" 2>&1); then
            export PYTHONPATH="$KIMO_SRC${PYTHONPATH:+:$PYTHONPATH}"
            echo "Using kimo_cli from $KIMO_SRC"
        else
            echo "ERROR: kimo-agent cannot start: Python >= 3.12 with uvicorn and the"
            echo "       kimo-cli dependencies is required."
            echo "       Install with: pip install -e $PROJECT_DIR"
            echo "       --- python reported ---"
            printf '%s\n' "$PROBE_OUTPUT" | sed 's/^/       /'
            exit 1
        fi
    fi

    # Validate LLM API key
    if [ -z "$OPENAI_API_KEY" ] && [ -z "$ANTHROPIC_API_KEY" ]; then
        echo "WARNING: No LLM API key configured."
        echo "         Set at least one of: OPENAI_API_KEY, ANTHROPIC_API_KEY"
    fi

    # Local mode: no Docker containers for sessions
    export KIMO_USE_CONTAINERS=false
    export ENABLE_BROWSER=false
    export ENABLE_JUPYTER=false

    # Default work directory for new sessions
    export KIMO_DEFAULT_WORK_DIR="${KIMO_DEFAULT_WORK_DIR:-$HOME/.openkimo}"

    # Session data directory — also used for users.db (KIMO_SHARE_DIR)
    SESSIONS_DIR="${KIMO_SESSION_DATA_DIR:-$PROJECT_DIR/data/sessions}"
    mkdir -p "$SESSIONS_DIR"
    export KIMO_SESSIONS_DIR="$SESSIONS_DIR"
    export KIMO_SHARE_DIR="$SESSIONS_DIR"

    # Static files (from repo if not overridden)
    if [ -z "$KIMO_WEB_STATIC_DIR" ]; then
        STATIC_DIR="$PROJECT_DIR/src/kimo_cli/web/static"
        if [ -d "$STATIC_DIR" ]; then
            export KIMO_WEB_STATIC_DIR="$STATIC_DIR"
        fi
    fi

    # Resolve host and port (CLI flag > env var > default)
    LISTEN_PORT="${CLI_PORT:-${KIMO_WEB_PORT:-5494}}"
    # Loopback by default: local mode runs the agent directly on this host
    # (KIMO_USE_CONTAINERS=false) and authentication is only enforced when a
    # session token is configured, so a 0.0.0.0 default exposed it to the LAN.
    LISTEN_HOST="${CLI_HOST:-${KIMO_WEB_HOST:-127.0.0.1}}"

    # Checked on the resolved value, not just on --port: KIMO_WEB_PORT comes
    # out of .env, which nobody validates, and an unusable port there failed
    # inside uvicorn after the banner had already announced the address.
    if ! [[ "$LISTEN_PORT" =~ ^[0-9]+$ ]] || [ "${#LISTEN_PORT}" -gt 5 ] || [ "$LISTEN_PORT" -lt 1 ] || [ "$LISTEN_PORT" -gt 65535 ]; then
        echo "ERROR: port must be a number between 1 and 65535 (got '$LISTEN_PORT')."
        exit 1
    fi
    if [ -z "$LISTEN_HOST" ]; then
        echo "ERROR: host must not be empty."
        exit 1
    fi

    # Binding beyond loopback without a strong token would expose config (with
    # plaintext provider API keys) and host-level agent execution to everyone
    # who can reach the port.
    if ! is_loopback_host "$LISTEN_HOST"; then
        token_ok=1
        token="${KIMO_WEB_SESSION_TOKEN:-}"
        if [ -z "$token" ]; then
            token_ok=0
        else
            case "$token" in
                change-me-to-a-random-token|dev-token-change-in-production|changeme|change-me) token_ok=0 ;;
            esac
            if [ "${#token}" -lt 16 ] || [ "$token" != "${token//[[:space:]]/}" ]; then
                token_ok=0
            fi
        fi
        if [ "$token_ok" -ne 1 ]; then
            echo "ERROR: refusing to listen on ${LISTEN_HOST} without a strong KIMO_WEB_SESSION_TOKEN."
            echo "       Local mode serves config (including API keys) and host-level agents over HTTP."
            echo "       Set KIMO_WEB_SESSION_TOKEN (e.g. openssl rand -hex 24) or bind 127.0.0.1."
            exit 1
        fi
    fi

    echo ""
    echo "Configuration:"
    echo "  Listen:       ${LISTEN_HOST}:${LISTEN_PORT}"
    echo "  LLM Provider: ${LLM_PROVIDER:-not set}"
    echo "  Sessions Dir: ${KIMO_SESSIONS_DIR}"
    echo "  Default Work: ${KIMO_DEFAULT_WORK_DIR}"
    echo "  Browser:      disabled"
    echo "  Jupyter:      disabled"
    echo ""

    # PYTHONSAFEPATH=1 keeps the working directory off sys.path[0]: `python -m`
    # would otherwise prefer a stray kimo_cli/ or uvicorn.py in the caller's
    # directory over PYTHONPATH and site-packages.
    PYTHONSAFEPATH=1 exec "$PYTHON" -m uvicorn "kimo_cli.web.app:create_app" \
        --factory \
        --host "$LISTEN_HOST" \
        --port "$LISTEN_PORT" \
        --log-level info \
        --timeout-graceful-shutdown 3
}

# ============================================================
# Main
# ============================================================

load_env
# .env is sourced under `set -o allexport`, so a MODE written in it lands on
# top of what the command line just set — the reverse of the precedence this
# script's own --help documents. Put the flag back. (--port/--host are parsed
# straight into CLI_PORT/CLI_HOST and never read a generic PORT/HOST, so a
# .env holding PORT=3000 for some other service cannot hijack the web port.)
if [ -n "$CLI_MODE" ]; then MODE="$CLI_MODE"; fi
detect_mode

case "$MODE" in
    docker) start_docker ;;
    local)  start_local ;;
    *)
        echo "ERROR: Unknown mode '$MODE'. Use 'docker' or 'local'."
        exit 1
        ;;
esac
