#!/usr/bin/env bash
set -euo pipefail

# Prepare benchmark runtime:
# 1) install pinned Harbor CLI
# 2) clone/update pinned Terminal-Bench-2 cache

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required but not found. Install uv first." >&2
  exit 1
fi

HARBOR_VERSION="${HARBOR_VERSION:-0.5.0}"

echo "Installing Harbor pinned version: ${HARBOR_VERSION}"
uv tool install --force "harbor==${HARBOR_VERSION}"

# uv installs console scripts into its tool bin dir and does not modify PATH.
UV_TOOL_BIN_DIR="$(uv tool dir --bin 2>/dev/null || true)"
if [ -n "${UV_TOOL_BIN_DIR}" ]; then
  case ":${PATH}:" in
    *":${UV_TOOL_BIN_DIR}:"*) ;;
    *)
      export PATH="${UV_TOOL_BIN_DIR}:${PATH}"
      echo "Note: added ${UV_TOOL_BIN_DIR} to PATH for this script."
      echo "Add it to your shell profile for later commands (e.g. run_smoke.sh)."
      ;;
  esac
fi
harbor --version

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEFAULT_TARGET_DIR="${ROOT_DIR}/terminal_bench_2_cache"
TARGET_DIR="${TERMINAL_BENCH_2_DIR:-$DEFAULT_TARGET_DIR}"
MIRROR_PREFIX="${GH_MIRROR_PREFIX:-}"
UPSTREAM_REPO="https://github.com/laude-institute/terminal-bench-2"
CLONE_URL="${MIRROR_PREFIX}${UPSTREAM_REPO}"
TERMINAL_BENCH_2_REF="${TERMINAL_BENCH_2_REF:-53ff2b87d621bdb97b455671f2bd9728b7d86c11}"

# Only reuse a standalone repository rooted at TARGET_DIR itself. An empty
# pre-created directory is cloned into; a non-empty unexpected directory is
# refused before any git state is modified.
if [ -d "${TARGET_DIR}" ] && [ -n "$(ls -A "${TARGET_DIR}" 2>/dev/null || true)" ]; then
  TOPLEVEL="$(git -C "${TARGET_DIR}" rev-parse --show-toplevel 2>/dev/null || true)"
  if [ "${TOPLEVEL}" != "$(cd "${TARGET_DIR}" && pwd -P)" ] && [ "${TOPLEVEL}" != "$(cd "${TARGET_DIR}" && pwd)" ]; then
    echo "Terminal-Bench-2 cache is not a standalone git repository of its own: ${TARGET_DIR}" >&2
    echo "Refusing to modify it. Remove it or point TERMINAL_BENCH_2_DIR at a dedicated cache path." >&2
    exit 1
  fi
  EXISTING_ORIGIN="$(git -C "${TARGET_DIR}" remote get-url origin 2>/dev/null || true)"
  if [ "${EXISTING_ORIGIN}" != "${CLONE_URL}" ] && [ "${EXISTING_ORIGIN}" != "${UPSTREAM_REPO}" ]; then
    echo "Terminal-Bench-2 cache has an unexpected origin (${EXISTING_ORIGIN:-none}): ${TARGET_DIR}" >&2
    exit 1
  fi
else
  echo "Cloning Terminal-Bench-2 to ${TARGET_DIR}"
  rm -rf "${TARGET_DIR}"
  git clone --depth 1 "${CLONE_URL}" "${TARGET_DIR}"
fi

echo "Checking out Terminal-Bench-2 pinned ref: ${TERMINAL_BENCH_2_REF}"
if ! git -C "${TARGET_DIR}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "Terminal-Bench-2 cache is not a git repository: ${TARGET_DIR}" >&2
  exit 1
fi
git -C "${TARGET_DIR}" remote set-url origin "${CLONE_URL}"
git -C "${TARGET_DIR}" fetch --depth 1 origin "${TERMINAL_BENCH_2_REF}"
git -C "${TARGET_DIR}" reset --hard FETCH_HEAD

echo "Terminal-Bench-2 ready: ${TARGET_DIR} @ ${TERMINAL_BENCH_2_REF}"
