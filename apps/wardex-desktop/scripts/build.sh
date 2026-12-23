#!/usr/bin/env bash
# build.sh — produce a runnable Wardex.app for macOS.
#
# The app is a small Rust program (this folder) around the Python server.
# The bundle is put together here, without the Tauri CLI and without Node:
#   1. cargo builds the shell binary; the pages in ui/ are compiled into it
#   2. (auto) rebuild the venvstacks export if sources have drifted
#   3. stage Wardex.app: the binary, Info.plist, the icon, and the
#      venvstacks-produced Python layers under Contents/Resources/Python/
#   4. embed the wardex and wardex_web packages from the worktree, write the
#      two command wrappers, and ad-hoc sign
#
# venvstacks is the single source of truth for the bundle's Python
# environment. If a dep needs to move, edit packaging/venvstacks.toml (or
# bump pyproject.toml + uv.lock for the project itself) and let the
# fingerprint check trigger a fresh venvstacks rebuild.
#
# Donor source resolution (in order):
#   1. $WARDEX_DONOR_APP — explicit override (e.g. /Applications/Wardex.app).
#                        Bypasses venvstacks rebuild; uses the override as-is.
#   2. packaging/_export/ — the venvstacks export tree. Default for dev
#                           builds. Rebuilt automatically when stale
#                           (fingerprint of pyproject.toml + venvstacks.toml
#                           + uv.lock differs from packaging/_export/.fingerprint).
#   3. /Applications/Wardex.app — last-resort fallback when --no-rebuild-donor
#                               is set and no local export exists.
#
# Usage:
#   apps/wardex-desktop/scripts/build.sh                    # release, auto-rebuild donor when stale
#   apps/wardex-desktop/scripts/build.sh debug              # debug build of the shell instead
#   apps/wardex-desktop/scripts/build.sh shell              # rebuild the shell only; reuse existing _export/
#   apps/wardex-desktop/scripts/build.sh shell debug        # the same, debug build
#   apps/wardex-desktop/scripts/build.sh shell-fast         # like shell, but skip embedded native signing
#   apps/wardex-desktop/scripts/build.sh release --bare     # skip Python embed (no server,
#                                                           # just the shell)
#   apps/wardex-desktop/scripts/build.sh release --with-custom-kernel
#                                                           # build and bundle optional
#                                                           # native custom kernels
#   apps/wardex-desktop/scripts/build.sh --rebuild-donor    # force venvstacks rebuild
#   apps/wardex-desktop/scripts/build.sh --no-rebuild-donor # never rebuild; use
#                                                           # existing donor even if stale
#
# Env overrides:
#   WARDEX_DONOR_APP=/path/to/Wardex.app    # explicit donor (bypasses venvstacks)
#   WARDEX_EXPORT_DIR=/path/to/_export    # override the venvstacks export tree
#                                       (release builds set this per macOS target)
#   WARDEX_NEXT_OUT=/path/to/output_dir   # final stage location
#   PYTHON_BIN=/path/to/python3         # python used for venvstacks driver
#                                       (default: PATH lookup of python3)
#   CARGO=/path/to/cargo                # default: PATH lookup, then ~/.cargo/bin
#   WARDEX_APP_DEPLOYMENT_TARGET=15.0     # macOS min version of the app
#   WARDEX_WITH_CUSTOM_KERNEL=1           # same as --with-custom-kernel
#   WARDEX_CUSTOM_KERNEL_DEPLOYMENT_TARGET=15.0
#                                       # macOS min version for custom kernels
#   WARDEX_SIGN_IDENTITY="Developer ID Application: …"
#                                       # sign for distribution (hardened runtime
#                                       # + timestamp). Default: ad-hoc. Release
#                                       # DMGs come from scripts/make_dmg.sh.

set -euo pipefail

SHELL_REBUILD=0
SKIP_EMBEDDED_SIGN=0
case "$(echo "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    shell)
        SHELL_REBUILD=1
        shift
        ;;
    shell-fast)
        SHELL_REBUILD=1
        SKIP_EMBEDDED_SIGN=1
        shift
        ;;
esac

CONFIG=release
if [ $# -gt 0 ]; then
    case "$(echo "$1" | tr '[:upper:]' '[:lower:]')" in
        debug)   CONFIG=debug; shift ;;
        release) CONFIG=release; shift ;;
        --*) ;;
        *)
            echo "error: unknown configuration '$1' (expected shell|shell-fast|debug|release)" >&2
            exit 2
            ;;
    esac
fi

BARE=0
WITH_CUSTOM_KERNEL="${WARDEX_WITH_CUSTOM_KERNEL:-0}"
REBUILD_DONOR=auto    # auto | force | never
for arg in "$@"; do
    case "$arg" in
        --bare) BARE=1 ;;
        --with-custom-kernel) WITH_CUSTOM_KERNEL=1 ;;
        --rebuild-donor) REBUILD_DONOR=force ;;
        --no-rebuild-donor) REBUILD_DONOR=never ;;
        *) echo "error: unknown flag '$arg'" >&2; exit 2 ;;
    esac
