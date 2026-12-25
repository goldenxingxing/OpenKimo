#!/bin/bash
# Sign a .app (or a standalone binary) with the stable identity and prove it took.
#
# Usage: packaging/sign_app.sh [<path>]
#        packaging/sign_app.sh --verify-only [<path>]
#
# <path> defaults to /Applications/OpenKimo.app; a file path signs/verifies that
# binary instead (e.g. the PyInstaller build under dist/onefile/).
#
# Use after any in-place change to a bundle: copying files into it breaks the
# seal, and macOS then treats the app as unsigned code — TCC grants stop
# matching even though System Settings still lists them as enabled.
#
# The identity must stay the same across builds; that is what makes the
# designated requirement certificate-based instead of a per-build cdhash.
set -euo pipefail

TARGET="/Applications/OpenKimo.app"
VERIFY_ONLY=0
if [ "${1:-}" = "--verify-only" ]; then
    VERIFY_ONLY=1
    [ $# -gt 1 ] && TARGET="$2"
else
    [ $# -gt 0 ] && TARGET="$1"
fi
IDENTITY="${CODESIGN_IDENTITY:-OpenKimo Local Signing}"
# Same entitlements packaging/build.py applies to the bundle's launcher: the
# bundled Python dlopen()s ad-hoc-signed extension modules, which library
# validation rejects otherwise. Signing without them strips them and the app then
# fails at startup. A standalone binary gets none — it loads nothing extra.
HERE="$(cd "$(dirname "$0")" && pwd)"
ENTITLEMENTS="${ENTITLEMENTS:-$HERE/launcher.entitlements}"

if [ -d "$TARGET" ]; then
    KIND=bundle
    SIGN_ARGS=(--entitlements "$ENTITLEMENTS")
    VERIFY_ARGS=(--deep --strict)
elif [ -f "$TARGET" ]; then
    KIND=binary
    SIGN_ARGS=()
    VERIFY_ARGS=(--strict)
else
    echo "✘ no such bundle or binary: $TARGET"
    exit 1
fi

# Same rule as packaging/build.py's sign_app: hardened runtime + secure timestamp
# only for a notarized Developer ID build. Re-signing without `--options runtime`
# strips the hardened-runtime flag from the bundle (codesign does not carry it
# over), and a local self-signed identity has no timestamp server to talk to.
if [ "${IDENTITY#Developer ID}" != "$IDENTITY" ]; then
    SIGN_ARGS+=(--options runtime --timestamp)
fi

if [ "$VERIFY_ONLY" = 0 ] && ! security find-identity -v -p codesigning 2>/dev/null | grep -qF "\"$IDENTITY\""; then
    echo "✘ no code-signing identity named '$IDENTITY'"
    echo "  Create it once: packaging/make_local_signing_identity.sh"
    exit 1
fi

if [ "$VERIFY_ONLY" = 0 ]; then
    echo "==> codesign ($IDENTITY): $TARGET"
    codesign --force --sign "$IDENTITY" --no-strict "${SIGN_ARGS[@]}" "$TARGET"
fi

echo "==> verify"
codesign --verify "${VERIFY_ARGS[@]}" "$TARGET"

echo "==> identity"
identity_info="$(codesign -dvv "$TARGET" 2>&1)"
printf '%s\n' "$identity_info" | grep -E "Authority=|Signature=adhoc" || true
if printf '%s\n' "$identity_info" | grep -qF "Signature=adhoc"; then
    echo "✘ $TARGET is ad-hoc signed, not signed with '$IDENTITY'"
    exit 1
fi
if ! printf '%s\n' "$identity_info" | grep -qF "Authority=$IDENTITY"; then
    echo "✘ $TARGET is not signed with '$IDENTITY' (no 'Authority=$IDENTITY' in codesign -dvv)"
    exit 1
fi

requirement="$(codesign -d --requirements - "$TARGET" 2>&1 | grep designated || true)"
echo "==> $requirement"
if printf '%s' "$requirement" | grep -q cdhash; then
    echo "✘ designated requirement is a cdhash: macOS TCC grants will not survive the next build"
    exit 1
fi

echo "✓ $KIND signed and verified; grants survive rebuilds signed with '$IDENTITY'"
