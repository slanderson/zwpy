# zwpy — Project Guidelines for Agents

## Current Project Phase: Early Dogfooding (Best-Effort Data Preservation)
- **Active personal use has begun**: The user is dogfooding prod (`/var/lib/zwpy/user.db`) and prefers not to lose study progress. Automated daily backups are live (`zwpy-backup.timer` → `slanderson/zwpy-backups` + 30 local `.db.gz` snapshots in `/var/backups/zwpy/`).
- **Best-effort preservation, no architectural lock-in**: Do **not** casually wipe prod `user.db`, and put reasonable effort into migrating existing `exposure_events`, `user_notes`, and `user_settings` when schemas evolve. However, we are still early — do **not** let early schema choices lock us into bad designs or permanent legacy shims. Clean redesigns with pragmatic one-off migration scripts (even if slightly imperfect on minor metadata) are preferred over carrying long-term compatibility debt.
- **Safe workflow**: Always test schema/replay/`ref.db` changes against a fresh `./scripts/clone-prod-db.sh` copy on dev first, verify `check-orphans` before deploying `--sync-ref`, and ensure a fresh prod backup exists before risky prod migrations.

## Auth & Multi-User Direction
- Single-user password auth (no public signup/enrollment flow), implemented behind `zwpy/auth.py` and `zwpy/api/deps.py:get_current_user`.
- Keep user identity (`user_id` in session tokens and `get_current_user`) clean and generalizable to multiple users in principle, without over-engineering multi-tenancy today.

## Environments on This VPS
- **Dev (multi-backend preview router)**: `https://dev.zwpy.spenseranderson.com` (user systemd service `zwpy-dev-router.service` on `127.0.0.1:8001`, env `~/.config/zwpy/dev.env`).
  - Routes by `zwpy_dev_backend` cookie to **`main`** (`/home/spenser/dev/zwpy` on `:8100`, `--reload`) or any registered **worktree branch preview** (`:8101–8199`, `--reload`, lazy-woken on demand and auto-slept after 45 min idle).
  - Tap the red `字` logo (`字*` on feature branches) in the topbar to switch backends or refresh `user.db` from **Live prod** or **Morning (4:30)** backup. (`/_dev` serves a standalone recovery picker if a branch breaks.)
- **Prod**: `/opt/zwpy` + `/var/lib/zwpy` → `https://zwpy.spenseranderson.com` (system service `zwpy.service` as user `zwpy`, `127.0.0.1:8000`, env `/etc/zwpy/env`).
- **Deploy (requires explicit user approval)**: **Never deploy to prod or push to `main` without explicit user approval in chat.** When prod deploy is approved:
  1. Run `uv run pytest -q` inside the sandbox first.
  2. Invoke `sudo -n /usr/local/bin/zwpy-deploy-prod` (or `sudo -n /usr/local/bin/zwpy-deploy-prod --sync-ref` after running `check-orphans` if `ref.db` changed) — passwordless via `/etc/sudoers.d/zwpy-deploy`, never overwrites `/var/lib/zwpy/user.db`. (Alternatively run `./scripts/deploy.sh` from a user shell, which runs `pytest` then delegates to the helper.)
- **Zero-sudo Dev Workflow (MCP + CLI)** *(full user guide, agent runbook, and design philosophy in `docs/dev-workflow.md`)*:
  - Host MCP server `zwpy_dev` (`~/.local/bin/zwpy-dev-mcp`, allowlisted via `mcp(zwpy_dev/*)`) and CLI `~/.local/bin/zwpy-dev` provide zero-sudo, zero-prompt dev operations for worktree sessions:
    - `dev_up(worktree, name?, clone_db?, db_source?)` — register/update a branch preview (auto-uses worktree's own `ref.db` or `uv.lock`/`.venv` when modified; otherwise reuses `main`'s for fast startup; clones prod `user.db` on first setup).
    - `dev_clone_db(target?, worktree?, source="live"|"morning")` — refresh `user.db` from live prod or today's 04:30 backup (via `/run/zwpy-snapshot/sock`, strictly read-only on prod).
    - `dev_rebase_main(worktree)` — safely rebase a clean feature worktree onto local `main` (aborts cleanly on conflict; never touches `main` or remotes).
    - `dev_cleanup(target?, worktree?)` — stop the branch preview and hide it from the switcher (fully resumable anytime via `dev_up`). Run this when the user asks to clean up a finished worktree session.
    - `dev_list()` / `dev_logs(target?, worktree?, lines?)` — inspect previews and tail uvicorn logs.
  - `./scripts/clone-prod-db.sh --dest /tmp/prod_inspect.db` writes a standalone read-only snapshot of prod without touching any dev DB or service.

## Worktree Workflow (Linear History & Ongoing Branches)
- Worktrees can stay open across multiple delivery waves while keeping `main` linear:
  1. **Develop & preview in worktree**: Edit, run `uv run pytest`, and call `dev_up` (with a friendly `name`) so the user can test the branch live on `dev.zwpy.spenseranderson.com`. Call `dev_clone_db` (`live` or `morning`) whenever a fresh user DB is needed.
  2. **Stay current with `main`**: Call `dev_rebase_main` freely after committing to rebase the feature branch onto local `main`.
  3. **Fast-forward `main` & push (requires user approval)**: When the user asks to merge/push to `main`, run `git merge --ff-only <branch>` and `git push origin main` from `/home/spenser/dev/zwpy`.
  4. **Sync `ref.db` & verify dev (if reference data changed)**: Copy or rebuild `data/ref.db`, `data/ref_manifest.json`, and `data/hanzi_json/` into `/home/spenser/dev/zwpy/data/`, refresh `main` dev via `dev_clone_db(target="main")`, and run `check-orphans` before deploying `--sync-ref`.
  5. **Clean up when done**: When the user sends a clean-up prompt for a worktree session, run `dev_cleanup` so the preview stops and leaves the switcher tidy (work can always be resumed later with `dev_up`).

## Engineering Preferences
- Python 3.12+ managed by `uv`; zero-build, zero-CDN Preact + HTM + `@preact/signals` frontend in `zwpy/static/`.
- Keep code small, direct, and easy to understand; avoid heavy abstractions.
- Run `uv run pytest` after code changes.
