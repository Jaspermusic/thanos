# 🤖 Thanos — Release Operations Console

Release day used to mean tabs, spreadsheets, side quests, and at least one
"wait, who owns this CR?" moment. Thanos exists to snap that toil away.

Thanos is the team's release-ops console: a single FastAPI + React app for
calendar-driven release work, recurring release trains, freeze windows,
Runner-powered automation, notes, to-dos, backups, and auditability.
It is production-usable, Docker-free, and designed for SREs who need one
place to see the mission, run the playbook, and keep moving. 🫰

---

## 🧭 What lives inside the gauntlet

- **One process, one port, one origin.** FastAPI serves the built React UI
  (`/`, `/assets/*`) and the API/WebSocket surface (`/api/*`, `/ws`) from the
  same place. No nginx requirement, no reverse proxy requirement.
- **Backend.** FastAPI (async), SQLAlchemy 2 async ORM, SQLite by default
  (swap `THANOS_DATABASE_URL` to Postgres if needed), JWT auth, 3-tier RBAC
  (`viewer` / `operator` / `admin`), `structlog`, Prometheus at `/metrics`,
  APScheduler for background jobs, and a full audit log of mutations.
- **Frontend.** React 19 + TypeScript + Vite, TanStack Query, Zustand,
  Tailwind v4, JetBrains Mono, and FullCalendar as the main release view.
- **Freeze sync.** A daily ServiceNow sync pulls PROD/CERT blackout windows,
  overlays them on the calendar, and powers the dedicated **Freezes** page.
- **Runner.** Repo-backed scripts run with live log streaming, saved history,
  schedules, secrets, artifacts, and guard rails.
- **No Docker required.** `run.sh` syncs backend deps with `uv`, builds the
  frontend with `npm`, and launches one `uvicorn` process.

---

## 🧤 Quick start

```bash
cd ToolBox/thanos
cp .env.example .env
# Edit .env: set THANOS_SECRET_KEY and THANOS_SEED_ADMIN_PASSWORD.
# Generate a secret with:
python3 -c "import secrets; print(secrets.token_urlsafe(48))"

./run.sh start
```

What you get:

- **Shared/server mode** (default): http://localhost:8080
- **Docs**: `http://localhost:8080/docs`
- **Health**: `http://localhost:8080/health`
- **Metrics**: `http://localhost:8080/metrics`
- **Login**: use the admin credentials from `.env`

Handy commands:

```bash
./run.sh                # same as ./run.sh start
./run.sh start          # sync deps, build frontend, start Thanos, wait for health
./run.sh stop           # graceful stop; data is not touched
./run.sh restart        # stop, then start again
./run.sh status         # show running/healthy state plus data/log paths
./run.sh logs           # tail both app.log and thanos.log
```

Persistence rules:

- Shared/server data lives in `./thanos_data/`
- Local/personal data lives in `./thanos_data_local/`
- `stop`, `restart`, and `status` never wipe data
- Deleting the data directory yourself is the only normal way to lose it

---

## 🔀 Server mode vs local mode

Same app. Same schema. Same future fixes. Different operating mode.

```bash
./run.sh start --server   # shared multi-user deployment (default)
./run.sh start --local    # single-account personal copy
```

Use the same `--server` or `--local` flag for `stop`, `status`, and `logs`.
They are separate instances.

| | Server mode | Local mode |
|---|---|---|
| Default URL | `http://localhost:8080` | `http://127.0.0.1:8081` |
| Bind host | `0.0.0.0` | `127.0.0.1` |
| Data dir | `./thanos_data/` | `./thanos_data_local/` |
| Accounts | Many users, roles, team access | One admin account from `.env` |
| Users / Teams / Audit pages | Enabled | Removed |
| Team sharing (notes, Runner repos/scripts/secrets) | Enabled | Removed |
| App selection on tasks | Required | Hidden default workspace |
| Calendar / Freezes / Release Trains / Runner / To-Do / Notes / Settings / Dashboard | Enabled | Enabled |
| Off-site bucket backup | Seeded from `.env` and can run on schedule | Off until you point it at your own bucket |