done
case "$(echo "$WITH_CUSTOM_KERNEL" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) WITH_CUSTOM_KERNEL=1 ;;
    *) WITH_CUSTOM_KERNEL=0 ;;
esac
if [ "$SHELL_REBUILD" -eq 1 ] && [ "$REBUILD_DONOR" = "force" ]; then
    echo "error: shell cannot be combined with --rebuild-donor; use release --rebuild-donor." >&2
    exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$PROJECT_DIR/../.." && pwd)"
PACKAGING_DIR="$REPO_ROOT/packaging"
# Every native package setup.py builds; keep in sync with its ext_modules.
CUSTOM_KERNEL_NAMES=(attention lowbit oqh quant_matmul sparse_index)
CUSTOM_KERNEL_DIRS=()
for _kernel in "${CUSTOM_KERNEL_NAMES[@]}"; do
    CUSTOM_KERNEL_DIRS+=("$REPO_ROOT/wardex/custom_kernels/$_kernel")
done
CUSTOM_KERNEL_ABI_CHECKER="$SCRIPT_DIR/check_custom_kernel_python_abi.py"
# WARDEX_EXPORT_DIR overrides the venvstacks export tree we copy Python
# layers from. Release builds use this to point at a per-target export
# copy with platform-specific mlx-metal wheels swapped in.
LOCAL_EXPORT="${WARDEX_EXPORT_DIR:-$PACKAGING_DIR/_export}"

# WARDEX_DONOR_APP is "explicit" only when the user set it; the default
# (/Applications/Wardex.app) is treated as a fallback, not an override.
WARDEX_DONOR_APP_SET="${WARDEX_DONOR_APP+1}"
WARDEX_DONOR_APP="${WARDEX_DONOR_APP:-/Applications/Wardex.app}"
OUTPUT_DIR="${WARDEX_NEXT_OUT:-$PROJECT_DIR/build/Stage}"
BUILD_DIR="$PROJECT_DIR/build"

LIGHT_BLUE="\033[1;34m"
GREEN="\033[1;32m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
RESET="\033[0m"

log()  { printf "${LIGHT_BLUE}[build.sh]${RESET} %s\n" "$*"; }
ok()   { printf "${GREEN}[build.sh]${RESET} %s\n" "$*"; }
warn() { printf "${YELLOW}[build.sh]${RESET} %s\n" "$*"; }
die()  { printf "${RED}[build.sh ERROR]${RESET} %s\n" "$*" >&2; exit 1; }

SIGN_IDENTITY="${WARDEX_SIGN_IDENTITY:--}"
PYTHON_ENTITLEMENTS="$PROJECT_DIR/macos/Python.entitlements"
SIGN_ARGS=(--force --sign "$SIGN_IDENTITY")
if [ "$SIGN_IDENTITY" != "-" ]; then
    # Notarization needs the hardened runtime and a secure timestamp.
    SIGN_ARGS+=(--options runtime --timestamp)
fi

_codesign() {
    # codesign reports every replaced signature on stderr; show its output
    # only when it fails.
    local out
    out="$(codesign "${SIGN_ARGS[@]}" "$@" 2>&1)" \
        || { printf '%s\n' "$out" >&2; die "codesign failed for: ${*: -1}"; }
}

_sign_embedded_mach_o_files() {
    local root="$1"
    local count=0
    local type
    local libraries
    libraries="$(mktemp)"

    while IFS= read -r -d '' path; do
        type="$(file -b "$path" 2>/dev/null || true)"
        [[ "$type" == *"Mach-O"* ]] || continue
        count=$((count + 1))
        if [[ "$type" == *"executable"* ]]; then
            _codesign --entitlements "$PYTHON_ENTITLEMENTS" "$path"
        else
            printf '%s\0' "$path" >> "$libraries"
        fi
    done < <(
        find "$root" \
            \( -path "*/.dSYM/*" -o -path "*/__pycache__/*" \) -prune -o \
            -type f \( \
                -name "*.so" -o \
                -name "*.dylib" -o \
                -name "*.bundle" -o \
                -perm -100 -o \
                -perm -010 -o \
                -perm -001 \
            \) -print0
    )

    # Libraries do not depend on each other's signatures, so sign them in
    # parallel: a secure timestamp costs a network round trip per file.
    if [ -s "$libraries" ]; then
        xargs -0 -n 10 -P 6 codesign "${SIGN_ARGS[@]}" < "$libraries" \
            > "$libraries.log" 2>&1 \
            || { grep -v 'replacing existing signature' "$libraries.log" >&2; \
                 die "codesign failed for an embedded library; see output above."; }
    fi
    rm -f "$libraries" "$libraries.log"
    ok "  + signed $count embedded Mach-O files"
}

_app_python_layers_path() {
    local app="$1"
    for candidate in \
        "$app/Contents/Resources/Python" \
        "$app/Contents/Python" \
        "$app/Contents/Frameworks"
    do
        if [ -d "$candidate/cpython-3.11" ] && [ -d "$candidate/framework-mlx-base" ]; then
            printf "%s\n" "$candidate"
            return 0
        fi
    done
    return 1
}

