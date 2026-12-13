"""Zero-dependency stdio MCP server exposing safe zwpy dev-workflow tools.

Registered in ~/.gemini/config/mcp_config.json as `zwpy_dev` and allowlisted via
`mcp(zwpy_dev/*)` in ~/.gemini/antigravity-cli/settings.json so sandboxed worktree
sessions can deploy previews, clone prod DBs, rebase onto main, inspect logs, and
clean up previews with zero sudo and zero permission prompts.

Intentionally NEVER exposes git push, merging into main, or production deploy.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from zwpy.devctl.manager import (
    DevCtlError,
    dev_cleanup,
    dev_clone_db,
    dev_list,
    dev_logs,
    dev_rebase_main,
    dev_up,
)
from zwpy.devctl.snapshot import SnapshotError

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "zwpy-dev", "version": "0.1.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "dev_up",
        "description": (
            "Deploy or update a branch preview on dev.zwpy.spenseranderson.com for a git worktree. "
            "Automatically uses the worktree's own ref.db or uv.lock/.venv if modified, otherwise "
            "reuses main's for fast startup. Clones prod user.db on first run (or when clone_db=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "worktree": {
                    "type": "string",
                    "description": "Absolute path to the git worktree directory.",
                },
                "name": {
                    "type": "string",
                    "description": "Optional friendly display name/label for the dev switcher.",
                },
                "clone_db": {
                    "type": "boolean",
                    "description": "Force a fresh clone of prod user.db into this preview (default false).",
                    "default": False,
                },
                "db_source": {
                    "type": "string",
                    "enum": ["live", "morning"],
                    "description": "Prod snapshot source when cloning user.db: 'live' or 'morning' (04:30 backup).",
                    "default": "live",
                },
            },
            "required": ["worktree"],
        },
    },
    {
        "name": "dev_clone_db",
        "description": (
            "Clone prod user.db into a dev backend ('main' or a branch preview) without sudo. "
            "Supports 'live' (current prod state) or 'morning' (today's 04:30 daily backup)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Backend slug ('main' or a preview slug). Omit if passing worktree.",
                },
                "worktree": {
                    "type": "string",
                    "description": "Absolute worktree path to identify the target preview backend.",
                },
                "source": {
                    "type": "string",
                    "enum": ["live", "morning"],
                    "description": "Snapshot source: 'live' or 'morning'.",
                    "default": "live",
                },
            },
        },
    },
    {
        "name": "dev_rebase_main",
        "description": (
            "Safely rebase a feature worktree branch onto local 'main'. "
            "Requires a clean working tree, aborts cleanly on merge conflicts, and never touches main or pushes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "worktree": {
                    "type": "string",
                    "description": "Absolute path to the feature git worktree.",
                },
            },
            "required": ["worktree"],
        },
    },
    {
        "name": "dev_cleanup",
        "description": (
            "Stop a branch preview server and remove it from the dev switcher (and temp DB files). "
            "The worktree itself stays intact and can be resumed anytime with dev_up."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Preview backend slug to clean up. Omit if passing worktree.",
                },
                "worktree": {
                    "type": "string",
                    "description": "Absolute path to the worktree whose preview should be cleaned up.",
                },
                "keep_data": {
                    "type": "boolean",
                    "description": "If true, preserve the preview's cloned user.db on disk.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "dev_list",
        "description": "List all registered dev backends ('main' + active previews) with status, git info, and DB info.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "dev_logs",
        "description": "Read the most recent uvicorn log lines for a dev backend.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Backend slug ('main' or preview slug).",
                },
                "worktree": {
                    "type": "string",
                    "description": "Worktree path to identify the backend.",
                },
                "lines": {
                    "type": "integer",
                    "description": "Number of tail lines to return (default 80).",
                    "default": 80,
                },
            },
        },
    },
]


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    """Execute an MCP tool by name and return (payload, is_error)."""
    args = arguments or {}
    try:
        if name == "dev_up":
            worktree = str(args.get("worktree") or "").strip()
            if not worktree:
                raise DevCtlError("'worktree' is required")
            res = dev_up(
                worktree,
                name=args.get("name"),
                clone_db=bool(args.get("clone_db", False)),
                db_source=str(args.get("db_source") or "live"),
                start=True,
            )
            return res, not bool(res.get("ok", True))

        if name == "dev_clone_db":
            res = dev_clone_db(
                target=args.get("target"),
                worktree=args.get("worktree"),
                source=str(args.get("source") or "live"),
                restart=True,
            )
            return res, not bool(res.get("ok", True))

        if name == "dev_rebase_main":
            worktree = str(args.get("worktree") or "").strip()
            if not worktree:
                raise DevCtlError("'worktree' is required")
            res = dev_rebase_main(worktree)
            return res, not bool(res.get("ok", True))

        if name == "dev_cleanup":
            res = dev_cleanup(
                target=args.get("target"),
                worktree=args.get("worktree"),
                remove_data=not bool(args.get("keep_data", False)),
            )
            return res, not bool(res.get("ok", True))

        if name == "dev_list":
            return dev_list(), False

        if name == "dev_logs":
            res = dev_logs(
                target=args.get("target"),
                worktree=args.get("worktree"),
                lines=int(args.get("lines") or 80),
            )
            return res, False

        return {"ok": False, "error": f"Unknown tool: {name}"}, True
    except (DevCtlError, SnapshotError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, True
    except Exception as exc:
        return {"ok": False, "error": f"Unexpected error: {exc}"}, True


def handle_rpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no response
    if msg_id is None:
        return None

    if method == "initialize":
        client_version = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        payload, is_error = call_tool(tool_name, arguments)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2, sort_keys=True)}],
                "isError": is_error,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    """Run the JSON-RPC MCP server loop over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_rpc_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


def main() -> int:
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