Important guard rails:

- Local mode uses `THANOS_LOCAL_PORT` (default **8081**), not `THANOS_PORT`.
  That prevents a shared server `.env` from dragging a local copy onto `:8080`.
- The backend reads deployment features from `backend/app/features.py`, and the
  frontend asks `GET /api/system/config` rather than keeping its own copy.
- Disabled local-mode features are refused by the API with `404`, not merely
  hidden in the UI.

### The single local account

In local mode, `.env` is authoritative for `THANOS_SEED_ADMIN_PASSWORD`.
If the stored password differs, startup resets it to match `.env` and signs
out any existing session. If you change the password in the UI and want to
keep it, update `.env` too.

### Local-mode bucket backup railguards

Off-site backup is intentionally conservative in local mode:

- Scheduled push is **off by default**
- The first push into a bucket folder that already contains Thanos archives is
  refused
- Restore/pull is always explicit and replaces rows only when you confirm
- Restoring from another deployment leaves scheduled push switched off

---

## 🛠️ Local development

Use this while actively building Thanos. Use `./run.sh start` for the normal
"just run the app" flow.

### Backend

```bash
cd ToolBox/thanos/backend
uv sync
uv run uvicorn app.main:app --reload --port 8000
```

Notes:

- First run seeds an admin user: `admin` / `changeme123` by default
- Override with `THANOS_SEED_ADMIN_USERNAME` / `THANOS_SEED_ADMIN_PASSWORD`
- If legacy `ToolBox/thanos/data/` exists, startup imports it once
- Later runs are idempotent

Validation:

```bash
uv run pytest
uv run ruff check .
```

### Frontend

```bash
cd ToolBox/thanos/frontend
npm install
npm run dev
```

- Dev UI: `http://localhost:5173`
- Proxies `/api` and the log-stream WebSocket to backend `:8000`

Build:

```bash
npm run build
```

That runs `tsc -b` and builds `dist/`.

---

## 📡 Core concepts

### Dashboard — the helmet HUD

The landing page gives a fast read on:

- backend health, uptime, memory, and last freeze-sync result
- recent request traffic from `GET /api/system/history`
- live row counts from `GET /api/system/status`
- a compact "due today" view combining calendar work and personal to-dos

A multi-timezone bar keeps **IST / US Central / UTC / Krakow** visible, and
calendar/freezes/audit timestamps re-render in the selected zone.

### Calendar — mission control

The calendar is the flagship view and the main task manager.

- FullCalendar month/week/list views
- environment-colored tasks
- live freeze badges for ServiceNow PROD/CERT blackout windows
- click an empty day to create a one-off task
- drag tasks to reschedule (`PATCH /api/tasks/{id}`)
- reorder same-day tasks from the task detail panel
- click a task or recurring occurrence to edit it and, if attached, run its
  Runner automation with live logs
- environment tags and colors are managed on **Config** at `/calendar/config`

There is no separate "Tasks" page. The calendar is the release board.

### Release trains — recurring without time travel bugs

Recurring releases are modeled as `RecurringTask` + one or more
`RecurrenceRule`s.

- Each rule has `effective_from` and `interval_weeks`
- The active rule for a date is the latest one whose `effective_from <= date`
- **Release numbering always increments by 1** even if cadence changes later
- Past occurrences keep their history and numbering
- Individual occurrences can be skipped, renamed, rescheduled, or given their
  own CR number without rewriting the train

See `backend/app/services/recurrence_engine.py`.

### Freezes — the red zones on the map

`backend/app/services/snow_sync.py` runs daily at `THANOS_SNOW_SYNC_HOUR_UTC`
and pulls ServiceNow `cmn_schedule_blackout_list` data.

What you get:

