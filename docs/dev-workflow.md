# `zwpy` Multi-Backend Dev Deployment Workflow

This document covers how `zwpy`'s multi-backend dev environment works from three perspectives:
1. **User guide** — switching branches, refreshing `user.db`, recovering broken previews, and operating the host setup.
2. **Agent guide** — how and when agent sessions should use the `zwpy_dev` MCP tools / `zwpy-dev` CLI.
3. **Design philosophy & architecture** — the principles, security boundaries, invariants, and module map for extending or modifying this system.

---

## 1. User Guide

### Visual Language (Prod vs. Dev vs. Feature Branch)
Prod and dev share the exact same topbar layout (critical on cramped iPhone viewports) by color-coding the `28×28px` `字` logo instead of adding extra pills:

| Environment | Topbar Logo | PWA Home-Screen Icon | Behavior on Tap |
|---|---|---|---|
| **Prod** (`zwpy.spenseranderson.com`) | Slate-blue `字` (`#1e293b`) | Slate-blue | Static (non-interactive) |
| **Dev — `main`** (`dev.zwpy.spenseranderson.com`) | Red `字` (`#b83b2a`) | Red | Opens backend switcher popover |
| **Dev — feature branch** | Red `字*` (corner asterisk) | Red | Opens backend switcher popover |

### Switching Backends & Refreshing `user.db`
Tap the red `字` / `字*` logo in the topbar to open the switcher popover:
- **Backends list**: `main` is pinned at the top, followed by all registered worktree previews.
  - Green dot = `running` (`uvicorn --reload` is live).
  - Muted dot / `zz` = `sleeping` (reaped after 45 min idle; tapping it wakes it automatically in ~1–2s).
  - Tapping a backend sets the `zwpy_dev_backend` cookie and reloads the app so frontend assets and API requests switch atomically.
- **Refresh `user.db` from prod** (applies to the currently selected backend):
  - **Live prod**: takes a WAL-safe online SQLite backup of `/var/lib/zwpy/user.db` right now.
  - **Morning (4:30)**: restores today's verified 04:30 AM daily backup from `/var/backups/zwpy/user-*.db.gz` — handy when you already completed your morning study session on prod and want a full deck of due cards for dev testing.
- **Recovery escape hatch**: If a branch crashes (`502`) or breaks frontend JavaScript so the logo popover won't open, visit `https://dev.zwpy.spenseranderson.com/_dev` (or use the one-click switcher shown automatically on authenticated `502` pages) to jump straight back to `main`.

### Cleaning Up & Resuming Worktrees
Because Antigravity keeps git worktrees around longer than active development lasts, previews stay out of your way in two layers:
1. **Automatic idle sleep (45 min)**: Unused branch servers are stopped automatically so old sessions consume zero RAM/CPU, while remaining listed (as `zz`) if you want to tap back into them.
2. **Explicit clean-up**: When you're done with a worktree session, tell the agent to "clean up" (or run `zwpy-dev cleanup --target <slug>`). This stops the server, removes it from the mobile switcher, and deletes its temporary cloned `user.db`. The git worktree itself is untouched, so you can come back later and run `dev_up` / `zwpy-dev up` to resume seamlessly.

### Manual CLI Reference (`~/.local/bin/zwpy-dev`)
```bash
zwpy-dev ls                                         # list main + registered previews & status
zwpy-dev up --worktree /path/to/wt --name "Audio"   # register/update & warm preview
zwpy-dev clone-db --target main --source live       # refresh main dev user.db from live prod
zwpy-dev clone-db --target audio --source morning   # refresh preview user.db from 04:30 backup
zwpy-dev rebase-main --worktree /path/to/wt         # rebase clean feature worktree onto local main
zwpy-dev logs --target audio -n 100                 # tail backend uvicorn logs
zwpy-dev cleanup --target audio                     # stop preview & hide from switcher (resumable)
```

### Host Installation & Upgrades
Run from `/home/spenser/dev/zwpy` (or a checked-out repo containing this code):
```bash
# User-level setup (zero sudo): installs ~/.local/bin/zwpy-dev{,-mcp}, replaces zwpy-dev.service
# with zwpy-dev-router.service on :8001, and configures AGY MCP + mcp(zwpy_dev/*) allowlist.
./scripts/install-dev-workflow.sh

# One-time system setup (uses sudo; run after zwpy/devctl/snapshotd.py is deployed to /opt/zwpy):
# installs zwpy-snapshot.socket + zwpy-snapshot@.service so all future prod DB clones need zero sudo.
./scripts/install-dev-workflow.sh --system-only
```

