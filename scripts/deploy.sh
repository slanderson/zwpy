#!/usr/bin/env bash
# Deploy zwpy from the dev workspace to /opt/zwpy and restart zwpy.service.
#
# Usage:
#   ./scripts/deploy.sh               # run pytest, deploy app code, restart prod
#   ./scripts/deploy.sh --sync-ref    # also sync ref.db, ref_manifest.json, hanzi_json/ to /var/lib/zwpy
#   ./scripts/deploy.sh --skip-tests  # skip pytest before deploying
#
# Safety: NEVER copies or overwrites /var/lib/zwpy/user.db.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OPT_DIR="/opt/zwpy"
DATA_DIR="/var/lib/zwpy"

SYNC_REF=false
SKIP_TESTS=false

for arg in "$@"; do
    case "$arg" in
        --sync-ref) SYNC_REF=true ;;
        --skip-tests) SKIP_TESTS=true ;;
        -h|--help)
            sed -n '2,10p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

cd "$REPO_DIR"

if [[ "$SKIP_TESTS" == "false" ]]; then
    echo "==> Running pytest..."
    uv run pytest -q
fi

DEPLOY_HELPER="/usr/local/bin/zwpy-deploy-prod"
if [[ -x "$DEPLOY_HELPER" ]]; then
    if [[ "$SYNC_REF" == "true" ]]; then
        exec sudo -n "$DEPLOY_HELPER" --sync-ref
    else
        exec sudo -n "$DEPLOY_HELPER"
    fi
fi

echo "==> Syncing app code to $OPT_DIR..."
sudo rsync -av --delete \
    --exclude '.venv' \
    --exclude '.uv-cache' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    zwpy scripts pyproject.toml uv.lock README.md "$OPT_DIR/"

sudo chown -R zwpy:zwpy "$OPT_DIR"

echo "==> Syncing production Python environment..."
sudo -u zwpy env HOME="$OPT_DIR" UV_CACHE_DIR="$OPT_DIR/.uv-cache" \
    /usr/local/bin/uv sync --directory "$OPT_DIR" --frozen --no-dev --python 3.12

if [[ "$SYNC_REF" == "true" ]]; then
    echo "==> Syncing reference datasets to $DATA_DIR (never touches user.db)..."
    sudo mkdir -p "$DATA_DIR/hanzi_json" "$DATA_DIR/audio_cache"
    sudo rsync -av "$REPO_DIR/data/ref.db" "$REPO_DIR/data/ref_manifest.json" "$DATA_DIR/"
    sudo rsync -a --delete "$REPO_DIR/data/hanzi_json/" "$DATA_DIR/hanzi_json/"
    sudo chown -R zwpy:zwpy "$DATA_DIR"
    sudo chmod 750 "$DATA_DIR"
fi

echo "==> Restarting zwpy.service..."
sudo systemctl restart zwpy.service

echo "==> Waiting for health check..."
for _ in $(seq 1 20); do
    if out="$(curl -sf http://127.0.0.1:8000/api/v1/health 2>/dev/null)"; then
        echo "OK: $out"
        exit 0
    fi
    sleep 0.5
done

echo "ERROR: zwpy.service did not pass health check within 10s" >&2
sudo journalctl -u zwpy.service -n 30 --no-pager >&2
exit 1