- calendar overlays for PROD/CERT freeze windows
- a dedicated `/freezes` page with search + environment filtering
- operator+ **Sync now** button
- `GET /api/freezes/status` for last-run visibility

### Runner — the real automation gauntlet

Runner is the current script system. The old built-in **Script Registry** was
fully decommissioned in favor of Runner.

- UI route: `/runner`
- Old routes `/scripts` and `/repo-scripts` redirect to `/runner`
- The old `/api/scripts/...` REST surface is gone except for the shared live
  log WebSocket path kept for compatibility

#### What Runner does

A user registers a GitHub repo they already own, adds script entries inside
that repo, and runs them from Thanos.

- attach a Runner script to a calendar task or recurring train
- trigger it from the task detail panel or the Runner page
- `POST /api/git/scripts/{id}/run` returns a `run_id` immediately
- live logs stream over `/api/scripts/ws/runs/{run_id}?token=<jwt>`
- every run is persisted as an `ExecutionLog` row with output, exit code,
  timing, actor, and optional stage timeline

#### Ownership, tokens, and secrets

- Repos/scripts are **personal by default** and can be shared with one team
- Sharing follows the same editor-based model as Notes
- Each user stores their own GitHub PAT in Settings
- PATs are encrypted at rest (Fernet, key derived from `THANOS_SECRET_KEY`
  via HKDF)
- PATs are write-only: the API exposes only "configured" and the last four
  characters, never the token itself
- A run always uses the **triggering user's** PAT and secrets, never the
  script author's
- Public repos work without a token

Secrets follow the GitHub Actions model:

- scripts name secrets; they do not contain them
- secrets are environment variables for both setup and entry-point execution
- values are never returned by the API, even to admins
- short values (<4 chars) are refused because they cannot be safely redacted
- reserved names like `PATH`, `HOME`, `PYTHONPATH`, `LD_PRELOAD`,
  `VIRTUAL_ENV`, and `THANOS_*` are blocked
- this is the one place where **admin is not omnipotent**: admins cannot read,
  edit, delete, or share another user's secret

#### Toolchains, setup, stages, and artifacts

Runner deliberately does **not** manage toolchains for you.

- each script may define its own setup snippet (`pip install -r ...`,
  `npm ci`, `go mod download`, etc.)
- `venv_mode` can create a disposable Python virtualenv inside the sandbox via
  `uv venv` or `python3 -m venv`
- `go_mode` redirects `GOPATH`, `GOMODCACHE`, `GOCACHE`, and `GOBIN` into the
  sandbox
- every entry point is run by **`bash`**
- the file is passed to `bash` as a file, not piped in, so `$0`,
  `${BASH_SOURCE[0]}`, and `cd "$(dirname "$0")"` behave normally

Stage markers:

- add `# [STAGE] Build` on its own line
- Thanos rewrites markers in the disposable checkout so the script still runs
  as one bash process
- `Setup` is always prepended as the first stage
- if marker rewriting would break heredocs or fail `bash -n`, Thanos skips the
  rewrite and runs the original script untouched

Artifacts:

- anything written to `$THANOS_ARTIFACTS_DIR` is copied out before sandbox
  cleanup and can be downloaded later
- artifact count and total size are capped by
  `THANOS_REPO_RUN_ARTIFACT_MAX_FILES` and
  `THANOS_REPO_RUN_ARTIFACT_MAX_TOTAL_MB`
- downloads are always served as `application/octet-stream`
- orphaned artifact directories are reaped daily after old run logs are purged

#### Guard rails

Every Runner run happens in a throwaway sandbox.

- env is built from an **allowlist**, not copied then filtered
- writable locations like `HOME`, `TMPDIR`, `XDG_CACHE_HOME`, and tool caches
  are redirected into the sandbox
