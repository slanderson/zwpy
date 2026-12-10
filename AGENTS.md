# zwpy — Project Guidelines for Agents

## Current Project Phase: Early Dogfooding (Best-Effort Data Preservation)
- **Active personal use has begun**: The user is dogfooding prod (`/var/lib/zwpy/user.db`) and prefers not to lose study progress. Automated daily backups are live (`zwpy-backup.timer` → `slanderson/zwpy-backups` + 30 local `.db.gz` snapshots in `/var/backups/zwpy/`).
- **Best-effort preservation, no architectural lock-in**: Do **not** casually wipe prod `user.db`, and put reasonable effort into migrating existing `exposure_events`, `user_notes`, and `user_settings` when schemas evolve. However, we are still early — do **not** let early schema choices lock us into bad designs or permanent legacy shims. Clean redesigns with pragmatic one-off migration scripts (even if slightly imperfect on minor metadata) are preferred over carrying long-term compatibility debt.
- **Safe workflow**: Always test schema/replay/`ref.db` changes against a fresh `./scripts/clone-prod-db.sh` copy on dev first, verify `check-orphans` before deploying `--sync-ref`, and ensure a fresh prod backup exists before risky prod migrations.

## Auth & Multi-User Direction
- Single-user password auth (no public signup/enrollment flow), implemented behind `zwpy/auth.py` and `zwpy/api/deps.py:get_current_user`.
- Keep user identity (`user_id` in session tokens and `get_current_user`) clean and generalizable to multiple users in principle, without over-engineering multi-tenancy today.

## Environments on This VPS
- **Dev (live preview)**: `/home/spenser/dev/zwpy` → `https://dev.zwpy.spenseranderson.com` (user systemd service `zwpy-dev.service`, `127.0.0.1:8001` with `--reload`, uses `~/dev/zwpy/data/`, env `~/.config/zwpy/dev.env`).
- **Prod**: `/opt/zwpy` + `/var/lib/zwpy` → `https://zwpy.spenseranderson.com` (system service `zwpy.service` as user `zwpy`, `127.0.0.1:8000`, env `/etc/zwpy/env`).
- **Deploy (requires explicit user approval)**: **Never deploy to prod without explicit user approval in chat.** When approved:
  1. Run `uv run pytest -q` inside the sandbox first.
  2. Invoke `sudo -n /usr/local/bin/zwpy-deploy-prod` (or `sudo -n /usr/local/bin/zwpy-deploy-prod --sync-ref` after running `check-orphans` if `ref.db` changed) — passwordless via `/etc/sudoers.d/zwpy-deploy`, never overwrites `/var/lib/zwpy/user.db`. (Alternatively run `./scripts/deploy.sh` from a user shell, which runs `pytest` then delegates to the helper.)
- **Clone / Inspect Prod `user.db` (read-only on prod)**: Run `./scripts/clone-prod-db.sh` (passwordless via `/usr/local/bin/zwpy-snapshot-prod`, WAL-safe SQLite online backup).
  - **Default workflow**: After each app change, run `./scripts/clone-prod-db.sh` to refresh `~/dev/zwpy/data/user.db` from prod (and restart `zwpy-dev.service`) so the user can test against a clean, realistic copy of prod — unless we are intentionally preserving dev DB state for a specific test.
  - `./scripts/clone-prod-db.sh --dest /tmp/prod_inspect.db` writes a standalone read-only snapshot of prod without touching dev's `user.db` or restarting `zwpy-dev.service` (use this to inspect current prod user state).

## Worktree Workflow (Linear History & Ongoing Branches)
- Worktrees can stay open across multiple delivery waves (e.g., iterative dictionary refinement) while keeping `main` linear:
  1. **Commit in the worktree**: Make clean, focused commits on the worktree branch (e.g., separate ETL/data from API/UI commits when touching shared files).
  2. **Rebase onto `main` & test**: Run `git rebase main` in the worktree, resolve any conflicts preserving all newer `main` features, and verify `uv run pytest`.
  3. **Fast-forward `main` & push**: From `/home/spenser/dev/zwpy` (`main`), run `git merge --ff-only <branch>` and `git push origin main`. Both `main` and the worktree branch now point to the same commit with a linear history.
  4. **Sync `ref.db` & verify dev (if reference data changed)**: Copy or rebuild `data/ref.db`, `data/ref_manifest.json`, and `data/hanzi_json/` into `/home/spenser/dev/zwpy/data/`, refresh dev via `./scripts/clone-prod-db.sh`, and run `check-orphans` before deploying `--sync-ref`.
  5. **Continue in the same worktree**: Keep working on the worktree branch for subsequent waves and repeat steps 1–4.

## Engineering Preferences
- Python 3.12+ managed by `uv`; zero-build, zero-CDN Preact + HTM + `@preact/signals` frontend in `zwpy/static/`.
- Keep code small, direct, and easy to understand; avoid heavy abstractions.
- Run `uv run pytest` after code changes.
