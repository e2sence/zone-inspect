#!/usr/bin/env bash
# ─── Zone Inspect — fetch the model weights ──────────────────────────────────
# The app never downloads its neural-network weights; it reads them from
# models/ next to the code. Run this once on a machine with internet access,
# then carry models/ along with the code (it is not stored in git).
#
#   ./run-fetch-model.sh           download into models/ and verify
#   ./run-fetch-model.sh verify    only verify the file already there
set -euo pipefail
cd "$(dirname "$0")"

# Must match WEIGHTS_FILE / WEIGHTS_SHA256 in nn_engine.py
FILE="efficientnet_b4_rwightman-23ab8bcd.pth"
SHA256="23ab8bcd5bdbef61a7a43b91adcad81f622fd7f36fb4935a569828d77888c44e"
URL="https://download.pytorch.org/models/$FILE"
DEST="models/$FILE"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

verify() {
    [ -f "$DEST" ] || { echo "Not found: $DEST" >&2; return 1; }
    local actual
    actual=$(sha256_of "$DEST")
    if [ "$actual" != "$SHA256" ]; then
        echo "Checksum mismatch for $DEST" >&2
        echo "  expected $SHA256" >&2
        echo "  actual   $actual" >&2
        return 1
    fi
    echo "OK: $DEST"
}

case "${1:-fetch}" in
    verify)
        verify
        ;;
    fetch)
        if verify 2>/dev/null; then
            exit 0
        fi
        mkdir -p models
        echo "Downloading $URL ..."
        curl -fL --retry 3 -o "$DEST.part" "$URL"
        mv "$DEST.part" "$DEST"
        verify
        ;;
    *)
        echo "Usage: $0 [fetch|verify]" >&2
        exit 2
        ;;
esac