- POSIX rlimits cap CPU, memory, process count, and file size
- timeouts apply to the run and separately to `git clone`
- only `https://` clone URLs are allowed
- SSH clone URLs and embedded credentials are rejected
- refs starting with `-` are rejected
- entry paths are checked at save time and again at run time with symlinks
  resolved
- tokens are never written to logs; output is scrubbed before streaming,
  storing, and replaying
- concurrent runs are limited by `THANOS_SCRIPT_MAX_CONCURRENT_RUNS`
- per-run output is capped by `THANOS_SCRIPT_MAX_OUTPUT_LINES` and
  `THANOS_SCRIPT_MAX_OUTPUT_CHARS`

#### History, cancellation, schedules, and admin view

- Every run gets a stable job number (`#412` style) at start time
- A row with `finished_at IS NULL` means the run is still executing
- Cancel kills the whole process group
- Re-run reuses the old arguments, but **re-pulls the repo** and runs as *you*
- Startup reconciles interrupted runs so they do not stay "running" forever
- Cron schedules execute as the user who created the schedule, using that
  user's PAT and secrets
- Runner logs are pruned after `THANOS_REPO_RUN_LOG_RETENTION_DAYS`
  (default **7**)
- Admin overview lives at `GET /api/admin/runner/overview` and exposes run
  counts, success/failure split, per-user log bytes, busiest scripts, and
  sandbox storage size, plus cleanup actions

### Notes — plain text, auto-save, personal or team

Notes are intentionally simple now.

- the current Notes UI is **plain text only**
- notes auto-save as you type
- list is split into **Personal** and **Team**
- team notes are editable by editors of that team
- tags and pinning are supported
- if older note-table payloads still exist in stored/exported data, they are
  preserved, but the current onboarding story is: think text notes, not mini
  spreadsheets

### To-Do List — your private side quests

The `/todo` page is personal work tracking, separate from release scheduling.

- Microsoft To Do-style board
- **My Day** plus flat lists grouped into **My lists**, **Completed lists**,
  and **Archived lists**
- quick add for today / tomorrow / custom date
- drag items between lists and reorder them
- reorders are persisted atomically via `PUT /api/todo/items/reorder`
- folders are backed by `/api/todo/folders`, items by `/api/todo/items`

### Auth, roles, and settings

- JWT bearer auth
- new accounts are `viewer` by default and get read access everywhere
- edit access is granted per application/team
- holding editor rights on at least one application unlocks the shared
  operator-style actions (Runner, freeze sync, environment tags, audit log)
- `admin` is the seeded operator account and is **not** assignable through the
  public user create/update API
- repeated failed logins lock a username for 60s after 5 attempts
- user preferences (theme, timezone, landing page, default app, density, etc.)
  are stored server-side via `GET` / `PUT /api/auth/me/preferences`

---

## ⚙️ Configuration reference

### 🎛️ Settings first, `.env` second

Most knobs live in the database and are edited from **Settings → Application
settings** (admin only). Changes apply immediately — **no restart**.

The environment variables below still matter, but for many of them the value
only **seeds the default on first boot**. Once a setting has been changed from
the UI, the stored value wins and editing `.env` does nothing.

Secrets are the exception: passwords, tokens and `THANOS_SECRET_KEY` are read
from the environment only and are never editable from the UI.

The Settings editor is generated from the backend schema
([`backend/app/schemas/app_settings.py`](./backend/app/schemas/app_settings.py)),
so it always lists every available knob with its type, bounds and help text —
plus a raw-JSON escape hatch and a "reset to defaults" button.

**Sections** (Freezes, Runner, Notes, To-Do, Release Trains) can each be
switched on or off there. Turning one off hides its nav entry, closes its API,
and unregisters any background job it owns — for example, switching **Freezes**
off also stops the nightly ServiceNow pull. Nothing is deleted; switching it
back on restores everything.

### 🔑 Environment variables

All backend config is environment-driven and prefixed `THANOS_`. See
[`backend/app/config.py`](./backend/app/config.py) for the canonical list.