---

## 2. Agent Guide (How & When to Use It)

Sandboxed Antigravity worktree sessions cannot directly access `/home/spenser/dev/zwpy/.git`, user `systemd`, localhost ports, or `/var/lib/zwpy`. The host MCP server `zwpy_dev` (`~/.local/bin/zwpy-dev-mcp`, allowlisted via `mcp(zwpy_dev/*)`) bridges those **safe dev-only operations** cleanly with zero `sudo` and zero permission prompts.

### Available MCP Tools
| Tool | When to Call It | Notes |
|---|---|---|
| `dev_up(worktree, name?, clone_db?, db_source?)` | Ready for the user to preview/test a feature branch on `dev.zwpy.spenseranderson.com` | Pick a short, human-friendly `name` (decoupled from agy's auto-generated worktree folder name). Auto-clones prod `user.db` on first setup; auto-detects worktree `data/ref.db` and `uv.lock` changes. |
| `dev_clone_db(target?, worktree?, source?)` | Need a fresh prod `user.db` (`"live"` or `"morning"`) after schema/replay work or testing | Pass either `target="main"` / `target="<slug>"` or `worktree="<abs_path>"`. Strictly read-only on prod. |
| `dev_rebase_main(worktree)` | Keeping a feature branch current with newer commits on local `main` | Requires a clean working tree (commit first). Aborts cleanly on conflict and returns `conflicting_files` — never leaves detached HEAD. |
| `dev_cleanup(target?, worktree?, keep_data?)` | User asks to clean up a finished worktree session | Stops uvicorn, hides preview from switcher, removes temp DB. Fully resumable anytime via `dev_up`. |
| `dev_list()` | Checking active previews, slugs, ports, running/sleeping state, or DB age | Read-only. |
| `dev_logs(target?, worktree?, lines?)` | Debugging a 500/502 or startup failure in a dev backend | Returns tail of `~/.local/state/zwpy-dev/logs/<slug>.log`. |

### Standard Worktree Session Lifecycle
1. **Build & test locally**: Edit files in the worktree and run `uv run pytest` inside the sandbox.
2. **Publish branch preview**: Call `dev_up(worktree="<this_worktree>", name="<short friendly label>")`. Tell the user they can tap the red `字` logo on `dev.zwpy.spenseranderson.com` and select `<label>`.
3. **Iterate freely**: Because previews run with `uvicorn --reload --reload-dir <worktree>/zwpy`, Python & static edits apply immediately without calling `dev_up` again. Re-call `dev_up` only if you add/change `uv.lock` dependencies or build a local `data/ref.db` for the first time.
4. **Stay current with `main`**: After committing in the worktree, call `dev_rebase_main(worktree="<this_worktree>")` whenever needed.
5. **Merge / Push / Prod Deploy (gated — never via MCP)**: Only when the user explicitly approves in chat: fast-forward `/home/spenser/dev/zwpy` (`git merge --ff-only <branch>`), push (`git push origin main`), and/or deploy prod (`sudo -n /usr/local/bin/zwpy-deploy-prod`).
6. **Clean up**: When the user asks to wrap up the worktree session, call `dev_cleanup(worktree="<this_worktree>")`.

---

## 3. Design Philosophy & Architecture

Keep these core design decisions in mind when maintaining or extending `zwpy/devctl/`:

### Principle 1: Single Host + Cookie Routing (iPhone PWA First, Zero Lock-In)
- `deploy/Caddyfile` remains a single `dev.zwpy.spenseranderson.com -> 127.0.0.1:8001` block: no wildcard DNS records, no DNS-01 TLS challenge plugins, shared `zwpy_session` auth cookie across all dev backends, and seamless switching inside the installed iOS standalone PWA (changing origins pops iOS PWAs out into Safari).
- **Future extensibility seam**: Backend selection is isolated inside `zwpy.devctl.router.resolve_backend(request)`. If side-by-side multi-tab comparisons via wildcard subdomains (`<slug>.dev.zwpy.spenseranderson.com`) are ever desired, checking `request.headers.get("host")` before falling back to `zwpy_dev_backend` is a ~5-line change plus a Caddy wildcard cert.

### Principle 2: Router Owns Control & Recovery (`/_dev/*`)
- All switcher/control routes (`/_dev`, `/_dev/backends`, `/_dev/select`, `/_dev/refresh-db`, `/_dev/stop`) are served directly by `zwpy-dev-router`, **not** by the downstream app backend.
- This guarantees that an old branch predating the switcher UI, a syntax error in `app.js`, or a crashing FastAPI startup can never trap the user on a broken backend.
- Router-side `BackendSupervisor` uses per-slug `asyncio.Lock`s so concurrent browser requests during cold wake coalesce cleanly onto a single `uvicorn` startup, and terminates process groups (`start_new_session=True` + `os.killpg`) so `--reload` worker children never orphan.

### Principle 3: Fast Shared Defaults, Automatic Branch Isolation
- **Reference data (`ref.db`, `ref_manifest.json`, `hanzi_json/`)**: Preview data dirs (`~/.local/state/zwpy-dev/envs/<slug>/data/`) symlink `main`'s reference files by default for instant startup and near-zero disk usage. If a branch builds its own non-symlink `data/ref.db` (or `data/hanzi_json/`) inside the worktree, `prepare_preview_data_dir()` automatically switches the preview to use the worktree's copy.
- **TTS audio (`audio_cache/`)**: Always symlinked to `main`'s `data/audio_cache/` so generated audio is reused across branches.
- **User progress (`user.db`)**: Always private per preview so schema migrations, replay experiments, and study actions in branch A never corrupt `main` dev or branch B.
- **Python virtualenv**: `resolve_uvicorn_spec()` compares the SHA-256 of `<worktree>/uv.lock` against `main`'s `uv.lock`. When identical (and no worktree `.venv` exists), it runs `main`'s `.venv/bin/uvicorn` with `PYTHONPATH=<worktree>`. When `uv.lock` diverges (or a branch creates its own `.venv`), it runs `uv sync --frozen` and uses the worktree's `.venv/bin/uvicorn`.
- **Client offline queue**: `zwpy/static/js/state.js` namespaces `localStorage` queue keys as `zwpy_offline_event_queue_v1:<slug>` in dev so pending offline events never replay into the wrong backend after switching.

### Principle 4: Zero-`sudo`, WAL-Safe Prod Snapshots
- Opening a live SQLite WAL database directly from another Linux user is unsafe (WAL requires read/write mmap access to `-shm` and risks torn reads or permission breakage).
- Instead, `deploy/zwpy-snapshot.socket` + `deploy/zwpy-snapshot@.service` runs `zwpy/devctl/snapshotd.py --stdio` as `User=zwpy`, `Group=spenser` via systemd `Accept=yes` socket activation (**0 MB idle RAM**).
  - `source="live"` uses SQLite's online backup API (`zwpy.db.backup_user_db`) into `/var/cache/zwpy-snapshots/` (`0750 zwpy:spenser`, files `0640`, auto-pruned after 5 min).
  - `source="morning"` decompresses the latest `/var/backups/zwpy/user-*.db.gz` (written daily at 04:30 by `zwpy-backup.timer`) and runs `PRAGMA integrity_check` before returning the path.
- `snapshotd.py` intentionally imports **only** Python stdlib + `zwpy.db` + `zwpy.devctl.{paths,registry}` so it runs cleanly inside prod's `/opt/zwpy/.venv` (`--no-dev`, without `httpx`).

### Principle 5: Strict Trust Boundary & Information Hygiene
- **MCP boundary**: `zwpy/devctl/mcp_server.py` is allowlisted (`mcp(zwpy_dev/*)`) *specifically* because it is physically incapable of mutating `main`, pushing to remotes, or deploying to prod. Do **not** add `git push`, `merge`, or prod-deploy tools to `zwpy_dev`.
- **Unauthenticated internet hygiene**: Because `dev.zwpy.spenseranderson.com` is internet-reachable, all `/_dev/*` endpoints require a valid `zwpy_session` cookie (via `zwpy.auth.get_optional_user`), `/api/v1/auth/me` omits `dev_backend`/`dev_label` when unauthenticated, and unauthenticated `502` responses never leak branch names or backend logs.
- **No external MCP SDK dependency**: `mcp_server.py` implements the tiny stdio JSON-RPC 2.0 subset (`initialize`, `ping`, `tools/list`, `tools/call`) in pure stdlib so dev tooling has zero extra dependency surface.

---

## 4. Architecture & Module Map

```
iPhone / Browser (dev.zwpy.spenseranderson.com)
        │  HTTPS
        ▼
      Caddy  ──► 127.0.0.1:8001 (zwpy-dev-router.service)
                    │
                    ├── /_dev/*            (auth-gated switcher, DB refresh, recovery HTML)
                    ├── router.sock (0600) ◄── zwpy-dev CLI & zwpy-dev-mcp (host MCP)
                    │
                    ├── :8100  main        (/home/spenser/dev/zwpy, stays warm, --reload)
                    └── :8101+ previews    (worktrees, lazy wake, 45m idle sleep, --reload)
                                  │
                                  ▼  (on DB clone: live | morning)
                    /run/zwpy-snapshot/sock (0660 zwpy:spenser, Accept=yes)
                                  │
                                  ▼  (runs as user `zwpy`, read-only on prod)
                    /var/lib/zwpy/user.db  &  /var/backups/zwpy/user-*.db.gz
```

### Files & Responsibilities
| Path | Purpose |
|---|---|
| `zwpy/devctl/paths.py` | Env-overridable filesystem paths, ports, idle timeout, and `dev.env` loader |
| `zwpy/devctl/registry.py` | Backend manifest persistence (`backends/<slug>.json`, `main_meta.json`), slug sanitization, port allocation (`8101–8199`), git metadata |
| `zwpy/devctl/snapshotd.py` | Socket-activated zero-sudo prod DB snapshot worker (`live` online backup & `morning` `.db.gz` restore) — stdlib-only for prod `--no-dev` venv |
| `zwpy/devctl/snapshot.py` | Unix-socket snapshot client & atomic `user.db` installer (clears `-wal`/`-shm`) |
| `zwpy/devctl/manager.py` | Shared operations (`dev_up`, `dev_clone_db`, `dev_rebase_main`, `dev_cleanup`, `dev_list`, `dev_logs`), smart `ref.db`/`.venv` wiring, router control-socket client |
| `zwpy/devctl/router.py` | FastAPI reverse proxy on `:8001`, `BackendSupervisor` (lazy wake, idle reaper, process-group cleanup), Unix control server, `/_dev/*` endpoints & recovery UI |
| `zwpy/devctl/cli.py` | `zwpy-dev` CLI (`up`, `clone-db`, `rebase-main`, `cleanup`, `ls`, `logs`, `router`) |
| `zwpy/devctl/mcp_server.py` | Zero-dependency stdio JSON-RPC MCP server exposing the 6 safe dev tools |
| `zwpy/static/js/components/DevBackendSwitcher.js` | Color-coded `字` / `字*` logo button, backend switcher popover, and Live/Morning DB refresh UI |
| `deploy/zwpy-dev-router.service` | User systemd unit for the multi-backend router on `:8001` |
| `deploy/zwpy-snapshot.socket` & `zwpy-snapshot@.service` | System systemd socket-activated units for zero-sudo prod snapshots |
| `scripts/install-dev-workflow.sh` | Idempotent installer for user setup (CLI, MCP, router service, AGY config) and `--system-only` snapshot socket |
| `tests/test_devctl.py` | End-to-end unit/integration tests for registry, snapshot daemon, smart ref/venv wiring, git rebase/conflict abort, router proxy/auth/recovery, idle reaper, MCP server, and manifest/auth metadata |

### Runtime State Layout (`~/.local/state/zwpy-dev/`)
- `backends/<slug>.json` — registered preview backend manifests
- `main_meta.json` — `main` dev backend's DB clone metadata (`db_source`, `db_cloned_at`, `db_snapshot_time`)
- `envs/<slug>/data/` — isolated per-preview `ZWPY_DATA_DIR` (private `user.db` + smart symlinks for `ref.db`, `ref_manifest.json`, `hanzi_json`, `audio_cache`)
- `logs/<slug>.log` — per-backend uvicorn stdout/stderr logs
- `router.sock` (`0600`) — local Unix control socket used by `zwpy-dev` and `zwpy-dev-mcp`