_require_metal_compiler() {
    # The kernels' shaders are compiled with Apple's Metal compiler, which
    # Xcode 26 and later download separately. Check before anything else
    # happens: the kernel build starts by deleting the kernels already in
    # the source tree, and without the compiler they cannot be made again.
    xcrun -sdk macosx metal --version >/dev/null 2>&1 \
        || die "the Metal compiler is not installed, so the native custom kernels cannot be built. Install it with 'xcodebuild -downloadComponent MetalToolchain', or build without --with-custom-kernel. Nothing was changed."
}

if [ "$WITH_CUSTOM_KERNEL" = "1" ] && [ "$BARE" -eq 0 ]; then
    _require_metal_compiler
fi

if [ "$SHELL_REBUILD" -eq 1 ] && [ "$BARE" -eq 0 ] && [ ! -d "$LOCAL_EXPORT" ]; then
    die "A shell-only rebuild requires existing venvstacks export at $LOCAL_EXPORT. Run build.sh release first."
fi

# --- Resolve donor: pick a layer source and (re)build via venvstacks if stale

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"

# Returns 0 if the local _export/ exists and its stored fingerprint matches
# the current pyproject/venvstacks/lockfile state.
_local_export_fresh() {
    [ -d "$LOCAL_EXPORT" ] || return 1
    [ -f "$LOCAL_EXPORT/.fingerprint" ] || return 1
    [ -n "$PYTHON_BIN" ] || return 1
    local current
    current="$("$PYTHON_BIN" "$PACKAGING_DIR/build.py" --print-fingerprint 2>/dev/null || true)"
    [ -n "$current" ] || return 1
    [ "$(cat "$LOCAL_EXPORT/.fingerprint")" = "$current" ]
}

_rebuild_venvstacks_export() {
    [ -n "$PYTHON_BIN" ] || die "python3 not found — install Python 3.11+ on PATH or set PYTHON_BIN."
    log "Rebuilding venvstacks export (this may take 5–10 minutes)…"
    "$PYTHON_BIN" "$PACKAGING_DIR/build.py" --venvstacks-only \
        || die "venvstacks rebuild failed; see output above."
    [ -d "$LOCAL_EXPORT" ] || die "venvstacks rebuild reported success but $LOCAL_EXPORT is missing."
    ok "Venvstacks export ready at $LOCAL_EXPORT"
}

_custom_kernel_deployment_target() {
    printf "%s\n" "${WARDEX_CUSTOM_KERNEL_DEPLOYMENT_TARGET:-${MACOSX_DEPLOYMENT_TARGET:-15.0}}"
}

_custom_kernel_pythonpath() {
    [ -n "${DONOR_LAYERS:-}" ] || die "custom kernel build requires resolved donor layers."
    local mlx_site="$DONOR_LAYERS/framework-mlx-base/lib/python3.11/site-packages"
    [ -d "$mlx_site" ] || die "donor missing framework MLX site-packages: $mlx_site"
    if [ -n "${PYTHONPATH:-}" ]; then
        printf "%s:%s\n" "$mlx_site" "$PYTHONPATH"
    else
        printf "%s\n" "$mlx_site"
    fi
}

_custom_kernel_donor_python() {
    [ -n "${DONOR_LAYERS:-}" ] || die "custom kernel build requires resolved donor layers."
    local donor_python="$DONOR_LAYERS/cpython-3.11/bin/python3"
    [ -x "$donor_python" ] \
        || die "donor missing executable bundled Python: $donor_python"
    printf "%s\n" "$donor_python"
}

_validate_custom_kernel_python_abi() {
    # The build-time ABI probe below runs under PYTHON_BIN. That can be a
    # different CPython than the donor app's embedded interpreter, which
    # would let a cpython-313 _ext pass the probe before it is bundled into a
    # cpython-311 app. Compare the actual interpreters before compiling.
    local donor_python
    donor_python="$(_custom_kernel_donor_python)"
    [ -f "$CUSTOM_KERNEL_ABI_CHECKER" ] \
        || die "custom kernel Python ABI checker missing: $CUSTOM_KERNEL_ABI_CHECKER"
    "$PYTHON_BIN" "$CUSTOM_KERNEL_ABI_CHECKER" \
        --build-python "$PYTHON_BIN" \
        --donor-python "$donor_python" \
        || die "custom kernel build Python ABI must match the donor app; see output above."
}

_validate_packaged_custom_kernel_extensions() {
    # Check the files actually copied into the staged app as well. This
    # catches stale _ext files that a source-tree build did not replace.
    local donor_python="$1"
    local packaged_kernels="$2"
    "$PYTHON_BIN" "$CUSTOM_KERNEL_ABI_CHECKER" \
        --donor-python "$donor_python" \
        --extension-directory "$packaged_kernels" \
        || die "staged custom kernel extension suffixes do not match the donor app; see output above."
}