`run.sh` also reads **`THANOS_PORT`** (server port, default `8080`) and
**`THANOS_LOCAL_PORT`** (local port, default `8081`). The `--server` / `--local`
flag exported by `run.sh` always wins over any `THANOS_MODE` sitting in `.env`.

### Core, auth, and mode

| Variable | Default | Why it matters |
|---|---|---|
| `THANOS_DATABASE_URL` | SQLite under `./thanos_data/thanos.db` | Swap to Postgres without code changes |
| `THANOS_SECRET_KEY` | placeholder dev value | Must be real in any shared/production deployment |
| `THANOS_ENVIRONMENT` | `development` | `run.sh` sets this to `production` for managed starts |
| `THANOS_SEED_ADMIN_USERNAME` / `THANOS_SEED_ADMIN_PASSWORD` | `admin` / `changeme123` | First-run admin seed; in local mode the password remains authoritative from `.env` |
| `THANOS_ACCESS_TOKEN_EXPIRE_MINUTES` | `720` | JWT lifetime |
| `THANOS_CORS_ORIGINS` | localhost dev origins | `run.sh` narrows this to the app origin it starts |
| `THANOS_MODE` | `server` | `server` or `local`; `run.sh` flag overrides `.env` |
| `THANOS_LOCAL_PORT` | `8081` | Local-only port; intentionally separate from `THANOS_PORT` |
| `THANOS_SCRIPT_TIMEOUT_SECONDS` | `600` | Hard timeout for a script run |

### Logging, retention, and run-pressure limits

| Variable | Default | Why it matters |
|---|---|---|
| `THANOS_SCRIPT_MAX_CONCURRENT_RUNS` | `5` | Max simultaneously executing runs |
| `THANOS_SCRIPT_MAX_OUTPUT_LINES` | `20000` | Per-run output line cap |
| `THANOS_SCRIPT_MAX_OUTPUT_CHARS` | `2000000` | Per-run output character cap |
| `THANOS_LOG_FILE` | `thanos.log` | Structured request/application log filename under `THANOS_LOGS_DIR` |
| `THANOS_LOG_MAX_BYTES` | `20971520` | Rotate `thanos.log` at 20 MB |
| `THANOS_LOG_BACKUP_COUNT` | `5` | Keep 5 rotated copies |
| `THANOS_LOG_CONSOLE` | `true` | `run.sh` sets it to `false` in managed production starts |
| `THANOS_AUDIT_RETENTION_DAYS` | `365` | Nightly pruning window for `audit_log` — tunable in Settings |
| `THANOS_EXECUTION_LOG_RETENTION_DAYS` | `90` | Retention for non-Runner execution logs — tunable in Settings |
| `THANOS_REPO_RUN_LOG_RETENTION_DAYS` | `7` | Retention for Runner execution logs — tunable in Settings |

### ServiceNow + off-site backup

| Variable | Default | Why it matters |
|---|---|---|
| `THANOS_SNOW_BASE_URL` | `https://sabre.service-now.com` | ServiceNow base URL |
| `THANOS_SNOW_API_USERNAME` / `THANOS_SNOW_API_PASSWORD` | empty | Credentials for freeze sync |
| `THANOS_SNOW_SYNC_ENABLED` | `true` | Seeds the daily-sync toggle; change it in Settings after first boot |
| `THANOS_SNOW_SYNC_HOUR_UTC` | `5` | Seeds the daily sync hour (UTC); tunable in Settings |
| `THANOS_SNOW_SYNC_TIMEOUT_SECONDS` | `30` | HTTP timeout for sync calls |
| `THANOS_CLOUD_BACKUP_URI` | `gs://sab-dev-offers-intp-9805-data/atsev2/thanos-data` | Default off-site bucket location; seeds DB on first boot only |
| `THANOS_CLOUD_BACKUP_ENABLED` | `true` | Seeds scheduled bucket backup state on first boot only |
| `THANOS_CLOUD_BACKUP_INTERVAL_HOURS` | `3` | Default push cadence on first boot only |
| `THANOS_CLOUD_BACKUP_KEEP` | `56` | Keep 56 archives (7 days at 3h cadence) |
| `THANOS_CLOUD_BACKUP_TIMEOUT_SECONDS` | `900` | Backup/restore subprocess timeout |
| `THANOS_GCLOUD_PATH` | `gcloud` | Path to Cloud SDK if not already on service `PATH` |

