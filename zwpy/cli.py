"""Small CLI for running zwpy locally and performing maintenance tasks."""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from zwpy.db import backup_user_db, check_orphan_concepts, open_user_db
from zwpy.engine.replay import replay_all
from zwpy.etl.build_ref import build_ref_db


def main() -> None:
    parser = argparse.ArgumentParser(prog="zwpy", description="zwpy management CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run local FastAPI server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--reload", action="store_true")

    p_etl = sub.add_parser("build-ref", help="Rebuild data/ref.db and hanzi stroke JSONs")
    p_etl.add_argument("--skip-hanzi-json", action="store_true")
    p_etl.add_argument("--allow-removals", action="store_true")

    p_bak = sub.add_parser("backup", help="Online WAL-safe snapshot of user.db")
    p_bak.add_argument("--dest", type=Path, default=None)

    sub.add_parser("check-orphans", help="Verify zero orphaned concept_keys in user.db")
    sub.add_parser("replay-all", help="Recompute all mastery & FSRS projections from events")

    args = parser.parse_args()

    if args.cmd == "serve":
        uvicorn.run("zwpy.main:app", host=args.host, port=args.port, reload=args.reload)
    elif args.cmd == "build-ref":
        counts = build_ref_db(
            write_hanzi_json=not args.skip_hanzi_json,
            allow_removals=args.allow_removals,
        )
        for k, v in counts.items():
            print(f"{k}: {v:,}")
    elif args.cmd == "backup":
        dest = backup_user_db(dest_path=args.dest)
        print(f"Backed up user.db to {dest}")
    elif args.cmd == "check-orphans":
        conn = open_user_db(attach_ref=True)
        try:
            orphans = check_orphan_concepts(conn)
            if orphans:
                print(f"Found {len(orphans)} orphan concept_keys: {orphans[:20]}")
                raise SystemExit(1)
            print("OK: 0 orphaned concept_keys.")
        finally:
            conn.close()
    elif args.cmd == "replay-all":
        conn = open_user_db(attach_ref=False)
        try:
            n = replay_all(conn)
            print(f"Recomputed {n} (concept_key, skill) projections.")
        finally:
            conn.close()


if __name__ == "__main__":
    main()