_clean_custom_kernel_build_artifacts() {
    local dir
    # Glob every package dir so binaries left in renamed packages go too.
    for dir in "$REPO_ROOT"/wardex/custom_kernels/*/; do
        [ -d "$dir" ] || continue
        find "$dir" -maxdepth 1 -type f \( \
            -name "*.so" -o \
            -name "*.dylib" -o \
            -name "*.metallib" \
        \) -delete
    done

    if [ -d "$REPO_ROOT/build" ]; then
        find "$REPO_ROOT/build" \
            -type d \
            -name "wardex.custom_kernels.*._ext" \
            -prune \
            -exec rm -rf {} +

        # mlx's CMakeBuild --inplace copies each build-lib package dir into the
        # source tree, so stale build_py copies of *.py there overwrite sources.
        for dir in "$REPO_ROOT"/build/lib*/wardex/custom_kernels; do
            [ -d "$dir" ] || continue
            rm -rf "$dir"
        done
    fi
}

_sdk_supports_nax() {
    local sdk_version
    sdk_version="$(xcrun -sdk macosx --show-sdk-version 2>/dev/null)" || return 1
    [ "$(printf '%s\n26.2\n' "$sdk_version" | sort -V | head -1)" = "26.2" ]
}

_custom_kernel_minos() {
    otool -l "$1" 2>/dev/null | awk '
        /LC_BUILD_VERSION/ { in_build = 1 }
        in_build && /minos/ { print $2; exit }
    '
}

_validate_custom_kernel_deployment_target() {
    local expected="$1"
    local path
    local minos

    command -v otool >/dev/null 2>&1 || return 0

    local dir
    for dir in "${CUSTOM_KERNEL_DIRS[@]}"; do
        for path in "$dir"/_ext*.so "$dir"/lib*.dylib; do
            [ -e "$path" ] || continue
            minos="$(_custom_kernel_minos "$path")"
            [ -n "$minos" ] || die "could not read deployment target from $path."
            [ "$minos" = "$expected" ] \
                || die "custom kernel $path has macOS min $minos, expected $expected."
        done
    done
}

_check_custom_kernel_nanobind() {
    # setup.py build_ext runs without pip build isolation, so the pyproject
    # [build-system] nanobind pin is NOT enforced here — the kernels are
    # built with whatever nanobind $PYTHON_BIN resolves. A version that does
    # not match the one the bundled mlx wheel was built with isolates the
    # nanobind NB_DOMAIN: the extensions import and list symbols normally
    # but reject every mlx array at call time (issue #2139).
    local custom_kernel_pythonpath="$1"
    local expected actual
    expected="$(sed -n 's/^[[:space:]]*"nanobind==\([0-9][0-9.]*\)".*/\1/p' \
        "$REPO_ROOT/pyproject.toml" | head -1)"
    [ -n "$expected" ] || die "could not read the nanobind pin from pyproject.toml [build-system]."
    actual="$(PYTHONPATH="$custom_kernel_pythonpath" "$PYTHON_BIN" -c \
        'import nanobind; print(nanobind.__version__)' 2>/dev/null)" \
        || die "nanobind is not importable by $PYTHON_BIN — run: $PYTHON_BIN -m pip install nanobind==$expected"
    [ "$actual" = "$expected" ] \
        || die "nanobind $actual does not match the pyproject build pin $expected; the kernels would reject every mlx array at runtime (issue #2139). Run: $PYTHON_BIN -m pip install nanobind==$expected"
}

_check_custom_kernel_abi() {
    # Import each freshly built extension against the donor (bundled) mlx and
    # exercise the array type caster once. A metallib existence check cannot
    # catch a nanobind ABI mismatch — only an actual call does.
    local custom_kernel_pythonpath="$1"
    log "Verifying custom kernel ABI against the bundled MLX…"
    (
        cd "$REPO_ROOT"
        PYTHONPATH="$custom_kernel_pythonpath" "$PYTHON_BIN" - "${CUSTOM_KERNEL_NAMES[@]}" <<'PYEOF'
import importlib.util
import pathlib
import sys

import mlx.core as mx

failures = []
for name in sys.argv[1:]:
    ext_dir = pathlib.Path("wardex/custom_kernels") / name
    so = next(ext_dir.glob("_ext.*.so"), None)
    if so is None:
        failures.append(f"{name}: _ext extension missing")
        continue
    # Extension modules must load under their compiled name (PyInit__ext);
    # CPython keys the extension cache by (name, path), so loading several
    # different .so files as "_ext" is fine.
    spec = importlib.util.spec_from_file_location("_ext", so)
    ext = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(ext)
    except Exception as exc:
        failures.append(f"{name}: import failed: {exc}")
        continue
    probe = getattr(ext, "abi_probe", None)
    if probe is None:
        failures.append(f"{name}: abi_probe symbol missing (stale build?)")
        continue
    try:
        probe(mx.zeros((1,)))
    except TypeError as exc:
        failures.append(f"{name}: mlx array rejected (nanobind ABI mismatch): {exc}")
for failure in failures:
    print(failure, file=sys.stderr)
sys.exit(1 if failures else 0)
PYEOF
    ) || die "custom kernel ABI check failed — the built extensions reject mlx arrays (issue #2139); see output above."
}

