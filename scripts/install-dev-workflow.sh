#!/usr/bin/env bash
# Install/update the multi-backend zwpy dev workflow on this host.
#
# Usage:
#   ./scripts/install-dev-workflow.sh            # user-level setup (no sudo): CLI, MCP, dev router service, AGY config
#   ./scripts/install-dev-workflow.sh --system   # also install one-time system unit zwpy-snapshot.socket (uses sudo)
#   ./scripts/install-dev-workflow.sh --system-only  # only install/enable zwpy-snapshot.socket (uses sudo)

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MAIN_REPO="${ZWPY_DEV_MAIN_REPO:-/home/spenser/dev/zwpy}"
BIN_DIR="${HOME}/.local/bin"
USER_SYSTEMD_DIR="${HOME}/.config/systemd/user"
MCP_CONFIG="${HOME}/.gemini/config/mcp_config.json"
AGY_SETTINGS="${HOME}/.gemini/antigravity-cli/settings.json"

DO_USER=true
DO_SYSTEM=false

for arg in "$@"; do
    case "$arg" in
        --system)
            DO_SYSTEM=true
            ;;
        --system-only)
            DO_USER=false
            DO_SYSTEM=true
            ;;
        -h|--help)
            sed -n '2,8p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

if [[ "$DO_USER" == "true" ]]; then
    echo "==> Installing CLI & MCP wrappers into $BIN_DIR..."
    mkdir -p "$BIN_DIR"

    cat > "$BIN_DIR/zwpy-dev" <<EOF
#!/usr/bin/env bash
set -euo pipefail
exec "$MAIN_REPO/.venv/bin/python" -m zwpy.devctl.cli "\$@"
EOF
    chmod 755 "$BIN_DIR/zwpy-dev"

    cat > "$BIN_DIR/zwpy-dev-mcp" <<EOF
#!/usr/bin/env bash
set -euo pipefail
exec "$MAIN_REPO/.venv/bin/python" -m zwpy.devctl.mcp_server "\$@"
EOF
    chmod 755 "$BIN_DIR/zwpy-dev-mcp"

    echo "==> Installing user systemd unit zwpy-dev-router.service..."
    mkdir -p "$USER_SYSTEMD_DIR"
    cp "$REPO_DIR/deploy/zwpy-dev-router.service" "$USER_SYSTEMD_DIR/zwpy-dev-router.service"
    systemctl --user daemon-reload

    if systemctl --user is-active --quiet zwpy-dev.service 2>/dev/null; then
        echo "==> Stopping legacy single-backend zwpy-dev.service..."
        systemctl --user stop zwpy-dev.service
    fi
    if systemctl --user is-enabled --quiet zwpy-dev.service 2>/dev/null; then
        systemctl --user disable zwpy-dev.service
    fi

    systemctl --user enable --now zwpy-dev-router.service
    systemctl --user restart zwpy-dev-router.service

    echo "==> Configuring Antigravity MCP server & allowlist..."
    "$MAIN_REPO/.venv/bin/python" - "$MCP_CONFIG" "$AGY_SETTINGS" "$BIN_DIR/zwpy-dev-mcp" <<'PY'
import json
import sys
from pathlib import Path

mcp_path = Path(sys.argv[1])
settings_path = Path(sys.argv[2])
mcp_bin = sys.argv[3]

def load_json_or_empty(path: Path) -> dict:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    return json.loads(raw) if raw else {}

# 1. Register zwpy_dev in ~/.gemini/config/mcp_config.json
mcp_path.parent.mkdir(parents=True, exist_ok=True)
mcp_data = load_json_or_empty(mcp_path)
servers = mcp_data.setdefault("mcpServers", {})
servers["zwpy_dev"] = {
    "command": mcp_bin,
    "args": [],
}
mcp_path.write_text(json.dumps(mcp_data, indent=2) + "\n", encoding="utf-8")
print(f"Updated {mcp_path}")

# 2. Allow mcp(zwpy_dev/*) in ~/.gemini/antigravity-cli/settings.json
settings_path.parent.mkdir(parents=True, exist_ok=True)
settings = load_json_or_empty(settings_path)
perms = settings.setdefault("permissions", {})
allow = perms.setdefault("allow", [])
rule = "mcp(zwpy_dev/*)"
if rule not in allow:
    allow.append(rule)
settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
print(f"Updated {settings_path} (allow: {rule})")
PY

    echo "==> Checking router health on :8001..."
    for _ in $(seq 1 30); do
        if out="$(curl -sf http://127.0.0.1:8001/api/v1/health 2>/dev/null)"; then
            echo "OK: $out"
            break
        fi
        sleep 0.5
    done
fi

if [[ "$DO_SYSTEM" == "true" ]]; then
    echo "==> Installing system snapshot socket (zwpy-snapshot.socket)..."
    if [[ ! -f /opt/zwpy/zwpy/devctl/snapshotd.py ]]; then
        echo "NOTE: /opt/zwpy/zwpy/devctl/snapshotd.py not found yet." >&2
        echo "      Deploy app code to /opt/zwpy first (or re-run --system-only after prod deploy)." >&2
        exit 1
    fi
    sudo install -m 644 "$REPO_DIR/deploy/zwpy-snapshot.socket" /etc/systemd/system/zwpy-snapshot.socket
    sudo install -m 644 "$REPO_DIR/deploy/zwpy-snapshot@.service" /etc/systemd/system/zwpy-snapshot@.service
    sudo install -d -o zwpy -g spenser -m 750 /var/cache/zwpy-snapshots
    sudo systemctl daemon-reload
    sudo systemctl enable --now zwpy-snapshot.socket
    sudo systemctl restart zwpy-snapshot.socket
    sudo chmod 755 /run/zwpy-snapshot
    echo "==> Verifying zero-sudo snapshot socket..."
    "$MAIN_REPO/.venv/bin/python" - <<'PY'
from zwpy.devctl.snapshot import request_prod_snapshot
for src in ("live", "morning"):
    try:
        res = request_prod_snapshot(source=src)
        print(f"OK [{src}]: {res['path']} (snapshot_time={res.get('snapshot_time')})")
    except Exception as exc:
        print(f"WARN [{src}]: {exc}")
PY
fi

echo "Done."
