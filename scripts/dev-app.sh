#!/usr/bin/env bash
# Run the Wardex desktop app for debugging against an isolated data directory.
#
#   scripts/dev-app.sh [debug|stage] [--fresh]
#
#   debug  (default) Debug build of the shell from cargo. The app runs the
#          server with .venv/bin/python (WARDEX_PYTHON_OVERRIDE), so Python
#          edits only need "Force Restart" in the app, not a rebuild.
#   stage  apps/wardex-desktop/build/Stage/Wardex.app from `make app`, with the
#          bundled Python, exactly as users get it.
#   --fresh  wipe the dev data directory first.
#
# Environment:
#   WARDEX_DEV_BASE   data directory   (default: ~/.wardex-dev)
#   WARDEX_DEV_PORT   server port      (default: 8766)
#   WARDEX_DEV_KEY    API key          (default: wardex-dev-key)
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
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

BASE="${WARDEX_DEV_BASE:-$HOME/.wardex-dev}"
PORT="${WARDEX_DEV_PORT:-8766}"
KEY="${WARDEX_DEV_KEY:-wardex-dev-key}"
DESKTOP="$ROOT/apps/wardex-desktop"
PY="$ROOT/.venv/bin/python"

[ -x "$PY" ] || { echo "Missing $PY. Create it: uv venv --python 3.11 .venv && uv pip install --python .venv/bin/python -e . --group dev" >&2; exit 1; }

# One app at a time: the dev and a real copy share the app.wardex bundle id.
if pgrep -f "Wardex.app/Contents/MacOS/Wardex|target/debug/Wardex" >/dev/null; then
  echo "Quitting the running Wardex app…"
  pkill -f "Wardex.app/Contents/MacOS/Wardex|target/debug/Wardex" || true
  sleep 2
fi
lsof -ti "tcp:$PORT" -sTCP:LISTEN | xargs kill 2>/dev/null || true

if [ "$FRESH" = 1 ]; then rm -rf "$BASE"; fi
mkdir -p "$BASE/models"
# An existing settings.json skips the first-run setup page.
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
  CARGO="$(command -v cargo || true)"
  [ -n "$CARGO" ] || CARGO="$HOME/.cargo/bin/cargo"
  [ -x "$CARGO" ] || { echo "cargo not found. Install Rust: https://rustup.rs" >&2; exit 1; }
  echo "Building the debug shell…"
  "$CARGO" build --manifest-path "$DESKTOP/Cargo.toml" --locked
  APP="$DESKTOP/target/debug/Wardex"
  # A bare program, not an app bundle: it has no Dock icon of its own and
  # does not install the `wardex` command.
  WARDEX_BASE_PATH="$BASE" WARDEX_PYTHON_OVERRIDE="$PY" nohup "$APP" >/dev/null 2>&1 &
else
  APP="$DESKTOP/build/Stage/Wardex.app"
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
  Logs         ~/Library/Application Support/Wardex/logs/  (server.log, desktop.log)
  Window       click the Wardex icon in the menu bar → Open Wardex
  CLI          WARDEX_BASE_PATH=$BASE $ROOT/.venv/bin/wardex status
  Admin API    curl -H "Authorization: Bearer $KEY" http://127.0.0.1:$PORT/admin/api/gateway
  Quit         menu bar icon → Quit Wardex
EOF
