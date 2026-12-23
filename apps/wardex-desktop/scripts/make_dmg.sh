#!/usr/bin/env bash
# make_dmg.sh — build the release DMGs: signed, notarized, stapled.
#
# MLX ships one wheel per macOS generation, and the one pip picks on a new
# Mac does not load on an older macOS. So a release has two DMGs:
#   macos15   MLX built for macOS 15; runs on macOS 15.0 and later
#   macos26   MLX built for macOS 26.2, with the M5 GPU's neural accelerators
#
# Usage:
#   make_dmg.sh                 # both
#   make_dmg.sh 15 | 26         # one of them
#
# Env:
#   WARDEX_SIGN_IDENTITY    "Developer ID Application: …". Default: the only
#                           such identity in the keychain. "-" makes an ad-hoc
#                           DMG for local tests.
#   WARDEX_NOTARY_PROFILE   notarytool keychain profile. Create it once with:
#                             xcrun notarytool store-credentials <profile>
#                           Without it the DMGs are signed but not notarized.
#   PYTHON_BIN              Python 3.11 with the project's dev tools
#                           (default: .venv/bin/python)
#
# Output: apps/wardex-desktop/build/dmg/Wardex-<version>-macos{15,26}.dmg
# and SHA256SUMS next to them.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$PROJECT_DIR/../.." && pwd)"
PACKAGING_DIR="$REPO_ROOT/packaging"
WORK_DIR="$PROJECT_DIR/build/dmg"

log() { printf '\033[1;34m[make_dmg]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[make_dmg ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

case "${1:-all}" in
    all) VARIANTS=(15 26) ;;
    15|26) VARIANTS=("$1") ;;
    *) die "unknown argument '$1' (expected 15 or 26)" ;;
esac

export PYTHON_BIN="${PYTHON_BIN:-$REPO_ROOT/.venv/bin/python}"
[ -x "$PYTHON_BIN" ] || die "no Python at $PYTHON_BIN — run 'make dev' or set PYTHON_BIN."
export PATH="$(dirname "$PYTHON_BIN"):$PATH"

if [ -z "${WARDEX_SIGN_IDENTITY:-}" ]; then
    identities="$(security find-identity -v -p codesigning \
        | sed -n 's/.*"\(Developer ID Application: [^"]*\)".*/\1/p' | sort -u)"
    [ -n "$identities" ] || die "no Developer ID Application certificate in the keychain. Set WARDEX_SIGN_IDENTITY=- for an ad-hoc test build."
    [ "$(printf '%s\n' "$identities" | wc -l)" -eq 1 ] \
        || die "several Developer ID certificates found; choose one with WARDEX_SIGN_IDENTITY."
    WARDEX_SIGN_IDENTITY="$identities"
fi
export WARDEX_SIGN_IDENTITY
NOTARY_PROFILE="${WARDEX_NOTARY_PROFILE:-}"
[ -z "$NOTARY_PROFILE" ] || [ "$WARDEX_SIGN_IDENTITY" != "-" ] \
    || die "an ad-hoc build cannot be notarized."

VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$REPO_ROOT/wardex/_version.py")"
[ -n "$VERSION" ] || die "could not read the version."
[ -z "$(git -C "$REPO_ROOT" status --porcelain)" ] \
    || log "warning: the working tree has uncommitted changes; do not publish this build."

# --- Python layers ----------------------------------------------------------

BASE_EXPORT="$PACKAGING_DIR/_export"
current="$("$PYTHON_BIN" "$PACKAGING_DIR/build.py" --print-fingerprint)"
if [ "$(cat "$BASE_EXPORT/.fingerprint" 2>/dev/null || true)" != "$current" ]; then
    log "Building the Python layers…"
    "$PYTHON_BIN" "$PACKAGING_DIR/build.py" --venvstacks-only
fi

_check_minimum_macos() {
    # Every native file must load on the oldest macOS the app claims.
    "$PYTHON_BIN" "$SCRIPT_DIR/check_minimum_macos.py" "$1" "$2" \
        || die "the app contains native code that needs a newer macOS than $2."
}

mkdir -p "$WORK_DIR"
for variant in "${VARIANTS[@]}"; do
    case "$variant" in
        15) wheel_target=15.0; app_target=15.0 ;;
        # The macosx_26_0 wheels are really built for 26.2.
        26) wheel_target=26.0; app_target=26.2 ;;
    esac
    export_dir="$WORK_DIR/export-macos$variant"
    stage="$WORK_DIR/stage-macos$variant"
    app="$stage/Wardex.app"
    dmg="$WORK_DIR/Wardex-$VERSION-macos$variant.dmg"

    log "=== macOS $variant ==="
    rm -rf "$export_dir" "$stage" "$dmg"
    cp -Rc "$BASE_EXPORT" "$export_dir"
    "$PYTHON_BIN" -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import build
build.swap_platform_wheels(Path(sys.argv[2]), sys.argv[3])
' "$PACKAGING_DIR" "$export_dir" "$wheel_target"

    WARDEX_EXPORT_DIR="$export_dir" \
    WARDEX_NEXT_OUT="$stage" \
    WARDEX_APP_DEPLOYMENT_TARGET="$app_target" \
        "$SCRIPT_DIR/build.sh" release --with-custom-kernel --no-rebuild-donor

    log "Checking the app…"
    codesign --verify --deep --strict "$app"
    _check_minimum_macos "$app" "$app_target"
    # Runs the signed interpreter, so it also proves the entitlements work.
    # From /, because `python -c` would import wardex from the source tree.
    (cd / && PYTHONPATH='' "$app/Contents/MacOS/wardex-cluster-python" -c '
import numba
import mlx.core as mx
from wardex.custom_kernels import native_kernel_status
missing = {k: v["import_error"] for k, v in native_kernel_status().items() if not v["available"]}
assert not missing, missing
assert mx.sum(mx.ones((8, 8)) @ mx.ones((8, 8))).item() == 512
assert numba.njit(lambda x: x + 1)(1) == 2
print("  MLX", mx.__version__, "+ native kernels + numba work")
')

    log "Creating $(basename "$dmg")…"
    ln -s /Applications "$stage/Applications"
    hdiutil create -quiet -volname "Wardex $VERSION" -srcfolder "$stage" \
        -fs HFS+ -format ULFO "$dmg"
    rm "$stage/Applications"

    if [ "$WARDEX_SIGN_IDENTITY" != "-" ]; then
        codesign --force --timestamp --sign "$WARDEX_SIGN_IDENTITY" "$dmg"
    fi
    if [ -n "$NOTARY_PROFILE" ]; then
        log "Notarizing (Apple usually answers within minutes)…"
        result="$(xcrun notarytool submit "$dmg" --keychain-profile "$NOTARY_PROFILE" \
            --wait --output-format json)" || { printf '%s\n' "$result" >&2; die "notarytool failed."; }
        if ! printf '%s' "$result" | grep -q '"status" *: *"Accepted"'; then
            printf '%s\n' "$result" >&2
            die "Apple did not accept the DMG. Read why with: xcrun notarytool log <id> --keychain-profile $NOTARY_PROFILE"
        fi
        xcrun stapler staple "$dmg"
        spctl --assess --type open --context context:primary-signature "$dmg"
    else
        log "warning: WARDEX_NOTARY_PROFILE is not set; $(basename "$dmg") is NOT notarized."
    fi
done

(cd "$WORK_DIR" && shasum -a 256 "Wardex-$VERSION"-macos*.dmg > SHA256SUMS && cat SHA256SUMS)
log "Done: $WORK_DIR"