_build_custom_kernels() {
    [ -n "$PYTHON_BIN" ] || die "python3 not found — install Python 3.11+ on PATH or set PYTHON_BIN."
    local deployment_target
    local cmake_args
    local custom_kernel_pythonpath
    deployment_target="$(_custom_kernel_deployment_target)"
    cmake_args="${CMAKE_ARGS:-}"
    custom_kernel_pythonpath="$(_custom_kernel_pythonpath)"

    _require_metal_compiler
    _validate_custom_kernel_python_abi
    _check_custom_kernel_nanobind "$custom_kernel_pythonpath"
    log "Building optional native custom kernels (macOS deployment target $deployment_target)…"
    _clean_custom_kernel_build_artifacts
    (
        cd "$REPO_ROOT"
        export PYTHONPATH="$custom_kernel_pythonpath"
        export WARDEX_CUSTOM_KERNEL_DEPLOYMENT_TARGET="$deployment_target"
        export MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-$deployment_target}"
        if [[ "$cmake_args" != *"CMAKE_OSX_DEPLOYMENT_TARGET"* ]]; then
            export CMAKE_ARGS="${cmake_args:+$cmake_args }-DCMAKE_OSX_DEPLOYMENT_TARGET=$deployment_target"
        fi
        "$PYTHON_BIN" setup.py build_ext --inplace --force --with-custom-kernel
    ) || die "custom kernel build failed; see output above."
    for kernel in "${CUSTOM_KERNEL_NAMES[@]}"; do
        [ -f "$REPO_ROOT/wardex/custom_kernels/$kernel/wardex_${kernel}_kernels.metallib" ] \
            || die "custom kernel build finished but the $kernel metallib is missing."
    done
    # The NAX (M5 tensor unit) metallib is SDK-gated in cmake, not
    # deployment-gated: any build on SDK 26.2+ must produce it. A silent
    # omission would ship DMGs whose M5 qmm quietly falls back to the
    # classic kernels (same failure shape as issue #2137).
    if _sdk_supports_nax; then
        [ -f "$REPO_ROOT/wardex/custom_kernels/quant_matmul/wardex_quant_matmul_kernels_nax.metallib" ] \
            || die "custom kernel build finished but the quant_matmul NAX metallib is missing despite SDK $(xcrun -sdk macosx --show-sdk-version) supporting it; see the cmake output."
    else
        warn "macOS SDK < 26.2: building without the quant_matmul NAX metallib; M5 GPUs will use the classic kernels."
    fi
    _validate_custom_kernel_deployment_target "$deployment_target"
    _check_custom_kernel_abi "$custom_kernel_pythonpath"
    ok "  + custom kernels ($deployment_target)"
}

resolve_donor_layers() {
    # Shell-only rebuild mode reuses an already-built venvstacks export.
    # It intentionally refuses to rebuild or fall back to /Applications.
    if [ "$SHELL_REBUILD" -eq 1 ]; then
        if [ ! -d "$LOCAL_EXPORT" ]; then
            die "A shell-only rebuild requires existing venvstacks export at $LOCAL_EXPORT. Run build.sh release first."
        fi
        DONOR_LAYERS="$LOCAL_EXPORT"
        DONOR_SOURCE="$LOCAL_EXPORT (shell rebuild, no venvstacks rebuild)"
        _local_export_fresh \
            || warn "Local export fingerprint mismatch; using stale layers (shell rebuild)."
        return
    fi

    # Explicit WARDEX_DONOR_APP override → use it, skip rebuild logic entirely.
    if [ -n "$WARDEX_DONOR_APP_SET" ]; then
        [ -d "$WARDEX_DONOR_APP" ] || die "WARDEX_DONOR_APP set but not found: $WARDEX_DONOR_APP"
        DONOR_LAYERS="$(_app_python_layers_path "$WARDEX_DONOR_APP")" \
            || die "WARDEX_DONOR_APP missing bundled Python layers: $WARDEX_DONOR_APP"
        DONOR_SOURCE="WARDEX_DONOR_APP=$WARDEX_DONOR_APP"
        return
    fi

    case "$REBUILD_DONOR" in
        force)
            _rebuild_venvstacks_export
            DONOR_LAYERS="$LOCAL_EXPORT"
            DONOR_SOURCE="$LOCAL_EXPORT (forced rebuild)"
            ;;
        never)
            if [ -d "$LOCAL_EXPORT" ]; then
                DONOR_LAYERS="$LOCAL_EXPORT"
                DONOR_SOURCE="$LOCAL_EXPORT (no rebuild)"
                _local_export_fresh \
                    || warn "Local export fingerprint mismatch; using stale layers (--no-rebuild-donor)."
            elif [ -d "$WARDEX_DONOR_APP" ]; then
                DONOR_LAYERS="$(_app_python_layers_path "$WARDEX_DONOR_APP")" \
                    || die "Fallback donor missing bundled Python layers: $WARDEX_DONOR_APP"
                DONOR_SOURCE="$WARDEX_DONOR_APP (fallback, --no-rebuild-donor)"
            else
                die "No donor available: $LOCAL_EXPORT and $WARDEX_DONOR_APP both missing, --no-rebuild-donor prevents rebuild."
            fi
            ;;
        auto)
            if _local_export_fresh; then
                DONOR_LAYERS="$LOCAL_EXPORT"
                DONOR_SOURCE="$LOCAL_EXPORT (cached, fingerprint match)"
            else
                if [ -d "$LOCAL_EXPORT" ]; then
                    log "Local export is stale (fingerprint mismatch) — rebuilding."
                else
                    log "Local export missing — building."
                fi
                _rebuild_venvstacks_export
                DONOR_LAYERS="$LOCAL_EXPORT"
                DONOR_SOURCE="$LOCAL_EXPORT (rebuilt)"
            fi
            ;;
    esac
}

