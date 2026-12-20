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

if security find-identity -v -p codesigning 2>/dev/null | grep -qF "\"$NAME\""; then
    echo "✓ code-signing identity already present: $NAME"
    exit 0
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/oksign.XXXXXX")"
trap 'rm -rf "$work"' EXIT

echo "==> generating self-signed code-signing certificate: $NAME"
openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
    -keyout "$work/key.pem" -out "$work/cert.pem" \
    -subj "/CN=$NAME/O=OpenKimo Local/C=CN" \
    -addext "basicConstraints=critical,CA:false" \
    -addext "keyUsage=critical,digitalSignature" \
    -addext "extendedKeyUsage=critical,codeSigning" 2>/dev/null

openssl pkcs12 -export -inkey "$work/key.pem" -in "$work/cert.pem" \
    -out "$work/id.p12" -passout pass:openkimo -name "$NAME"

echo "==> importing into the login keychain (-A: codesign may use the key)"
security import "$work/id.p12" -k "$KEYCHAIN" -P openkimo -T /usr/bin/codesign -A >/dev/null

echo "==> trusting the certificate for code signing (user trust settings)"
security add-trusted-cert -r trustRoot -k "$KEYCHAIN" "$work/cert.pem" >/dev/null

security find-identity -v -p codesigning | grep -F "\"$NAME\"" \
    || { echo "✘ identity missing after import"; exit 1; }

echo "✓ created: $NAME"
echo "  Next: packaging/sign_app.sh /Applications/OpenKimo.app"
echo "  If macOS did not prompt again afterwards: tccutil reset ScreenCapture ai.openkimo.app"
