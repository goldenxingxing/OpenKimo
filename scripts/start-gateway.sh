#!/bin/bash
set -e

# Files created from here on (users.db, config.toml, OAuth credentials, session
# state) inherit the umask. The image default is 022, i.e. 0644/0755; tighten
# it so credentials are not world-readable on a shared volume.
umask 077

echo "========================================"
echo "  kimo-agent-gateway starting up..."
echo "========================================"

# Determine listen host/port
HOST="${KIMO_WEB_HOST:-0.0.0.0}"
PORT="${KIMO_WEB_PORT:-5494}"

is_loopback_host() {
    case "$1" in
        127.0.0.1|localhost|::1|"[::1]") return 0 ;;
        *) return 1 ;;
    esac
}

# Validate required environment. A token copied verbatim from the repo's own
# examples is publicly known, and a very short/blank one is trivially guessable;
# neither protects a 0.0.0.0 listener.
TOKEN="${KIMO_WEB_SESSION_TOKEN:-}"
if [ -z "$TOKEN" ]; then
    echo "WARNING: KIMO_WEB_SESSION_TOKEN is not set."
    echo "         Running without authentication - suitable for local development only."
else
    case "$TOKEN" in
        change-me-to-a-random-token|dev-token-change-in-production|changeme|change-me)
            echo "ERROR: KIMO_WEB_SESSION_TOKEN is a public placeholder value." >&2
            echo "       Generate a strong random token, e.g.: openssl rand -hex 24" >&2
            exit 1
            ;;
    esac
    if [ "${#TOKEN}" -lt 16 ] || [ "$TOKEN" != "${TOKEN//[[:space:]]/}" ]; then
        echo "WARNING: KIMO_WEB_SESSION_TOKEN is weak (shorter than 16 characters or contains whitespace)." >&2
        echo "         Use a long random value, e.g.: openssl rand -hex 24" >&2
    fi
fi

# Validate LLM configuration. Credentials can also come from LLM_PROVIDERS
# (YAML entries carrying their own api_key) or from providers configured in
# the web UI and persisted to config.toml.
has_llm_config() {
    if [ -n "${LLM_PROVIDERS:-}" ]; then
        return 0
    fi
    for var in OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY GEMINI_API_KEY \
        MOONSHOT_API_KEY DEEPSEEK_API_KEY OPENROUTER_API_KEY; do
        if [ -n "${!var:-}" ]; then
            return 0
        fi
    done
    local share_dir="${KIMO_SHARE_DIR:-$HOME/.kimo}"
    if [ -s "$share_dir/config.toml" ]; then
        return 0
    fi
    return 1
}
if ! has_llm_config; then
    echo "WARNING: No LLM provider configured."
    echo "         Set OPENAI_API_KEY / ANTHROPIC_API_KEY (or another provider key),"
    echo "         LLM_PROVIDERS, or configure a provider in the web UI (config.toml)."
fi

# Persistent state (users.db, session transcripts, credentials, config.toml) is
# stored under KIMO_SHARE_DIR (get_share_dir()), which defaults to ~/.kimo
# when unset. Export it so a volume mounted at /data/sessions actually backs
# the data, and keep KIMO_SESSIONS_DIR in sync without discarding overrides.
export KIMO_SHARE_DIR="${KIMO_SHARE_DIR:-/data/sessions}"
export KIMO_SESSIONS_DIR="${KIMO_SESSIONS_DIR:-$KIMO_SHARE_DIR}"
mkdir -p "$KIMO_SHARE_DIR" "$KIMO_SESSIONS_DIR"
# 会话目录里放的是 users.db 和会话记录（含 web token 之类的凭据）。mkdir 只
# 服从 umask，镜像里通常是 022，也就是全局可读的 755。
chmod 700 "$KIMO_SHARE_DIR" "$KIMO_SESSIONS_DIR"

# Web UI static files directory (keep a caller-supplied override)
export KIMO_WEB_STATIC_DIR="${KIMO_WEB_STATIC_DIR:-/app/src/kimo_cli/web/static}"

# Set Python path to include source
# ${PYTHONPATH:+:...} so an unset PYTHONPATH does not leave a trailing
# colon: an empty path entry means the cwd, putting /app on sys.path,
# where a stray top-level module would shadow an installed one.
export PYTHONPATH="/app/src${PYTHONPATH:+:$PYTHONPATH}"

# Validate before handing PORT to uvicorn, which otherwise fails late with an
# opaque error after the startup banner has already announced the address.
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "${#PORT}" -gt 5 ] || [ "$((10#$PORT))" -lt 1 ] || [ "$((10#$PORT))" -gt 65535 ]; then
    echo "ERROR: KIMO_WEB_PORT must be a number between 1 and 65535 (got '$PORT')." >&2
    exit 1
fi

# 0.0.0.0 is required inside the container (the port is published by Docker),
# but binding it without a session token exposes the whole UI to the network.
if [ -z "$TOKEN" ] && ! is_loopback_host "$HOST"; then
  echo "WARNING: KIMO_WEB_SESSION_TOKEN is unset and the gateway listens on ${HOST}." >&2
  echo "         Anyone who can reach this port can use the UI. Set a token." >&2
fi

echo ""
echo "Configuration:"
echo "  Listen:       ${HOST}:${PORT}"
echo "  LLM Provider: ${LLM_PROVIDER:-not set}"
echo "  Sessions Dir: ${KIMO_SESSIONS_DIR}"
echo "  Share Dir:    ${KIMO_SHARE_DIR}"
echo "  Sandbox Image: ${SANDBOX_IMAGE:-kimo-agent-sandbox:latest}"
echo ""

# Start the web server via uvicorn (factory mode reads env vars directly)
exec uvicorn "kimo_cli.web.app:create_app" \
    --factory \
    --host "$HOST" \
    --port "$PORT" \
    --log-level info \
    --timeout-graceful-shutdown 3