# --- Derive bundle version from wardex/_version.py --------------------------
#
# wardex/_version.py is the canonical source — pyproject.toml reads it via
# `[tool.setuptools.dynamic] version = {attr = ...}`. Mirror that into the
# bundle so CFBundleShortVersionString tracks the Python package without a
# second hand-maintained string. The shell's own Cargo.toml and
# tauri.conf.json carry the same number; a mismatch stops the build.
#
# CFBundleVersion uses `git rev-list --count HEAD` so each commit gives a
# monotonically-increasing build number.

VERSION_FILE="$REPO_ROOT/wardex/_version.py"
[ -f "$VERSION_FILE" ] || die "missing $VERSION_FILE — cannot derive bundle version"
APP_VERSION=$(grep -oE '__version__[[:space:]]*=[[:space:]]*"[^"]+"' "$VERSION_FILE" | \
              sed -E 's/.*"([^"]+)".*/\1/')
[ -n "$APP_VERSION" ] || die "could not parse __version__ from $VERSION_FILE"
BUILD_NUMBER=$(git -C "$REPO_ROOT" rev-list --count HEAD 2>/dev/null || echo 1)
log "Bundle version: $APP_VERSION (build $BUILD_NUMBER) — from wardex/_version.py"

# --- cargo ----------------------------------------------------------------

CARGO="${CARGO:-$(command -v cargo || true)}"
if [ -z "$CARGO" ] && [ -x "$HOME/.cargo/bin/cargo" ]; then
    CARGO="$HOME/.cargo/bin/cargo"
fi
[ -n "$CARGO" ] || die "cargo not found — install Rust (https://rustup.rs) or set CARGO."