> Thanos uses **`gcloud storage`** for all bucket access. Legacy path
> variables from before that switch are ignored - set `THANOS_GCLOUD_PATH`.

### Runner sandbox, artifacts, and secrets

| Variable | Default | Why it matters |
|---|---|---|
| `THANOS_REPO_RUN_CPU_SECONDS` | `300` | `RLIMIT_CPU` for repo-backed runs |
| `THANOS_REPO_RUN_MEMORY_MB` | `2048` | `RLIMIT_AS` ceiling (`0` disables) |
| `THANOS_REPO_RUN_MAX_PROCESSES` | `256` | `RLIMIT_NPROC` fork-bomb guard (`0` disables) |
| `THANOS_REPO_RUN_MAX_FILE_MB` | `512` | `RLIMIT_FSIZE` per-file cap (`0` disables) |
| `THANOS_REPO_CLONE_TIMEOUT_SECONDS` | `180` | Clone-only wall-clock timeout |
| `THANOS_REPO_MAX_CLONE_MB` | `512` | Max checked-out working tree size |
| `THANOS_REPO_RUN_ARTIFACT_MAX_FILES` | `50` | Max artifact files per run |
| `THANOS_REPO_RUN_ARTIFACT_MAX_TOTAL_MB` | `50` | Total artifact size cap |
| `THANOS_USER_SECRET_MAX_PER_USER` | `100` | Secret-count guard rail |
| `THANOS_USER_SECRET_MAX_VALUE_BYTES` | `16384` | Max bytes per secret value |

---

## 🪵 Log files

Thanos deliberately writes two different logs:

| File | What it holds | Growth behavior |
|---|---|---|
| `thanos_data/logs/thanos.log` | structured JSON request/app log | size-rotated by `THANOS_LOG_MAX_BYTES` × `THANOS_LOG_BACKUP_COUNT` |
| `thanos_data/logs/app.log` | stdout/stderr banner + unhandled tracebacks | effectively low-volume; `run.sh` keeps noisy access logs out |

Why split them?

- `run.sh` redirects stdout/stderr into `app.log`
- the structured log uses a rotating file handler
- mixing both writers into one inode would break rotation semantics
- `./run.sh logs` tails both so you get startup failures *and* live request
  history

---

## 💾 Off-site backup & disaster recovery

Local snapshots in `thanos_data/backups/` help with "oops." They do **not**
help if the server itself disappears. For that, Thanos pushes full archives to
Google Cloud Storage every **3 hours** by default.

### What gets uploaded

Each run creates a gzip tarball named:

- `thanos-data-<UTC timestamp>-<random>.tar.gz`

and refreshes:

- `thanos-data-latest.tar.gz`

Archive contents:

| Member | What it is |
|---|---|
| `thanos.db` | SQLite snapshot created with `VACUUM INTO` |
| `manifest.json` | metadata + SHA-256 + a few row counts |
| `quarantine/*.json` | recoverable exports from admin clear-data tools |

Deliberately **not** included:

- `.env`
- run logs
- anything already in git

### Recover onto a brand-new server

```bash
git clone <this repo> && cd ToolBox/thanos
cp .env.example .env   # set THANOS_SECRET_KEY + THANOS_CLOUD_BACKUP_URI
./run.sh start
```

Then:

1. log in as the seeded admin
2. go to **Admin → Off-site backup**
3. click **Restore latest from bucket**
4. type `RESTORE`

