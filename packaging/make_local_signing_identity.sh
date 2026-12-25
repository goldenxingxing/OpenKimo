#!/bin/bash
# Create the stable local code-signing identity OpenKimo builds are signed with.
#
# Why this exists: an ad-hoc signature ("codesign --sign -") has no Team ID, so
# its designated requirement collapses to a single cdhash. macOS TCC stores that
# requirement with every grant, so the next build (new cdhash) fails to match it:
# Screen Recording / Accessibility / Full Disk Access stop working while System
# Settings still shows them as enabled. Signing with one stable identity instead
# gives a certificate-based requirement that survives rebuilds.
#
# Idempotent: exits 0 when the identity already exists.
#
# A self-signed certificate is enough for local builds. Releases signed for
# distribution should use "Developer ID Application: ..." instead (Team ID +
# notarization) — pass it as $CODESIGN_IDENTITY to packaging/sign_app.sh.
set -euo pipefail

NAME="${CODESIGN_IDENTITY:-OpenKimo Local Signing}"
KEYCHAIN="${KEYCHAIN:-$HOME/Library/Keychains/login.keychain-db}"

work="$(mktemp -d "${TMPDIR:-/tmp}/oksign.XXXXXX")"
trap 'rm -rf "$work"' EXIT

# Is $NAME a valid code-signing identity in $KEYCHAIN?
# `find-identity` takes keychain paths positionally (there is no -k), and its
# output is captured first so `grep` never exits early and SIGPIPEs it under
# `set -o pipefail` (which would turn a match into a false negative).
identity_present() {
    local listing
    listing="$(security find-identity -v -p codesigning "$KEYCHAIN" 2>/dev/null || true)"
    printf '%s\n' "$listing" | grep -F "\"$NAME\"" >/dev/null
}

# Trust settings are limited to code signing (`-p codeSign`), not all policies.
trust_code_signing() {
    security add-trusted-cert -p codeSign -r trustRoot -k "$KEYCHAIN" "$1" >/dev/null
}

if identity_present; then
    echo "✓ code-signing identity already present: $NAME"
    exit 0
fi

# `find-identity -v` only lists identities that are currently valid (trusted and
# unexpired). A same-named certificate that is merely untrusted is invisible to
# it, so check for the certificate itself: generating a second one with the same
# CN would make `codesign --sign "$NAME"` ambiguous.
if security find-certificate -c "$NAME" "$KEYCHAIN" >/dev/null 2>&1; then
    echo "==> certificate \"$NAME\" exists but is not a valid code-signing identity; re-trusting it"
    if security find-certificate -c "$NAME" -p "$KEYCHAIN" > "$work/existing.pem" 2>/dev/null \
        && [ -s "$work/existing.pem" ] \
        && trust_code_signing "$work/existing.pem" \
        && identity_present; then
        echo "✓ code-signing identity present: $NAME"
        exit 0
    fi
    echo "✘ certificate \"$NAME\" exists in $KEYCHAIN but is not a valid code-signing identity." >&2
    echo "  Remove it and re-run: security delete-certificate -c \"$NAME\" \"$KEYCHAIN\"" >&2
    exit 1
fi

echo "==> generating self-signed code-signing certificate: $NAME"
openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
    -keyout "$work/key.pem" -out "$work/cert.pem" \
    -subj "/CN=$NAME/O=OpenKimo Local/C=CN" \
    -addext "basicConstraints=critical,CA:false" \
    -addext "keyUsage=critical,digitalSignature" \
    -addext "extendedKeyUsage=critical,codeSigning" 2>/dev/null

# Pin portable PBE/MAC algorithms: OpenSSL 3.x defaults to AES-256-CBC + PBKDF2
# which macOS `security import` rejects with a misleading "MAC verification
# failed" error. 3DES + SHA1 is understood by OpenSSL 3 and LibreSSL alike.
openssl pkcs12 -export -inkey "$work/key.pem" -in "$work/cert.pem" \
    -out "$work/id.p12" -passout pass:openkimo -name "$NAME" \
    -keypbe PBE-SHA1-3DES -certpbe PBE-SHA1-3DES -macalg sha1

# No -A: it means "allow any application to access the key without warning",
# which defeats the codesign-only ACL set by -T.
echo "==> importing into the keychain ($KEYCHAIN; -T /usr/bin/codesign: only codesign may use the key)"
security import "$work/id.p12" -k "$KEYCHAIN" -P openkimo -T /usr/bin/codesign >/dev/null

echo "==> trusting the certificate for code signing only (user trust settings)"
trust_code_signing "$work/cert.pem"

identity_present \
    || { echo "✘ identity missing after import" >&2; exit 1; }

echo "✓ created: $NAME"
echo "  Next: packaging/sign_app.sh /Applications/OpenKimo.app"
echo "  If macOS did not prompt again afterwards: tccutil reset ScreenCapture ai.openkimo.app"