SHELL_VERSION=$(sed -n 's/^version[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$PROJECT_DIR/Cargo.toml" | head -1)
# Cargo wants semver (1.0.0-rc1), Python wants PEP 440 (1.0.0rc1).
[ "${SHELL_VERSION//-/}" = "$APP_VERSION" ] \
    || die "apps/wardex-desktop/Cargo.toml says $SHELL_VERSION but wardex/_version.py says $APP_VERSION — make them match (tauri.conf.json too)."
grep -q "\"version\": \"$SHELL_VERSION\"" "$PROJECT_DIR/tauri.conf.json" \
    || die "apps/wardex-desktop/tauri.conf.json does not carry version $SHELL_VERSION."

APP_DEPLOYMENT_TARGET="${WARDEX_APP_DEPLOYMENT_TARGET:-15.0}"
log "Building the Wardex shell ($CONFIG, macOS $APP_DEPLOYMENT_TARGET+)…"
mkdir -p "$BUILD_DIR"
CARGO_FLAGS=(--manifest-path "$PROJECT_DIR/Cargo.toml" --locked)
if [ "$CONFIG" = "release" ]; then
    CARGO_FLAGS+=(--release)
fi
MACOSX_DEPLOYMENT_TARGET="$APP_DEPLOYMENT_TARGET" \
    "$CARGO" build "${CARGO_FLAGS[@]}" >"$BUILD_DIR/cargo.log" 2>&1 \
        || { tail -40 "$BUILD_DIR/cargo.log" >&2; die "cargo build failed; full log: $BUILD_DIR/cargo.log"; }

SHELL_BINARY="$PROJECT_DIR/target/$CONFIG/Wardex"
[ -x "$SHELL_BINARY" ] || die "Expected $SHELL_BINARY — check $BUILD_DIR/cargo.log."
ok "Built $SHELL_BINARY"

# --- Stage --------------------------------------------------------------

mkdir -p "$OUTPUT_DIR"
STAGED_APP="$OUTPUT_DIR/Wardex.app"

log "Staging bundle at $STAGED_APP"
rm -rf "$STAGED_APP"
mkdir -p "$STAGED_APP/Contents/MacOS" "$STAGED_APP/Contents/Resources"
cp "$SHELL_BINARY" "$STAGED_APP/Contents/MacOS/Wardex"
chmod 755 "$STAGED_APP/Contents/MacOS/Wardex"
printf 'APPL????' > "$STAGED_APP/Contents/PkgInfo"

INFO_PLIST="$STAGED_APP/Contents/Info.plist"
sed -e "s/@VERSION@/$APP_VERSION/g" \
    -e "s/@BUILD@/$BUILD_NUMBER/g" \
    -e "s/@MIN_MACOS@/$APP_DEPLOYMENT_TARGET/g" \
    "$PROJECT_DIR/macos/Info.plist" > "$INFO_PLIST"
plutil -lint "$INFO_PLIST" >/dev/null || die "the staged Info.plist is not valid."
cp "$REPO_ROOT/LICENSE" "$STAGED_APP/Contents/Resources/LICENSE"
ok "  + Wardex (shell) + Info.plist + LICENSE"

_compile_app_icon() {
    # Compile AppIcon.icon (the Icon Composer source) with actool. The result
    # is AppIcon.icns for older systems plus Assets.car for the layered icon
    # on macOS 26.
    local icon_bundle="$PROJECT_DIR/macos/AppIcon.icon"
    local actool=/Applications/Xcode.app/Contents/Developer/usr/bin/actool
    local resources="$STAGED_APP/Contents/Resources"
    [ -d "$icon_bundle" ] || die "missing $icon_bundle"
    if [ ! -x "$actool" ]; then
        warn "actool not found (Xcode missing); the bundle ships without an icon."
        return
    fi
    log "Compiling AppIcon.icon via actool…"
    local icon_tmp
    icon_tmp=$(mktemp -d)
    if "$actool" \
            "$icon_bundle" \
            --compile "$icon_tmp" \
            --app-icon AppIcon \
            --target-device mac \
            --minimum-deployment-target 26.0 \
            --platform macosx \
            --bundle-identifier app.wardex \
            --output-format human-readable-text \
            --output-partial-info-plist "$icon_tmp/icon.plist" \
            >/dev/null 2>&1 \
        && [ -f "$icon_tmp/AppIcon.icns" ] && [ -f "$icon_tmp/Assets.car" ]; then
        cp "$icon_tmp/AppIcon.icns" "$resources/AppIcon.icns"
        cp "$icon_tmp/Assets.car"   "$resources/Assets.car"
        ok "  + AppIcon.icns + Assets.car"
    else
        warn "actool could not compile AppIcon.icon; the bundle ships without an icon."
    fi
    rm -rf "$icon_tmp"
}
_compile_app_icon

if [ "$BARE" -eq 1 ]; then
    warn "--bare set: skipping Python embed. The server will fail to spawn."
    codesign --force --sign - "$STAGED_APP"
    ok "Bundle ready: $STAGED_APP"
    exit 0
fi

RESOURCES_DIR="$STAGED_APP/Contents/Resources"
PYTHON_DIR="$RESOURCES_DIR/Python"
mkdir -p "$PYTHON_DIR" "$RESOURCES_DIR"

# --- Embed Python layers --------------------------------------------------

resolve_donor_layers
log "Using donor: $DONOR_SOURCE"
[ -d "$DONOR_LAYERS/cpython-3.11" ] || die "Donor missing cpython-3.11 at $DONOR_LAYERS"
[ -d "$DONOR_LAYERS/framework-mlx-base" ] || die "Donor missing framework-mlx-base at $DONOR_LAYERS"

log "Copying cpython-3.11 from donor…"
ditto "$DONOR_LAYERS/cpython-3.11" "$PYTHON_DIR/cpython-3.11"
ok "  + cpython-3.11"

log "Copying framework-mlx-base from donor (~1 GB)…"
ditto "$DONOR_LAYERS/framework-mlx-base" "$PYTHON_DIR/framework-mlx-base"
ok "  + framework-mlx-base"

if [ -d "$DONOR_LAYERS/__venvstacks__" ]; then
    ditto "$DONOR_LAYERS/__venvstacks__" "$PYTHON_DIR/__venvstacks__"
    ok "  + __venvstacks__ metadata"
fi

# --- Embed wardex package ---------------------------------------------------

if [ "$WITH_CUSTOM_KERNEL" = "1" ]; then
    _build_custom_kernels
fi

log "Copying wardex package from source tree…"
rm -rf "$RESOURCES_DIR/wardex"
mkdir -p "$RESOURCES_DIR/wardex"
# rsync gives us per-tree exclude semantics that ditto lacks.
RSYNC_EXCLUDES=(
    --exclude='__pycache__'
    --exclude='*.pyc'
    --exclude='tests'
    --exclude='.git'
    --exclude='custom_kernels/*/csrc'
    --exclude='custom_kernels/include'
    # Tailwind CLI left over from before the web UI moved to apps/wardex-web.
    --exclude='admin/tailwindcss-*'
)
if [ "$WITH_CUSTOM_KERNEL" != "1" ]; then
    RSYNC_EXCLUDES+=(
        --exclude='custom_kernels/*/*.so'
        --exclude='custom_kernels/*/*.dylib'
        --exclude='custom_kernels/*/*.metallib'
    )
fi
rsync -a \
    "${RSYNC_EXCLUDES[@]}" \
    "$REPO_ROOT/wardex/" "$RESOURCES_DIR/wardex/"
ok "  + wardex package"

log "Copying wardex_web package from source tree…"
rm -rf "$RESOURCES_DIR/wardex_web"
mkdir -p "$RESOURCES_DIR/wardex_web"
rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    "$REPO_ROOT/apps/wardex-web/wardex_web/" "$RESOURCES_DIR/wardex_web/"
# The server runs headless without it, so a missing copy would not fail later.
[ -f "$RESOURCES_DIR/wardex_web/templates/dashboard.html" ] \
    || die "wardex_web templates are missing from the app bundle."
ok "  + wardex_web package"

if [ "$WITH_CUSTOM_KERNEL" = "1" ]; then
    _validate_packaged_custom_kernel_extensions \
        "$(_custom_kernel_donor_python)" "$RESOURCES_DIR/wardex/custom_kernels"
fi

log "Writing engine commit metadata..."
"$PYTHON_BIN" "$PACKAGING_DIR/build.py" --write-engine-commits "$RESOURCES_DIR/wardex" \
    || die "failed to write engine commit metadata."
ok "  + _engine_commits.json"

# --- Embed CLI wrapper ----------------------------------------------------

log "Writing app-bundle CLI wrapper..."
CLI_WRAPPER="$STAGED_APP/Contents/MacOS/wardex-cli"
cat > "$CLI_WRAPPER" <<'EOF'
#!/bin/sh
set -eu

REAL_PATH="$(realpath "$0")"
APP_ROOT="$(CDPATH= cd -- "$(dirname -- "$REAL_PATH")/.." && pwd)"
RESOURCES="$APP_ROOT/Resources"
PYROOT="$RESOURCES/Python"
CPYTHON="$PYROOT/cpython-3.11"
PYTHON="$CPYTHON/bin/python3"
MLX_SITE="$PYROOT/framework-mlx-base/lib/python3.11/site-packages"

export PYTHONHOME="$CPYTHON"
export PYTHONDONTWRITEBYTECODE=1
if [ -n "${PYTHONPATH:-}" ]; then
    export PYTHONPATH="$RESOURCES:$MLX_SITE:$PYTHONPATH"
else
    export PYTHONPATH="$RESOURCES:$MLX_SITE"
fi

exec "$PYTHON" -m wardex.cli "$@"
EOF
chmod 755 "$CLI_WRAPPER"
ok "  + wardex-cli"

# --- Embed cluster interpreter wrapper ------------------------------------
#
# wardex-cli above hardcodes `-m wardex.cli`, so it can never answer the
# `-c 'import wardex'` probe a peer coordinator runs, nor host the `-c` scripts
# the memory-ceiling and preflight probes execute. Ship a second wrapper that
# assembles the same environment and then forwards argv to the interpreter
# untouched — this is what ~/.wardex/bin/wardex-cluster-python points at, and what
# discover_remote_python_executable has always looked for (#2680).

log "Writing app-bundle cluster interpreter wrapper..."
CLUSTER_PYTHON_WRAPPER="$STAGED_APP/Contents/MacOS/wardex-cluster-python"
cat > "$CLUSTER_PYTHON_WRAPPER" <<'EOF'
#!/bin/sh
set -eu

REAL_PATH="$(realpath "$0")"
APP_ROOT="$(CDPATH= cd -- "$(dirname -- "$REAL_PATH")/.." && pwd)"
RESOURCES="$APP_ROOT/Resources"
PYROOT="$RESOURCES/Python"
CPYTHON="$PYROOT/cpython-3.11"
PYTHON="$CPYTHON/bin/python3"
MLX_SITE="$PYROOT/framework-mlx-base/lib/python3.11/site-packages"

export PYTHONHOME="$CPYTHON"
export PYTHONDONTWRITEBYTECODE=1
if [ -n "${PYTHONPATH:-}" ]; then
    export PYTHONPATH="$RESOURCES:$MLX_SITE:$PYTHONPATH"
else
    export PYTHONPATH="$RESOURCES:$MLX_SITE"
fi

exec "$PYTHON" "$@"
EOF
chmod 755 "$CLUSTER_PYTHON_WRAPPER"
ok "  + wardex-cluster-python"

# --- Sign -----------------------------------------------------------------
#
# The staged bundle must have a coherent app-bundle signature. Sign embedded
# native Python/MLX libraries and kernels first, then seal the outer app
# bundle so TCC can match Full Disk Access grants against the app identity
# instead of a bare linker signature. The default is an ad-hoc signature:
# enough to run on the machine that built it, not for distribution.

if [ "$SKIP_EMBEDDED_SIGN" -eq 1 ]; then
    warn "shell-fast set: skipping embedded native code signing."
else
    log "Signing embedded native code ($SIGN_IDENTITY)…"
    # Resources holds the Python layers and the custom kernels in wardex/.
    _sign_embedded_mach_o_files "$RESOURCES_DIR"
    _codesign "$CLI_WRAPPER"
    ok "  + signed wardex-cli wrapper"
    _codesign "$CLUSTER_PYTHON_WRAPPER"
    ok "  + signed wardex-cluster-python wrapper"
fi

log "Signing app bundle ($SIGN_IDENTITY)…"
_codesign "$STAGED_APP"

# Drop quarantine attributes so the bundle launches from anywhere.
xattr -dr com.apple.quarantine "$STAGED_APP" 2>/dev/null || true

# --- Done ----------------------------------------------------------------

ok "Done."
echo
echo "Bundle ready:"
echo "  $STAGED_APP"
echo
echo "To launch:"
echo "  open '$STAGED_APP'"
echo
echo "Server log will appear at:"
echo "  ~/Library/Application Support/Wardex/logs/server.log"