That restores tasks, teams, users, notes, Runner data, audit history, and the
rest of the live database.

### What admins can do from the UI

- set bucket URI / cadence / retention
- turn automatic backup on or off
- **Back up now**
- **Test bucket access** (real write/read/delete probe)
- list archives
- download any archive
- restore latest or a specific archive
- delete old archives

### Safety properties

- nothing touches the live DB until the downloaded archive is unpacked,
  checksum-verified, integrity-checked by SQLite, and validated as a Thanos DB
- restore takes a local snapshot first, so restore itself can be undone
- extraction uses `filter="data"` to block absolute paths, `..`, and symlinks
- archive names must match the exact object pattern Thanos writes
- restore/delete require typed confirmation and are audited

### Requirements

Bucket operations use **`gcloud storage`**.

- no extra Thanos-side wrapper scripts required
- set `THANOS_GCLOUD_PATH` if `gcloud` is not on the service account `PATH`
- the account running `gcloud` needs **Storage Object Admin** on the bucket

Use **Test bucket access** to verify the real path end to end.

---

## 🧳 My data: moving between your laptop and the shared server

The admin off-site backup is for the **deployment**. It is the wrong hammer for
"I want *my* stuff on another Thanos instance."

Use **Settings → My data** instead.

### What gets copied

Your personal archive is:

- `thanos-user-<you>-<UTC timestamp>.json.gz`

Included:

| Included | Notes |
|---|---|
| Your notes | content, tags, pinned state; older note-table payloads come along if they still exist |
| Team notes | for applications you can edit |
| Your to-do lists and items | your personal work board |
| Applications, releases, tasks, and release trains | only where you have **edit** access |

Read-only access is deliberately not enough to export a team's world.

### How it behaves

- leave bucket blank to use your own folder inside the shared deployment bucket
- or set your own bucket URI such as `gs://my-bucket/thanos/me`
- **Push** writes your copy
- **Pull** only adds missing data; it does not delete or overwrite what you
  already have
- pulling the same archive twice is safe
- if an application does not exist on the target or you only have read access,
  Thanos skips that data and tells you which applications were skipped
- optional auto-push runs every **3 hours**

---

## 🧑‍💻 Deploying without root access

This stack was built for exactly that situation.

- default server port is `8080` (unprivileged)
- the app runs as whatever user starts `./run.sh`
- no Docker or Podman required
- data lives in a plain `./thanos_data/` directory
- if `node` / `npm` are missing on **Linux x86_64**, `./run.sh` downloads a
  portable Node.js build into `./.thanos-tools/` with no root and no
  system-wide install

Fresh machine flow:

```bash
git clone <this repo> && cd ToolBox/thanos
cp .env.example .env
# edit .env: THANOS_SECRET_KEY, THANOS_SEED_ADMIN_PASSWORD,
#            THANOS_SNOW_API_USERNAME, THANOS_SNOW_API_PASSWORD
./run.sh
```

What `run.sh` does:

- validates `.env`
- syncs backend deps with `uv sync --frozen --no-dev`
- installs frontend deps with `npm ci` when `package-lock.json` is present
  (otherwise `npm install`)
- runs `npm run build`
- starts one `uvicorn` process in the background
- tracks it with `thanos_data/thanos.pid`
- waits for `/health`

Managed commands:

```bash
./run.sh start
./run.sh stop
./run.sh restart
./run.sh status
./run.sh logs
```

`./run.sh status` shows mode, data path, startup log path, and request log
path. `./run.sh logs` tails both log files.

### Running under systemd (recommended for a shared server)

```ini
# /etc/systemd/system/thanos.service
[Unit]
Description=Thanos Release Ops Console
After=network.target

[Service]
Type=forking
User=<the-user-thanos-should-run-as>
WorkingDirectory=/path/to/ToolBox/thanos
ExecStart=/path/to/ToolBox/thanos/run.sh start
ExecStop=/path/to/ToolBox/thanos/run.sh stop
ExecReload=/path/to/ToolBox/thanos/run.sh restart
PIDFile=/path/to/ToolBox/thanos/thanos_data/thanos.pid
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now thanos
sudo systemctl status thanos
```

