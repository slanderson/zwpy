#!/usr/bin/env bash
# Safely clone production user.db into the local dev workspace (one-way, WAL-safe).
#
# Usage:
#   ./scripts/clone-prod-db.sh                # snapshot prod -> dev/data/user.db and restart zwpy-dev.service
#   ./scripts/clone-prod-db.sh --no-restart   # snapshot prod -> dev/data/user.db without restarting dev server
#   ./scripts/clone-prod-db.sh --dest PATH    # snapshot prod -> PATH only (does not touch dev DB or service)
#
# Safety: Strictly read-only on /var/lib/zwpy/user.db (uses SQLite online backup API).
#         Never modifies production data.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROD_OPT_DIR="/opt/zwpy"
PROD_DATA_DIR="/var/lib/zwpy"
SNAPSHOT_HELPER="/usr/local/bin/zwpy-snapshot-prod"
DEV_DATA_DIR="$REPO_DIR/data"
TARGET_DB="$DEV_DATA_DIR/user.db"

NO_RESTART=false
CUSTOM_DEST=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-restart)
            NO_RESTART=true
            shift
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
            sed -n '2,10p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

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
