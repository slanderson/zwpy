"""CLI for managing multi-backend zwpy dev previews (`zwpy-dev`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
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
from zwpy.devctl.paths import get_router_port
from zwpy.devctl.snapshot import VALID_SNAPSHOT_SOURCES, SnapshotError


def _print_result(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    if "backends" in data:
        state = "running" if data.get("router_running") else "stopped"
        print(f"Dev router: {state}")
        for b in data["backends"]:
            mark = "*" if not b.get("is_main") else " "
            sha = b.get("commit_short") or "-"
            dirty = " (dirty)" if b.get("dirty") else ""
            db_meta = f"db={b['db_source']}" if b.get("db_source") else "db=untracked"
            print(
                f"  {mark} {b['slug']:<24} [{b['status']:<14}] :{b['port']}  "
                f"{b.get('branch') or '-'}@{sha}{dirty}  {db_meta}  ({b['label']})"
            )
        return
    if "lines" in data and "log_path" in data:
        print(f"==> {data['log_path']}")
        for line in data["lines"]:
            print(line)
        return
    print(json.dumps(data, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zwpy-dev",
        description="Manage multi-backend zwpy dev previews, prod DB clones, and worktree rebases.",
    )
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("up", help="Register/update and start a worktree dev preview")
    p_up.add_argument("--worktree", default=".", help="Path to git worktree (default: cwd)")
    p_up.add_argument("--name", default=None, help="Friendly display label/slug for the switcher")
    p_up.add_argument(
        "--clone-db",
        action="store_true",
        help="Force a fresh prod DB clone even if preview user.db already exists",
    )
    p_up.add_argument(
        "--db-source",
        choices=VALID_SNAPSHOT_SOURCES,
        default="live",
        help="Snapshot source when cloning user.db (default: live)",
    )
    p_up.add_argument("--no-start", action="store_true", help="Register without starting uvicorn yet")

    p_clone = sub.add_parser("clone-db", help="Clone prod user.db into a dev backend")
    p_clone.add_argument("--target", default=None, help="Backend slug (e.g. 'main' or preview slug)")
    p_clone.add_argument("--worktree", default=None, help="Infer target backend from worktree path")
    p_clone.add_argument(
        "--source",
        choices=VALID_SNAPSHOT_SOURCES,
        default="live",
        help="Prod snapshot source: 'live' or 'morning' (04:30 backup)",
    )
    p_clone.add_argument("--no-restart", action="store_true", help="Do not restart backend after clone")

    p_rebase = sub.add_parser("rebase-main", help="Safely rebase feature worktree onto local main")
    p_rebase.add_argument("--worktree", default=".", help="Path to feature worktree (default: cwd)")

    p_clean = sub.add_parser(
        "cleanup", aliases=["down"], help="Stop a branch preview and remove it from the switcher"
    )
    p_clean.add_argument("--target", default=None, help="Preview backend slug")
    p_clean.add_argument("--worktree", default=None, help="Infer preview from worktree path")
    p_clean.add_argument(
        "--keep-data",
        action="store_true",
        help="Keep preview's isolated user.db directory on disk",
    )

    sub.add_parser("ls", help="List all registered dev backends and their status")

    p_logs = sub.add_parser("logs", help="Show recent uvicorn logs for a dev backend")
    p_logs.add_argument("--target", default=None, help="Backend slug (default: main or cwd worktree)")
    p_logs.add_argument("--worktree", default=None, help="Infer backend from worktree path")
    p_logs.add_argument("-n", "--lines", type=int, default=80, help="Number of tail lines")

    p_router = sub.add_parser("router", help="Run the multi-backend dev router daemon")
    p_router.add_argument("--host", default="127.0.0.1")
    p_router.add_argument("--port", type=int, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "router":
        import uvicorn

        port = args.port or get_router_port()
        uvicorn.run(
            "zwpy.devctl.router:app",
            host=args.host,
            port=port,
            proxy_headers=True,
            forwarded_allow_ips="127.0.0.1",
            log_level="info",
        )
        return 0

    try:
        if args.command == "up":
            res = dev_up(
                args.worktree,
                name=args.name,
                clone_db=args.clone_db,
                db_source=args.db_source,
                start=not args.no_start,
            )
        elif args.command == "clone-db":
            wt = args.worktree
            if not args.target and not wt:
                wt = os.getcwd()
            res = dev_clone_db(
                target=args.target,
                worktree=wt if not args.target else None,
                source=args.source,
                restart=not args.no_restart,
            )
        elif args.command == "rebase-main":
            res = dev_rebase_main(args.worktree)
        elif args.command in {"cleanup", "down"}:
            wt = args.worktree
            if not args.target and not wt:
                wt = os.getcwd()
            res = dev_cleanup(
                target=args.target,
                worktree=wt if not args.target else None,
                remove_data=not args.keep_data,
            )
        elif args.command == "ls":
            res = dev_list()
        elif args.command == "logs":
            wt = args.worktree
            if not args.target and not wt:
                wt = os.getcwd()
            res = dev_logs(
                target=args.target,
                worktree=wt if not args.target else None,
                lines=args.lines,
            )
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except (DevCtlError, SnapshotError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _print_result(res, as_json=args.json)
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
