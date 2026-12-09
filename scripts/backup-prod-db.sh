#!/usr/bin/env bash
# WAL-safe daily backup of zwpy user.db with integrity check, 30-day local rotation,
# optional private Git repo push (and/or rclone remote), and restore verification.
#
# Usage:
#   ./scripts/backup-prod-db.sh                        # create backup, prune local, push off-site if configured
#   ./scripts/backup-prod-db.sh --verify-restore [GZ]  # verify latest (or specified) .db.gz restores cleanly
#
# Environment variables (defaults target production /opt/zwpy & /var/lib/zwpy):
#   ZWPY_APP_DIR            App directory containing .venv/ (default: script's parent repo dir)
#   ZWPY_DATA_DIR           Directory containing user.db & ref.db (default: /var/lib/zwpy)
#   ZWPY_BACKUP_DIR         Local backup directory (default: /var/backups/zwpy)
#   ZWPY_BACKUP_KEEP        Number of local daily .db.gz snapshots to retain (default: 30)
#   ZWPY_BACKUP_GIT_DIR     Optional local clone of private backup Git repo (e.g. /var/backups/zwpy/repo)
#   ZWPY_BACKUP_GIT_SSH_KEY Optional SSH deploy key for git push (e.g. /etc/zwpy/backup_deploy_key)
#   ZWPY_BACKUP_REMOTE      Optional rclone destination (e.g. r2:zwpy-backups)
#   ZWPY_RCLONE_CONFIG      Optional explicit rclone.conf path

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${ZWPY_APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DATA_DIR="${ZWPY_DATA_DIR:-/var/lib/zwpy}"
BACKUP_DIR="${ZWPY_BACKUP_DIR:-/var/backups/zwpy}"
KEEP="${ZWPY_BACKUP_KEEP:-30}"
GIT_DIR="${ZWPY_BACKUP_GIT_DIR:-}"
GIT_SSH_KEY="${ZWPY_BACKUP_GIT_SSH_KEY:-}"
REMOTE="${ZWPY_BACKUP_REMOTE:-}"
RCLONE_CONFIG="${ZWPY_RCLONE_CONFIG:-}"
PYTHON_BIN="$APP_DIR/.venv/bin/python"

VERIFY_MODE=false
VERIFY_FILE=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --verify-restore)
            VERIFY_MODE=true
            if [[ $# -ge 2 && "$2" != -* ]]; then
                VERIFY_FILE="$2"
                shift 2
            else
                shift
            fi
            ;;
        -h|--help)
            sed -n '2,18p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

TMP_DIR="$(mktemp -d /tmp/zwpy-backup-XXXXXX)"
cleanup() {
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT

if [[ "$VERIFY_MODE" == "true" ]]; then
    if [[ -z "$VERIFY_FILE" ]]; then
        VERIFY_FILE="$(ls -1t "$BACKUP_DIR"/user-*.db.gz 2>/dev/null | head -n 1 || true)"
    fi
    if [[ -z "$VERIFY_FILE" || ! -f "$VERIFY_FILE" ]]; then
        echo "ERROR: No backup .db.gz found to verify in $BACKUP_DIR" >&2
        exit 1
    fi
    RESTORED="$TMP_DIR/restored.db"
    echo "==> Decompressing $VERIFY_FILE..."
    gzip -dc "$VERIFY_FILE" > "$RESTORED"

    echo "==> Running SQLite PRAGMA integrity_check..."
    INTEGRITY="$(sqlite3 "$RESTORED" "PRAGMA integrity_check;")"
    if [[ "$INTEGRITY" != "ok" ]]; then
        echo "ERROR: Integrity check failed: $INTEGRITY" >&2
        exit 1
    fi

    echo "==> Verifying schema, ref.db orphan check, and row counts..."
    (
        cd "$APP_DIR"
        ZWPY_DATA_DIR="$DATA_DIR" "$PYTHON_BIN" - "$RESTORED" <<'PY'
import sys
from pathlib import Path
from zwpy.db import check_orphan_concepts, open_user_db

db_path = Path(sys.argv[1])
conn = open_user_db(db_path, attach_ref=True)
try:
    orphans = check_orphan_concepts(conn)
    if orphans:
        print(f"ERROR: Found {len(orphans)} orphan concept_keys: {orphans[:10]}", file=sys.stderr)
        raise SystemExit(1)
    events = conn.execute("SELECT COUNT(*) FROM exposure_events").fetchone()[0]
    states = conn.execute("SELECT COUNT(*) FROM concept_skill_state").fetchone()[0]
    cards = conn.execute("SELECT COUNT(*) FROM srs_cards").fetchone()[0]
    notes = conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0]
    print(f"OK: integrity=ok, orphans=0, events={events}, states={states}, cards={cards}, notes={notes}")
finally:
    conn.close()
PY
    )
    exit 0
fi

if [[ ! -f "$DATA_DIR/user.db" ]]; then
    echo "ERROR: user.db not found at $DATA_DIR/user.db" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
TMP_DB="$TMP_DIR/user-${STAMP}.db"
OUT_GZ="$BACKUP_DIR/user-${STAMP}.db.gz"

echo "==> Taking WAL-safe online snapshot of $DATA_DIR/user.db..."
(
    cd "$APP_DIR"
    ZWPY_DATA_DIR="$DATA_DIR" "$PYTHON_BIN" -m zwpy.cli backup --dest "$TMP_DB"
)

INTEGRITY="$(sqlite3 "$TMP_DB" "PRAGMA integrity_check;")"
if [[ "$INTEGRITY" != "ok" ]]; then
    echo "ERROR: Snapshot failed PRAGMA integrity_check: $INTEGRITY" >&2
    exit 1
fi

echo "==> Compressing verified snapshot to $OUT_GZ..."
gzip -n -c "$TMP_DB" > "${OUT_GZ}.tmp"
chmod 640 "${OUT_GZ}.tmp"
mv "${OUT_GZ}.tmp" "$OUT_GZ"

# Keep the $KEEP most recent local snapshots
mapfile -t ALL_BACKUPS < <(ls -1t "$BACKUP_DIR"/user-*.db.gz 2>/dev/null || true)
if (( ${#ALL_BACKUPS[@]} > KEEP )); then
    for old in "${ALL_BACKUPS[@]:KEEP}"; do
        rm -f "$old"
    done
    echo "==> Pruned $(( ${#ALL_BACKUPS[@]} - KEEP )) old local backup(s) (keeping latest $KEEP)."
fi

OFFSITE_DONE=false

if [[ -n "$GIT_DIR" ]]; then
    if [[ ! -d "$GIT_DIR/.git" ]]; then
        echo "ERROR: ZWPY_BACKUP_GIT_DIR ($GIT_DIR) is not a git repository." >&2
        exit 1
    fi
    echo "==> Updating private backup git repo at $GIT_DIR..."
    sqlite3 "$TMP_DB" .dump > "$GIT_DIR/user-latest.sql.tmp"
    mv "$GIT_DIR/user-latest.sql.tmp" "$GIT_DIR/user-latest.sql"

    # Only commit & push when the logical SQL dump actually changed
    if ! git -C "$GIT_DIR" diff --quiet -- user-latest.sql 2>/dev/null \
        || [[ -n "$(git -C "$GIT_DIR" ls-files --others --exclude-standard -- user-latest.sql)" ]]; then
        cp "$OUT_GZ" "$GIT_DIR/user-latest.db.gz"
        git -C "$GIT_DIR" add user-latest.sql user-latest.db.gz
        EVENT_COUNT="$(sqlite3 "$TMP_DB" "SELECT COUNT(*) FROM exposure_events;")"
        git -C "$GIT_DIR" -c user.name="zwpy-backup" -c user.email="zwpy-backup@localhost" \
            commit -m "Backup ${STAMP} (${EVENT_COUNT} events)"
        if [[ -n "$GIT_SSH_KEY" ]]; then
            GIT_SSH_COMMAND="ssh -i $GIT_SSH_KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=$BACKUP_DIR/known_hosts" \
                git -C "$GIT_DIR" push origin HEAD
        else
            git -C "$GIT_DIR" push origin HEAD
        fi
        echo "==> Pushed updated backup commit to git remote."
    else
        echo "==> No database changes since last git backup commit; skipping push."
    fi
    OFFSITE_DONE=true
fi

if [[ -n "$REMOTE" ]]; then
    if ! command -v rclone >/dev/null 2>&1; then
        echo "ERROR: ZWPY_BACKUP_REMOTE is set ($REMOTE), but rclone is not installed." >&2
        exit 1
    fi
    RCLONE_ARGS=(copy "$OUT_GZ" "${REMOTE%/}/")
    if [[ -n "$RCLONE_CONFIG" ]]; then
        RCLONE_ARGS=(--config "$RCLONE_CONFIG" "${RCLONE_ARGS[@]}")
    fi
    echo "==> Copying $(basename "$OUT_GZ") to $REMOTE..."
    rclone "${RCLONE_ARGS[@]}"
    echo "==> Off-site rclone upload complete."
    OFFSITE_DONE=true
fi

if [[ "$OFFSITE_DONE" == "false" ]]; then
    echo "==> Note: neither ZWPY_BACKUP_GIT_DIR nor ZWPY_BACKUP_REMOTE set; local backup only."
fi

echo "OK: backup complete ($OUT_GZ)."
