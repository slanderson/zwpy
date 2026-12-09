# zwpy — Project Guidelines for Agents

## Current Project Phase: Pre-Users Prototype
- **No real users yet**: There is currently no real or valuable user study data in `user.db` (dev or prod).
- **Change schemas & data freely**: Backwards compatibility, legacy shims, and data-preserving migrations for `user.db` are **not important right now**. Prefer clean, simple designs and recreate/reset `user.db` freely rather than carrying migration debt.
- **When real use begins**: The user will explicitly tell you before using `zwpy` as a bona fide user. Before that milestone, automated off-site backups of `/var/lib/zwpy/user.db` (plus a verified restore test) must be put in place, and this note should be updated so real user data is preserved going forward.

## Auth & Multi-User Direction
- Single-user password auth (no public signup/enrollment flow), implemented behind `zwpy/auth.py` and `zwpy/api/deps.py:get_current_user`.
- Keep user identity (`user_id` in session tokens and `get_current_user`) clean and generalizable to multiple users in principle, without over-engineering multi-tenancy today.

## Environments on This VPS
- **Dev (live preview)**: `/home/spenser/dev/zwpy` → `https://dev.zwpy.spenseranderson.com` (user systemd service `zwpy-dev.service`, `127.0.0.1:8001` with `--reload`, uses `~/dev/zwpy/data/`, env `~/.config/zwpy/dev.env`).
- **Prod**: `/opt/zwpy` + `/var/lib/zwpy` → `https://zwpy.spenseranderson.com` (system service `zwpy.service` as user `zwpy`, `127.0.0.1:8000`, env `/etc/zwpy/env`).
- **Deploy**: Run `./scripts/deploy.sh` from `/home/spenser/dev/zwpy` (runs `pytest`, syncs code to `/opt/zwpy`, `uv sync`, restarts `zwpy.service`, smoke-tests `/api/v1/health`). Never overwrites `/var/lib/zwpy/user.db`.
- **Clone / Inspect Prod `user.db` (read-only on prod)**: Run `./scripts/clone-prod-db.sh` (passwordless via `/usr/local/bin/zwpy-snapshot-prod`, WAL-safe SQLite online backup).
  - **Default workflow**: After each app change, run `./scripts/clone-prod-db.sh` to refresh `~/dev/zwpy/data/user.db` from prod (and restart `zwpy-dev.service`) so the user can test against a clean, realistic copy of prod — unless we are intentionally preserving dev DB state for a specific test.
  - `./scripts/clone-prod-db.sh --dest /tmp/prod_inspect.db` writes a standalone read-only snapshot of prod without touching dev's `user.db` or restarting `zwpy-dev.service` (use this to inspect current prod user state).

## Engineering Preferences
- Python 3.12+ managed by `uv`; zero-build, zero-CDN Preact + HTM + `@preact/signals` frontend in `zwpy/static/`.
- Keep code small, direct, and easy to understand; avoid heavy abstractions.
- Run `uv run pytest` after code changes.
