#!/usr/bin/env bash
# Safely clone production user.db into a dev backend (one-way, WAL-safe).
#
# Usage:
#   ./scripts/clone-prod-db.sh                     # clone live prod -> current backend (or main) & restart
#   ./scripts/clone-prod-db.sh --source morning    # clone today's 04:30 daily backup instead of live prod
#   ./scripts/clone-prod-db.sh --target SLUG       # target a specific dev backend slug (e.g. 'main' or preview)
#   ./scripts/clone-prod-db.sh --no-restart        # clone without restarting backend
#   ./scripts/clone-prod-db.sh --dest PATH         # write standalone read-only snapshot to PATH only
#
# Safety: Strictly read-only on /var/lib/zwpy/user.db. Never modifies production data.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MAIN_REPO="${ZWPY_DEV_MAIN_REPO:-/home/spenser/dev/zwpy}"
DEVCTL_BIN="${HOME}/.local/bin/zwpy-dev"
PROD_OPT_DIR="/opt/zwpy"
PROD_DATA_DIR="/var/lib/zwpy"
SNAPSHOT_HELPER="/usr/local/bin/zwpy-snapshot-prod"
DEV_DATA_DIR="$REPO_DIR/data"
TARGET_DB="$DEV_DATA_DIR/user.db"

NO_RESTART=false
CUSTOM_DEST=false
TARGET_SLUG=""
SOURCE="live"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-restart)
            NO_RESTART=true
            shift
            ;;
        --source)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --source requires 'live' or 'morning'" >&2
                exit 1
            fi
            SOURCE="$2"
            shift 2
            ;;
        --target)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --target requires a backend slug" >&2
                exit 1
            fi
            TARGET_SLUG="$2"
            shift 2
            ;;
        --dest)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --dest requires a file path" >&2
                exit 1
            fi
            TARGET_DB="$2"
            CUSTOM_DEST=true
            NO_RESTART=true
            shift 2
            ;;
        -h|--help)
            sed -n '2,11p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

# Standalone --dest snapshot via zero-sudo socket when available
if [[ "$CUSTOM_DEST" == "true" && -S "${ZWPY_SNAPSHOT_SOCK:-/run/zwpy-snapshot/sock}" && -x "$MAIN_REPO/.venv/bin/python" ]]; then
    "$MAIN_REPO/.venv/bin/python" - "$TARGET_DB" "$SOURCE" <<'PY'
import sys
from pathlib import Path
from zwpy.devctl.snapshot import install_snapshot_to_db

info = install_snapshot_to_db(Path(sys.argv[1]), source=sys.argv[2])
print(f"Done: production snapshot ({info['source']}) written to {info['dest']}.")
PY
    exit 0
fi

# Delegate to zwpy-dev when the multi-backend dev router workflow is installed
if [[ "$CUSTOM_DEST" == "false" && -x "$DEVCTL_BIN" ]]; then
    CMD=("$DEVCTL_BIN" clone-db --source "$SOURCE")
    if [[ -n "$TARGET_SLUG" ]]; then
        CMD+=(--target "$TARGET_SLUG")
    else
        CMD+=(--worktree "$REPO_DIR")
    fi
    if [[ "$NO_RESTART" == "true" ]]; then
        CMD+=(--no-restart)
    fi
    exec "${CMD[@]}"
fi

if [[ "$SOURCE" != "live" ]]; then
    echo "ERROR: --source $SOURCE requires zwpy-snapshot.socket (run ./scripts/install-dev-workflow.sh --system)." >&2
    exit 1
fi

SNAP_PATH=""
NEEDS_SUDO_CLEANUP=false
cleanup() {
    if [[ "$NEEDS_SUDO_CLEANUP" == "true" && -n "$SNAP_PATH" ]]; then
        sudo rm -f "$SNAP_PATH" "${SNAP_PATH}-wal" "${SNAP_PATH}-shm" 2>/dev/null || true
    fi
}
trap cleanup EXIT

echo "==> Taking WAL-safe online snapshot of $PROD_DATA_DIR/user.db..."
if [[ -x "$SNAPSHOT_HELPER" ]]; then
    SNAP_PATH="$(sudo -n "$SNAPSHOT_HELPER")"
else
    if ! sudo test -f "$PROD_DATA_DIR/user.db"; then
        echo "ERROR: Production DB not found at $PROD_DATA_DIR/user.db" >&2
        exit 1
    fi
    SNAP_PATH="/tmp/zwpy_prod_clone_$$.db"
    NEEDS_SUDO_CLEANUP=true
    sudo -u zwpy env ZWPY_DATA_DIR="$PROD_DATA_DIR" \
        "$PROD_OPT_DIR/.venv/bin/python" -m zwpy.cli backup --dest "$SNAP_PATH"
fi

if [[ ! -r "$SNAP_PATH" ]]; then
    echo "ERROR: Snapshot file not readable at $SNAP_PATH" >&2
    exit 1
fi

DEV_WAS_ACTIVE=false
if [[ "$NO_RESTART" == "false" ]] && systemctl --user is-active --quiet zwpy-dev.service 2>/dev/null; then
    DEV_WAS_ACTIVE=true
    echo "==> Stopping zwpy-dev.service..."
    systemctl --user stop zwpy-dev.service
fi

echo "==> Installing snapshot into $TARGET_DB..."
mkdir -p "$(dirname "$TARGET_DB")"
rm -f "${TARGET_DB}-wal" "${TARGET_DB}-shm"
cp "$SNAP_PATH" "$TARGET_DB"
chmod 640 "$TARGET_DB"

if [[ "$NO_RESTART" == "false" && "$DEV_WAS_ACTIVE" == "true" ]]; then
    echo "==> Restarting zwpy-dev.service..."
    systemctl --user start zwpy-dev.service
    for _ in $(seq 1 20); do
        if out="$(curl -sf http://127.0.0.1:8001/api/v1/health 2>/dev/null)"; then
            echo "OK: $out"
            exit 0
        fi
        sleep 0.5
    done
    echo "WARNING: zwpy-dev.service restarted, but health check on :8001 timed out" >&2
    exit 1
fi

if [[ "$CUSTOM_DEST" == "true" ]]; then
    echo "Done: production snapshot written to $TARGET_DB."
else
    echo "Done: dev user.db updated from production snapshot."
fi
