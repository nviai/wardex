#!/usr/bin/env bash
# Run the Wardex macOS app for debugging against an isolated data directory.
#
#   scripts/dev-app.sh [debug|stage] [--fresh]
#
#   debug  (default) Debug build from xcodebuild. The app runs the server with
#          .venv/bin/python (WARDEX_PYTHON_OVERRIDE), so Python edits only need
#          "Restart Server" in the app, not a rebuild.
#   stage  apps/wardex-mac/build/Stage/Wardex.app from `make app`, with the bundled
#          Python, exactly as users get it.
#   --fresh  wipe the dev data directory first.
#
# Environment:
#   WARDEX_DEV_BASE   data directory   (default: ~/.wardex-dev)
#   WARDEX_DEV_PORT   server port      (default: 8766)
#   WARDEX_DEV_KEY    API key          (default: wardex-dev-key)
#   WARDEX_DEV_DD     DerivedData path (default: apps/wardex-mac/build/DerivedData)
#
# Your real ~/.wardex is never touched.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODE="debug"
FRESH=0
for arg in "$@"; do
  case "$arg" in
    debug|stage) MODE="$arg" ;;
    --fresh) FRESH=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

BASE="${WARDEX_DEV_BASE:-$HOME/.wardex-dev}"
PORT="${WARDEX_DEV_PORT:-8766}"
KEY="${WARDEX_DEV_KEY:-wardex-dev-key}"
DD="${WARDEX_DEV_DD:-$ROOT/apps/wardex-mac/build/DerivedData}"
PY="$ROOT/.venv/bin/python"

[ -x "$PY" ] || { echo "Missing $PY. Create it: uv venv --python 3.11 .venv && uv pip install --python .venv/bin/python -e . --group dev" >&2; exit 1; }

# One app at a time: the dev and a real copy share the app.wardex bundle id.
if pgrep -f "Wardex.app/Contents/MacOS/Wardex" >/dev/null; then
  echo "Quitting the running Wardex app…"
  pkill -f "Wardex.app/Contents/MacOS/Wardex" || true
  sleep 2
fi
lsof -ti "tcp:$PORT" -sTCP:LISTEN | xargs kill 2>/dev/null || true

if [ "$FRESH" = 1 ]; then rm -rf "$BASE"; fi
mkdir -p "$BASE/models"
# An existing settings.json skips the first-run Welcome wizard.
if [ ! -f "$BASE/settings.json" ]; then
  WARDEX_BASE_PATH="$BASE" "$PY" - "$BASE" "$PORT" "$KEY" <<'EOF'
import sys
from pathlib import Path
from wardex.settings import GlobalSettings
base, port, key = sys.argv[1], int(sys.argv[2]), sys.argv[3]
s = GlobalSettings(base_path=Path(base))
s.server.port = port
s.model.model_dir = str(Path(base) / "models")
s.auth.api_key = key
s.save()
print(f"Created {base}/settings.json (port {port}, API key {key})")
EOF
fi

if [ "$MODE" = "debug" ]; then
  echo "Building Debug app (Swift only)…"
  xcodebuild -project "$ROOT/apps/wardex-mac/Wardex.xcodeproj" -scheme Wardex \
    -configuration Debug -derivedDataPath "$DD" build CODE_SIGNING_ALLOWED=NO \
    | grep -E "error:|BUILD (SUCCEEDED|FAILED)" || true
  APP="$DD/Build/Products/Debug/Wardex.app"
  [ -d "$APP" ] || { echo "Debug build failed" >&2; exit 1; }
  # Xcode does not compile Resources/AppIcon.icon for macOS targets, so the
  # Dock would show a blank icon. Same actool step as scripts/build.sh.
  RES="$ROOT/apps/wardex-mac/Resources"
  ICON_TMP="$(mktemp -d)"
  if xcrun actool "$RES/Assets.xcassets" "$RES/AppIcon.icon" --compile "$ICON_TMP" \
      --app-icon AppIcon --target-device mac --minimum-deployment-target 26.0 \
      --platform macosx --output-format human-readable-text \
      --output-partial-info-plist "$ICON_TMP/icon.plist" >/dev/null 2>&1; then
    cp "$ICON_TMP/AppIcon.icns" "$ICON_TMP/Assets.car" "$APP/Contents/Resources/"
    /usr/libexec/PlistBuddy -c "Delete :CFBundleIconName" "$APP/Contents/Info.plist" 2>/dev/null || true
    /usr/libexec/PlistBuddy -c "Add :CFBundleIconName string AppIcon" "$APP/Contents/Info.plist"
    /usr/libexec/PlistBuddy -c "Delete :CFBundleIconFile" "$APP/Contents/Info.plist" 2>/dev/null || true
    /usr/libexec/PlistBuddy -c "Add :CFBundleIconFile string AppIcon" "$APP/Contents/Info.plist"
    touch "$APP"
    /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2>/dev/null || true
  else
    echo "warning: actool failed; the Dock icon will be blank" >&2
  fi
  open -n --env "WARDEX_BASE_PATH=$BASE" --env "WARDEX_PYTHON_OVERRIDE=$PY" "$APP"
else
  APP="$ROOT/apps/wardex-mac/build/Stage/Wardex.app"
  [ -d "$APP" ] || { echo "No staged app. Run: make app" >&2; exit 1; }
  open -n --env "WARDEX_BASE_PATH=$BASE" "$APP"
fi

printf "Waiting for the server on port %s" "$PORT"
for _ in $(seq 1 90); do
  if curl -s -m 1 "http://127.0.0.1:$PORT/health" >/dev/null; then echo " ok"; break; fi
  printf "."; sleep 1
done

cat <<EOF

Wardex ($MODE) is running
  App          $APP
  Data         $BASE
  Server       http://127.0.0.1:$PORT   (API key: $KEY)
  Logs         $BASE/logs/server.log  ·  ~/Library/Application Support/Wardex/logs/
  CLI          WARDEX_BASE_PATH=$BASE $ROOT/.venv/bin/wardex status
  Admin API    curl -H "Authorization: Bearer $KEY" http://127.0.0.1:$PORT/admin/api/gateway
  Quit         pkill -f Wardex.app/Contents/MacOS/Wardex
EOF
