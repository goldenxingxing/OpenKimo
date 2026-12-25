#!/usr/bin/env bash
set -euo pipefail

# Pin the uv installer release and verify its SHA-256 before executing it,
# matching scripts/install.ps1. Streaming astral.sh/uv/install.sh straight into
# `sh` executed whatever bytes had arrived, and an unpinned URL ran whatever
# the server served that day.
UV_VERSION="0.13.15"
UV_INSTALLER_URL="https://astral.sh/uv/${UV_VERSION}/install.sh"
UV_INSTALLER_SHA256="5a0906a450d34d1fe2a5436538ca85129d0bd906a358aad064e0a4936ea4c277"

# The PATH this script was started with: whether the tool bin directory was
# already on it decides if the user's own shell finds `kimo` afterwards.
ORIGINAL_PATH="${PATH:-}"

download() {
  local url="$1" dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 15 --max-time 120 "$url" -o "$dest"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$dest" "$url"
  else
    echo "Error: curl or wget is required to install uv." >&2
    return 1
  fi
}

sha256_of() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$file" | awk '{print $NF}'
  else
    return 1
  fi
}

install_uv() {
  local tmp actual
  tmp="$(mktemp "${TMPDIR:-/tmp}/uv-install.XXXXXX.sh")" || return 1
  if ! download "$UV_INSTALLER_URL" "$tmp"; then
    rm -f "$tmp"
    echo "Error: failed to download the uv installer." >&2
    return 1
  fi
  if ! actual="$(sha256_of "$tmp")"; then
    rm -f "$tmp"
    echo "Error: no sha256 tool (sha256sum/shasum/openssl) to verify the uv installer." >&2
    return 1
  fi
  actual="$(printf '%s' "$actual" | tr 'A-Z' 'a-z')"
  if [ "$actual" != "$UV_INSTALLER_SHA256" ]; then
    rm -f "$tmp"
    echo "Error: uv installer checksum mismatch (expected $UV_INSTALLER_SHA256, got $actual)." >&2
    return 1
  fi
  local rc=0
  sh "$tmp" || rc=$?
  rm -f "$tmp"
  return "$rc"
}

# Resolve the uv the installer actually put down. `command -v uv` after adding
# ~/.local/bin could still find an older or broken copy there, and installers
# honouring UV_INSTALL_DIR wrote somewhere else entirely.
find_uv() {
  local install_dir="${UV_INSTALL_DIR:-}" candidate
  for candidate in \
    ${install_dir:+"$install_dir/bin/uv"} \
    ${install_dir:+"$install_dir/uv"} \
    "$HOME/.local/bin/uv" \
    "$HOME/.cargo/bin/uv"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  command -v uv 2>/dev/null
}

if UV_BIN="$(command -v uv 2>/dev/null)"; then
  :
else
  install_uv
  UV_BIN="$(find_uv)" || {
    echo "Error: uv not found after installation." >&2
    exit 1
  }
fi

if ! "$UV_BIN" --version >/dev/null 2>&1; then
  echo "Error: $UV_BIN is not a working uv binary." >&2
  exit 1
fi

# The resolved uv goes first so a stale copy elsewhere on PATH is not used.
UV_DIR="$(cd "$(dirname "$UV_BIN")" && pwd)"
export PATH="$UV_DIR:$PATH"

"$UV_BIN" tool install --python 3.13 kimo-cli

# `uv tool install` is silent when its bin directory is on PATH only because
# this script put it there: the user's own shell never sees it and `kimo`
# answers command not found. Say what to do about it.
TOOL_BIN_DIR="${UV_TOOL_BIN_DIR:-$HOME/.local/bin}"
case ":$ORIGINAL_PATH:" in
  *":$TOOL_BIN_DIR:"*) ;;
  *)
    echo
    echo "kimo was installed into $TOOL_BIN_DIR, which is not on your shell's PATH."
    echo "Add it to your shell profile, or run 'uv tool update-shell':"
    echo "  export PATH=\"$TOOL_BIN_DIR:\$PATH\""
    ;;
esac