---

## 🧠 What's next for “real” production

Thanos is already usable and hardened, but a few tradeoffs are intentionally
called out instead of hidden.

- **Migrations:** schema bootstrapping still relies on `Base.metadata.create_all()`;
  add Alembic before your first real schema migration on populated Postgres
- **Secrets manager:** `.env` is fine for a small team; Secret Manager/Vault is
  the natural next step at larger scale
- **SSO:** local username/password auth is solid, but OIDC is the obvious future
  integration if org SSO matters
- **Database:** SQLite in WAL mode is fine for the current scale; moving to
  Postgres is a config change, not an app rewrite
- **Notifications:** daily digest logic exists; wiring it to Slack/Teams/email
  is isolated work in `backend/app/services/scheduler.py`
- **Process supervision / TLS:** let `systemd`, nginx, Caddy, or your org load
  balancer own restart policy and HTTPS termination
- **Bundle size:** route-level code splitting would shrink initial JS if the UI
  keeps growing

---

## ✅ Testing & verification

Useful commands:

```bash
cd ToolBox/thanos/backend && uv run pytest
cd ToolBox/thanos/backend && uv run ruff check .
cd ToolBox/thanos/frontend && npm run build
```

The codebase has been validated around:

- recurrence and release-numbering behavior
- auth, RBAC, weak-password rejection, and login lockout
- freeze sync
- calendar/task CRUD
- Runner execution flow and live logs
- to-do APIs
- native `run.sh start/stop/restart/status/logs` deployment flow

---

## 🗂️ Repository layout

```text
ToolBox/thanos/
├── backend/
│   ├── app/
│   │   ├── models/           # audit, backup, freezes, git/runner, notes, recurring,
│   │   │                     # tasks, teams, todo, users, preferences, user-sync
│   │   ├── schemas/          # Pydantic request/response models
│   │   ├── routers/          # auth, tasks, recurring, freezes, git, notes, todo,
│   │   │                     # teams, audit, admin, cloud, system, scripts(ws only)
│   │   ├── services/         # recurrence_engine, repo_runner, repo_run_service,
│   │   │                     # scheduler, snow_sync, cloud_backup, user_sync, etc.
│   │   ├── config.py
│   │   ├── database.py
│   │   ├── main.py
│   │   ├── security.py
│   │   └── seed.py
│   ├── scripts/             # example/utility scripts kept in-repo
│   └── tests/               # pytest suite
├── frontend/
│   ├── public/ui-config.json
│   ├── src/
│   │   ├── pages/           # Dashboard, CalendarPage, CalendarConfig, Freezes,
│   │   │                    # Recurring, Runner, TodoList, Notes, Audit, Users,
│   │   │                    # Admin, Settings, Login
│   │   ├── components/      # TimezoneBar, ScriptRunPanel, CloudBackupPanel,
│   │   │                    # MyDataPanel, TeamSwitcher, helpers
│   │   ├── api/             # axios client + TanStack Query hooks
│   │   └── store/           # auth, team, theme, timezone, UI preferences
│   └── dist/                # production build served directly by FastAPI
├── thanos_data/             # shared/server SQLite DB + logs + backups + pidfile
├── thanos_data_local/       # local-mode DB + logs + pidfile (created on demand)
├── scripts/                 # host-side helpers: db_backup.sh, db_restore.sh
├── run.sh                   # native process manager
├── README.md
└── .env.example
```

If you're onboarding: start with **Quick start**, then **Server mode vs local
mode**, then **Calendar / Release trains / Runner**. That's the shortest path
from "what is this?" to "I can use it on release day without fear." ✨
