# PROJECT_CONTEXT.md — read this first in a new AI session

> **Audience:** an AI assistant (or a human) picking this project up cold in
> a brand-new session, with zero prior conversation history. This file is
> meant to be self-sufficient: after reading it you should know what Thanos
> is, how it's built, where everything lives, how to run/test/debug it, and
> which past decisions/gotchas to not re-litigate or re-break.
>
> Keep this file up to date. When you make a structural change (new
> page/router/model, new external integration, new deployment step), add a
> line here. When you fix a subtle bug whose root cause isn't obvious from
> the code alone, add it to "Gotchas & landmines" so it isn't rediscovered
> the hard way in a future session.

## 1. What this is

Thanos is a personal/small-team **release-operations console** for an SRE
who manages release CRs (change requests), MIT/MIG creation in GCP, and
cross-team sign-offs across ~8 projects/4-5 applications, replacing a
spreadsheet-based tracking workflow. It grew from a single-file Streamlit
prototype (since removed - see git history) into a
production-grade **FastAPI + React/TypeScript** app. It runs as a single
native process (`uv` for the backend, `npm` for the frontend build, no
Docker/containers of any kind) via `run.sh`, designed to run unattended
24/7 on a personal machine or a small internal server with **no root
access and no container runtime required**.

Beyond release-ops, it has grown a personal-productivity To-Do List page and
a Dashboard/health page - the user explicitly wants to eventually share this
at an "internal tool" / organization level, so **polish, stability, and a
consistent professional look matter as much as raw features**. There is a
standing **"never use `git`"** constraint from the user for all agent/AI
work in this repo - nothing is ever committed automatically; the user
handles their own git workflow separately.

> **Note:** A "Links" bookmarks page (folder tree, then later a mind-map/
> graph visualization) existed for a while and is documented in git-free
> history below purely for context on past decisions - **it was fully
> removed** (backend models/router/schemas/tests, frontend page/hooks/types,
> and the `@xyflow/react`/`d3-hierarchy`/`lucide-react` dependencies, plus
> the `link_categories`/`link_entries` DB tables) per explicit user request:
> "great, but users are not going to use it." Do not resurrect any of this
> without the user asking for it again from scratch.

## 2. Tech stack

- **Backend**: Python 3.12, FastAPI, SQLAlchemy 2.x (async, `aiosqlite`
  driver), Pydantic v2, `python-jose` (JWT), APScheduler (in-process cron
  jobs), `structlog` (JSON logs), `prometheus_client` (`/metrics`),
  `httpx` (outbound SNOW API calls), pytest + pytest-asyncio + ruff.
  Dependency management via **uv** (see `backend/pyproject.toml` /
  `backend/uv.lock`); a `.venv` is checked out at `backend/.venv`.
- **Frontend**: React 19 + TypeScript, Vite, TanStack Query (server state),
  Zustand (client state: auth session, active timezone), React Router,
  Tailwind CSS v4 (via `@theme` in `index.css` - **not** a `tailwind.config.js`,
  Tailwind v4 uses CSS-native theme declarations), FullCalendar
  (`@fullcalendar/react` + dayGrid/timeGrid/list/interaction plugins),
  `date-fns` / `date-fns-tz` for timezone-aware date math, `clsx`,
  `react-hot-toast`, JetBrains Mono font (`@fontsource/jetbrains-mono`).
- **Deployment**: Native, no containers. A single `uvicorn` process
  (started via `run.sh`) serves both the REST/WebSocket API (`/api/*`,
  `/ws`) *and* the built React app (static files + SPA-fallback route) on
  one port (`:8080` by default, override with `THANOS_PORT`). `run.sh`
  syncs backend deps with `uv sync --frozen --no-dev`, builds the frontend
  with `npm run build`, then launches uvicorn in the background with a
  pidfile (`thanos_data/thanos.pid`) for `stop`/`restart`/`status`. Data
  lives in a plain `./thanos_data/` project folder (SQLite file + logs) -
  an ordinary host directory, directly readable/backupable as your own
  user, no root or container tooling of any kind needed.

## 3. Repository layout

```
ToolBox/thanos/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI app, lifespan (DB init, seed, freeze
│   │   │                        #   sync, scheduler start), CORS, request-history
│   │   │                        #   middleware, /health, /metrics
│   │   ├── config.py            # Settings (pydantic-settings, THANOS_* env vars)
│   │   ├── database.py          # async engine/session + additive-column
│   │   │                        #   auto-migration (see section 6)
│   │   ├── security.py          # JWT create/verify, password hashing, role deps
│   │   ├── seed.py              # first-run admin user + legacy YAML data import
│   │   ├── models/              # SQLAlchemy ORM: task, recurring, freeze, todo,
│   │   │                        #   audit, user
│   │   ├── schemas/              # Pydantic request/response models (1:1 with models)
│   │   ├── routers/              # REST/WS endpoints - one file per feature area
│   │   │                        #   (tasks, recurring, freezes, todo, scripts,
│   │   │                        #   calendar, teams, notes, environment_tags,
│   │   │                        #   script_schedules, system, audit, auth)
│   │   └── services/             # business logic: recurrence_engine, script_runner,
│   │                             #   scheduler (APScheduler jobs), audit, snow_sync
│   │                             #   (ServiceNow freeze calendar),
│   │                             #   db_backup (automatic SQLite snapshots)
│   ├── tests/                    # pytest suite - run from backend/ with `.venv/bin/pytest`
│   └── scripts/                  # example shell scripts (nothing is seeded into the
│                                 #   registry - operators add their own from the UI)
├── frontend/
│   ├── public/
│   │   └── ui-config.json        # runtime-editable theme config (section 7)
│   ├── dist/                      # production build output - served directly by
│   │                              #   FastAPI (main.py mounts this if it exists)
│   ├── src/
│   │   ├── pages/                 # one file per route (Dashboard, CalendarPage,
│   │   │                          #   CalendarConfig, Freezes, Recurring, Scripts,
│   │   │                          #   TodoList, Notes, Audit, Users, Settings, Login)
│   │   ├── components/            # EnvChip, FreezeChip, TimezoneBar, TeamSwitcher,
│   │   │                          #   ScriptRunPanel, ProtectedRoute
│   │   ├── api/                   # axios client (client.ts) + TanStack Query hooks
│   │   │                          #   split per feature (hooks.ts = calendar/tasks/
│   │   │                          #   recurring/freezes/scripts, todoHooks.ts,
│   │   │                          #   systemHooks.ts)
│   │   ├── config/uiConfig.ts     # loads public/ui-config.json at startup (section 7)
│   │   ├── store/                  # Zustand: authStore (JWT/role/username),
│   │   │                          #   timezoneStore, teamStore, themeStore,
│   │   │                          #   uiPreferencesStore
│   │   ├── layout/AppLayout.tsx    # sidebar nav (grouped), TimezoneBar, <Outlet/>
│   │   └── types/                  # shared TS types + color constant tables
├── thanos_data/                     # SQLite DB + logs + pidfile (created on first run,
│                                    #   gitignored, single source of truth for state)
├── scripts/                        # host-level ops scripts (NOT the in-app Scripts
│   │                                #   registry - these are for the operator):
│   │                                #   db_backup.sh, db_restore.sh
├── run.sh                            # start/stop/restart/status/logs process manager
│                                     #   (uv + npm, no Docker - see section on deployment)
├── README.md                         # user-facing docs (features, how to run, testing)
└── .env.example
```

## 4. Data model (SQLite, one file: `data/thanos.db` inside the bind-mounted `./thanos_data/` project folder)

- **User** (`models/user.py`) — username, password hash, role
  (`viewer`/`operator`/`admin`, checked via `security.py` role dependencies).
- **EnvironmentTag** (`models/environment_tag.py`) — ordered, user-managed
  environment names + hex colors (seeded with the original 7 defaults, but
  fully editable and extendable from the Calendar Config page). This is now
  the source of truth for task/recurring environment labels and colors.
- **Task** (`models/task.py`) — a one-off release task: title, app_name,
  environment (string matching an `EnvironmentTag.name`), owner, cr_number,
  due_date, and a persisted `position` for explicit same-day ordering inside
  the calendar.
- **RecurringTask** (`models/recurring.py`) — "Release Trains" (e.g. "ATSEv2
  R14" repeating every N weeks). Creation is now intentionally slim: the
  backend auto-derives a unique `key` slug from `title_template`, `app_name`
  silently defaults to `General`, and `owner` is no longer surfaced in the UI.
  The recurrence engine still expands each train into virtual occurrences for
  any date range (not stored as individual DB rows), and per-occurrence
  overrides now include `cr_number` in addition to notes/title/status/skip.
- **FreezeWindow** / **FreezeSyncStatus** (`models/freeze.py`) — PROD/CERT
  change-freeze blackout windows pulled daily from ServiceNow (see
  `services/snow_sync.py`), plus a status row tracking last sync
  success/failure/timestamp.
- **TodoFolder** / **TodoItem** (`models/todo.py`) — personal to-do list;
  folders are now treated as a **flat top-level list model only** in the live
  app, grouped by `state` (`active`/`completed`/`archived`) and ordered by
  `position`. The legacy `parent_id` self-FK and `color` column are still
  retained in the DB/API for backward compatibility, but the frontend no
  longer offers nesting or color selection, and backend startup now
  defensively flattens any legacy nested rows by forcing `parent_id = NULL`.
  Items still have `deadline`, `done`, legacy `is_favorite`, `position`
  (drag-order), and `folder_id`. The current To-Do UI no longer surfaces
  favorites/pinning, but the column remains in the DB/API for backward
  compatibility with live rows.
- **AuditLog** (`models/audit.py`) — append-only record of mutating actions
  (who did what, when) surfaced on the Audit Log page (operator+ only).
- **ScriptRegistration** / **ScriptSchedule** (`models/script.py`) — the old
  built-in Script Registry's tables. The feature was decommissioned in
  favour of Runner (see below); the models and their DB tables are kept
  (additive-only migrations, never dropped) so historical `ExecutionLog`
  rows referencing `script_id` stay readable, but nothing can create new
  rows in `script_entries`/`script_params`/`script_schedules` any more —
  `routers/scripts.py` was gutted down to just the shared run-log
  WebSocket, and `routers/script_schedules.py` was deleted outright.

**Logging.** Two files, deliberately separate. `logs/thanos.log` is the
structured JSON log (one line per request plus scheduler/backup events),
attached in `main.py` to the **root** stdlib logger via a
`RotatingFileHandler` and therefore size-bounded. Attaching it to a named
`"thanos"` logger instead is wrong and was caught in review: only `main.py`
binds `structlog.get_logger("thanos")`, while the other twelve modules call
`structlog.get_logger()` unnamed, which resolves to per-module loggers —
their records would reach no handler at all and be silently dropped.
`logs/app.log` is separate and holds only what `run.sh` captures from
stdout (uvicorn banner, unhandled tracebacks); it must stay a different
file from the rotating one, because the shell's `O_APPEND` descriptor and
the handler's rename-and-recreate cycle cannot share an inode safely.
`run.sh` sets `THANOS_LOG_CONSOLE=false` and `--no-access-log` to keep
`app.log` from growing with traffic.
- **GitCredential** / **GitRepo** / **RepoScript** (`models/git.py`) — the
  repo-backed script runner ("run code straight from GitHub"). A
  `GitCredential` is one user's PAT for one host, stored Fernet-encrypted
  (`services/secrets.py`, key derived from `settings.secret_key` via HKDF)
  and **never returned by any endpoint** — only `configured` + the last 4
  chars. `GitRepo`/`RepoScript` use the **Notes sharing model** (`user_id`
  personal, optional `team_id` shared with editors of that team), *not* the
  script-registry model. Execution goes through
  `services/repo_runner.py` (the security surface: sandbox, rlimits, env
  allowlist, path containment, redaction) orchestrated by
  `services/repo_run_service.py`, and reuses the built-in runner's run
  lifecycle so runs share the same `run_id`, WebSocket, concurrency budget
  and `ExecutionLog` history.

  **Both runners are shell-only.** The registry's `kind: "python"` (which
  imported a callable into the Thanos process) and the repo runner's
  eight-interpreter `RUNTIMES` registry are both gone; every entry point is
  handed to `bash`, and a script wanting Go/Node/a specific Python installs
  it itself in its first line. One execution path means one place that
  enforces timeouts, rlimits, redaction and staging. Legacy `kind='python'`
  rows fail validation rather than being reinterpreted; the columns survive
  because `_add_missing_columns` only ever *adds*.

  `services/stages.py` implements Jenkins-Blue-Ocean-style staging for the
  repo runner: `# [STAGE] name` lines are rewritten **in place in the
  disposable checkout** into `printf` of an internal marker — one line in,
  one line out, so line numbers and `$0` survive — and the script still runs
  as a single bash process so state carries across stages. Guarded by
  heredoc tracking and `bash -n`; either failing discards the rewrite and
  runs the original. `RepoScript.flow_json` caches only the stage *names*,
  refreshed on every run and by `POST /api/git/scripts/{id}/flow`;
  `ExecutionLog.stages` holds the per-run timeline. Not implemented for the
  script registry, whose scripts live on disk and are not disposable, so
  rewriting them in place would be unsafe.

  `UserSecret` is a named, Fernet-encrypted value injected into a run as an
  environment variable (the GitHub Actions model). It uses the same Notes
  sharing rule, is **never returned by any endpoint** (metadata only), and
  is redacted from all run output by `repo_runner.redact`. **This is the one
  model in Thanos with no admin override at all** — not read, not edit, not
  delete, not share (404, never 403). "Manage but not read" is not a
  boundary: replacing a value with a known one reads it back out of the next
  run's environment. See `services/user_secrets.py`'s `EDITOR_ROLES` comment
  and `routers/git.py`'s `_get_secret_or_404` / `_assert_secret_shareable`
  before adding one.

  `RepoScriptSchedule` is a cron schedule for a runner script, held
  separately from `ScriptSchedule` because that model's `script_name` is a
  real FK. Its `user_id` is the identity the scheduled run executes as, and
  is therefore a security boundary, not bookkeeping.

  `ExecutionLog` carries `repo_script_id` and `run_owner_id` (both plain
  nullable integers, *not* FKs, so an audit record outlives the thing it
  ran). `repo_script_id` is what separates runner runs from built-in ones —
  the two retention jobs in `scheduler.py` filter on it and **must stay
  disjoint**, or one will start eating the other's history.

  User-facing name: this feature is called **"Runner"** in the UI
  (`/runner`, `frontend/src/pages/Runner.tsx`). The API paths remain
  `/api/git/...` and the models keep their `Repo*`/`Git*` names.

  **`finished_at IS NULL` means "this run is still executing."** A runner
  run's row is INSERTed when the run starts (so it has a job number, can be
  listed live and can be cancelled) and UPDATEd when it ends. The row
  therefore spends the whole run holding its column defaults — `success =
  False`, `returncode = -1`, `duration_s = 0` — which are indistinguishable
  from a genuine failure. Consequences that must never be undone:
    - Every aggregate and every delete over runner runs goes through
      `runner_stats._FINISHED_RUNNER_RUN`, and the retention job in
      `scheduler.py` carries the same `finished_at.isnot(None)` filter.
      Without them the admin report counts live runs as failures and
      retention deletes rows whose finalizer then updates nothing.
    - `ExecutionLog.id` **is** the job number. Do not add a separate counter.
    - `reconcile_interrupted_runs()` runs once in `lifespan`, before the
      scheduler starts, and is only safe there: at that instant no run of
      this process exists, so every unfinished row belongs to a previous
      one. Calling it anywhere else would close out live runs.
    - Built-in (registry) runs still persist once, at the end, but stamp
      `finished_at` too, so the rule holds for every row in the table.

No Alembic — see section 6 for how schema changes are handled instead.

## 5. Key flows / where to make common changes

- **Add a new release-task field**: `models/task.py` → `schemas/task.py` →
  `routers/tasks.py` → `frontend/src/types/index.ts` (type) →
  `CalendarPage.tsx`'s `EntryModal` / create-task modal. There is no longer a
  standalone Tasks page; the calendar is the single task-management UI.
- **Add/modify a Release Train (recurring) rule**: `services/recurrence_engine.py`
  is the single source of truth for how occurrences are generated/labeled;
  `routers/recurring.py` + `Recurring.tsx` are thin CRUD/UI layers on top.
- **Freeze calendar sync**: `services/snow_sync.py` hits the ServiceNow API
  (`GET` against a Table API endpoint derived from the `cmn_schedule_blackout_list`
  UI URL the user originally gave us - see git history / README if the SNOW
  endpoint ever needs re-deriving) using `THANOS_SNOW_API_USERNAME`/
  `THANOS_SNOW_API_PASSWORD` from `.env`. Only PROD and CERT freeze types are
  kept (everything else filtered out) per explicit user request. Runs once
  at startup + daily via APScheduler (`services/scheduler.py`,
  `snow_sync_hour_utc` in config, default 05:00 UTC).
- **Scripts page — decommissioned.** The built-in Script Registry
  (`routers/scripts.py`, `routers/script_schedules.py`, `pages/Scripts.tsx`)
  was removed in favour of Runner, which covers the same ground (run a
  shell script, attach it to a task/train, schedule it on a cron) with a
  GitHub-backed source of truth instead of files living on the server.
  `Task.script_ref` / `RecurringTask.script_ref` now store a Runner
  `RepoScript.id` (as a string) instead of a registry script name — no
  schema change was needed since neither field was ever validated
  server-side. `/scripts` and `/repo-scripts` both redirect to `/runner`
  in the frontend router for old bookmarks. The only piece of the old
  router kept alive is the `/api/scripts/ws/runs/{run_id}` WebSocket
  (`routers/scripts.py` is now just that one route) — Runner's frontend
  hook (`useRunLogStream.ts`) is hardcoded to that exact path, and moving
  it would gain nothing while risking a client/server mismatch mid-deploy.
  `services/script_runner.py` was likewise split: shared run-lifecycle/
  pub-sub plumbing stayed (Runner's `repo_run_service.py` depends on it),
  registry-only execution code (`validate_entry`, `_run_shell`, `execute`,
  etc.) was deleted.
- **Calendar page** (`CalendarPage.tsx`) is the flagship view - FullCalendar
  wrapped with: environment-colored task events driven by live
  `/api/environment-tags` data, PROD/CERT freeze-day badges (small pill
  buttons, not a full-cell background wash), click-a-day-to-create via the
  simplified title/CR/date/script modal, drag-to-reschedule, explicit
  same-day ordering via persisted `Task.position`, and click-a-task-to-edit
  directly (no separate view-then-edit step). See section 9 for
  calendar-specific gotchas before touching this file.
- **To-Do List** (`TodoList.tsx`) — Microsoft To Do-style split view with a
  **flat** sidebar model: an always-present virtual **My Day** smart view at
  the top, collapsible Active/Completed/Archived list groups underneath,
  subtle matte-grey selected-row styling, a bottom `+ New list` affordance,
  large selected-list header with a compact overflow menu, active tasks above
  an in-place collapsible `Completed (N)` section, and a right-docked detail
  flyout for editing title/due-date/notes. The task quick-add row now lives
  at the **bottom** of the task list and includes a native
  `datetime-local` picker, but the backend still persists only the **date**
  portion of that value to keep deadline behavior aligned with the existing
  date-only `TodoItem.deadline` schema and “Today/Tomorrow” logic. Folder
  colors and nested sub-lists were deliberately removed from the UI. The old
  to-do-only global search launcher (`/api/todo/search`), Pinned/favorite UI,
  Due Today widget, and `/` shortcut were explicitly removed from the
  frontend; only `n` (focus add-task input in a real list view) and `Esc`
  remain as page shortcuts.
- **Links** — this page/feature (folder-tree UI, then later a mind-map/graph
  visualization) was **fully removed** per explicit user request. Backend
  `models/link.py`, `schemas/link.py`, `routers/link.py`,
  `scripts/migrate_link_folder_tree.py`, and its tests are deleted; the
  `link_categories`/`link_entries` SQLite tables are dropped on backend
  startup for any existing on-disk DB via `_drop_removed_link_tables()` in
  `database.py`. Frontend `pages/Links.tsx`, `pages/linksUtils.ts`,
  `api/linkHooks.ts`, `types/links.ts`, the `/links` route, and the
  `@xyflow/react`/`d3-hierarchy`/`@types/d3-hierarchy`/`lucide-react`
  dependencies are deleted/uninstalled. `App.tsx` now has a catch-all
  `<Route path="*" element={<Navigate to="/" replace />} />` so any stale
  `/links` bookmark redirects to the Dashboard instead of rendering blank.
- **Dashboard** (`Dashboard.tsx`) — landing page; combines
  `useSystemStatus`/`useSystemHistory` (backend health/uptime/memory/
  counts/backup status - `routers/system.py`) with "due today" pulled from
  both the Calendar and the To-Do List. This replaced an earlier, simpler
  "Today" page per user request ("remove the Today section, add a page
  with health of the application").
- **Nav** (`layout/AppLayout.tsx`) — three groups: `TOP_NAV` (Dashboard),
  collapsible `RELEASE_OPS_NAV` (Calendar/Calendar Config/Freezes/Release
  Trains/Scripts - grouped together as one cohesive workflow), `BOTTOM_NAV`
  (To-Do/Audit/Users). Sidebar pin state and the Release-Ops group's
  open/closed state both persist to `localStorage`.

## 6. Schema migrations (no Alembic - deliberate, for now)

> **Adding a new model?** Register it in `app/models/__init__.py`. `init_db`
> imports that package explicitly for its side effect of registering every
> mapper on `Base.metadata`; without the entry there, `create_all` only sees
> the models some already-imported router happened to pull in, and your
> table is silently never created.

`database.py`'s `init_db()` calls `Base.metadata.create_all()` (creates
missing *tables*) and then `_add_missing_columns()` — a hand-rolled,
SQLite-specific helper that diffs `PRAGMA table_info(...)` against the ORM
model's columns for every table that **already exists**, and issues
`ALTER TABLE ... ADD COLUMN` for anything missing, inferring a `DEFAULT`
from the column's Python-side default where possible. This exists because
`create_all()` alone does nothing for a table that predates a new column
(e.g. `TodoFolder.state` was added after some users already had folders in
their DB) - without this helper, an old on-disk `thanos.db` would start
500-ing on first read of that table instead of transparently picking up the
new column. **Only additive column changes are handled** - column
renames/type changes/drops still need a real migration path (write one-off
migration code in `init_db()` or, if the schema keeps evolving a lot,
finally introduce Alembic). This is intentionally simple because the
schema evolves rarely and append-mostly for this single-operator app - it
is not a general-purpose migration framework.

**Whenever you add a new column to an existing model, you don't need to do
anything extra** - `_add_missing_columns()` picks it up automatically on
next backend startup. You only need custom migration code for anything
beyond "add a nullable/defaulted column". Example: the (now-removed) nested
Links tree and the To-Do folder tree both needed a one-off table rebuild
helper in `init_db()` so legacy SQLite files could gain a real
self-referential `parent_id` foreign key, while simple additive fields like
`TodoItem.is_favorite` still ride the generic auto-column path.

## 7. The runtime UI config system (colors + font sizes, no rebuild needed)

`frontend/public/ui-config.json` is fetched once at app startup
(`frontend/src/config/uiConfig.ts`, called from `main.tsx` before the first
render) and applied as CSS custom properties directly on `<html>`. This
works because:

- Every color in the app is a Tailwind v4 `@theme` variable declared in
  `index.css` (e.g. `--color-thanos-arc`), and every Tailwind utility class
  that uses it (`bg-thanos-arc`, `text-thanos-arc`, ...) just references
  that CSS variable at the point of use. Setting the *same variable name*
  as an inline style on `<html>` from JS overrides the stylesheet value
  (inline styles win the cascade) - so editing a color in `ui-config.json`
  re-colors every single place that token is used, app-wide, for free.
- A handful of font-size knobs (`--cfg-font-root`, `--cfg-font-heading`,
  `--cfg-font-nav`, `--cfg-font-calendar-event`, `--cfg-font-freeze-badge`)
  are referenced with a fallback (e.g. `font-size: var(--cfg-font-root, 16px)`)
  directly in `index.css`. `--cfg-font-root` is set on `<html>` itself, so
  since every Tailwind `text-*` utility is rem-based, that one knob
  proportionally scales almost the entire app's type in one edit.

**Live-editable note**: `backend/app/main.py`'s `/ui-config.json` route
always reads directly from the *source* file at
`frontend/public/ui-config.json` (not the built `dist/` copy), so an
operator can edit the file on the host and just refresh the browser - **no
rebuild, no restart needed**. If the file is missing/unreachable/malformed,
`applyUiConfig()` fails silently and the built-in `index.css` defaults are
used - it's impossible to "brick" the UI by editing this file badly.

**To add a new configurable knob**: pick/invent a CSS variable name,
reference it with a fallback somewhere in `index.css` (or inline style),
add the matching key + a short `_note` to `ui-config.json`, then map
`config key -> CSS variable name` in the `COLOR_VAR_MAP`/`FONT_VAR_MAP`
objects in `uiConfig.ts`. That's the entire pattern.

**Runtime note for host-side shell scripts**: Thanos runs natively as
whatever user starts `./run.sh` - it *is* the host user process, so it
automatically inherits `~/.config/gcloud` and the real ToolBox script
paths with zero extra configuration (no bind-mounts, no `CLOUDSDK_CONFIG`
override, no uid/gid matching needed - this was all Docker-only
bookkeeping that's simply gone now). Scripts registered with their real
absolute host path just work.

## 8. (Removed) Bookmark import + tree migration

> This entire section describes a feature that **no longer exists**. The
> Links page (and its backend `LinkCategory`/`LinkEntry` models,
> `import_bookmarks.py`, `migrate_link_folder_tree.py`) was fully removed
> per user request - see the note in section 1. Left here only as
> historical context in case something similar is ever rebuilt from
> scratch; none of the file paths below exist anymore.
>
> `backend/scripts/import_bookmarks.py` used to parse a Netscape-format
> bookmarks HTML export using `html.parser.HTMLParser` with a folder-path
> stack, landing imported bookmarks in a flattened form first (category
> names like `ATSE / GCP / MIG`), then `migrate_link_folder_tree.py`
> converted that into a real nested `parent_id` tree.

## 9. Calendar-specific gotchas (read before touching `CalendarPage.tsx`)

- **Flexbox height-collapse**: a flex child using `height="100%"`
  (FullCalendar) inside a `flex-1` container needs `min-h-0` on ancestors -
  flex items default to `min-height: auto` (content-sized), which silently
  prevents proper shrink/grow. However, per the latest round of feedback,
  the calendar was changed to **`height="auto"` with `dayMaxEvents={false}`**
  instead of a fixed-height/`+N more` layout - the whole page now grows
  vertically to fit every event and the outer `<main>` scroll container
  (in `AppLayout.tsx`) handles overflow, rather than the calendar itself
  scrolling internally. Don't reintroduce a fixed viewport height/event cap
  without checking with the user first - "I'm okay if the calendar drops
  below screen and we scroll, maximum readability is the priority" was
  explicit.
- **FullCalendar's `dateClick` isn't stopped by React's `stopPropagation()`**:
  FullCalendar attaches its own native click listener on the day cell, which
  still fires even if a nested button's React synthetic event calls
  `stopPropagation()` (that only stops React's synthetic bubbling, not
  FullCalendar's separately-attached native listener). The robust fix,
  applied in both the freeze-badge `onClick` handlers *and* `onDateClick`
  itself, is two-layered: (1) the badge's own `onClick` calls
  `e.nativeEvent.stopImmediatePropagation()` in addition to
  `e.stopPropagation()`, and (2) `onDateClick` independently checks
  `info.jsEvent.target.closest(".freeze-day-btn")` and returns early. Keep
  both layers if you touch this again - this exact bug (clicking a freeze
  badge also opening the "new task" modal) recurred across multiple rounds
  before both layers were in place; a small/hard-to-hit button hit target
  made it worse, so the badge's CSS padding/min-height was also enlarged.
- **CR number is deliberately NOT shown on the calendar tile** (`renderEvent`)
  - only the task title, to save horizontal space. It's still shown in the
  detail/edit modal and the native hover tooltip (`eventDidMount`). Recurring
  occurrences now also carry per-date CR numbers via `OccurrenceOverride`.
  Don't re-add CR text to the tile without checking with the user.
- Freeze windows are shown **only** via the small per-day badge buttons
  (`.freeze-day-btn`) - there is deliberately no full-cell background wash
  event anymore (`dayCellClassNames` is a no-op kept as a hook point). This
  was explicitly removed per user feedback ("remove the red background for
  cells with freeze, buttons at top is enough").
- Environment colors are **no longer backed by static `.task-event.env-*`
  assumptions**. Tag names/colors are now dynamic, so calendar event chips use
  inline colors derived from `/api/environment-tags`, and any new UI that needs
  an environment list should fetch that endpoint rather than importing a fixed
  `ENV_ORDER` table.

## 10. Concurrent background-agent risk pattern (recurring across rounds)

This project's To-Do List (and, historically, the now-removed Links page)
were largely built by long-lived background agents that get re-briefed
each round via `write_agent` rather than re-spawned, so they retain full
context. Two recurring risks observed across multiple rounds of this:

1. An agent instructed to avoid a shared file may still **recreate a
   previously-deleted workaround file** (e.g. a module-augmentation `.d.ts`
   shim reintroducing a field that was explicitly removed) despite being
   told not to, if its own code still references the old shape. Always
   re-audit the full changed-file list after each agent turn rather than
   assuming a previously-fixed landmine won't recur.
2. Two agents working in the same window can **touch a file outside their
   declared scope** (e.g. one feature-focused agent once edited
   `TodoList.tsx` while working on an unrelated page) or leave broken
   imports behind. Always re-run `tsc -b` / `pytest` fresh after each round
   rather than trusting an agent's self-reported "clean" result - collisions
   between two agents' concurrent edits can silently break something after
   the fact even if each agent's own diff looked fine in isolation.

## 11. Backups & moving the database to another machine

The entire app's data - tasks, folders, freeze history, users, audit
log - lives in **one SQLite file** (`./thanos_data/thanos.db`, a plain
project-directory folder - directly readable/copyable by the host user, no
root or container tooling of any kind needed). This is deliberately simple
(see `config.py`'s comment on `database_url`) for a single-operator/small-
team tool. Two layers of protection:


- **Automatic daily snapshot**: `services/db_backup.py`'s `run_backup()` is
  scheduled via APScheduler at 02:30 UTC daily (`services/scheduler.py`),
  using SQLite's `VACUUM INTO` - a single atomic statement producing a
  clean, consistent copy even while the app is live and being written to.
  Snapshots land at `data/backups/thanos-<timestamp>.db` inside `./thanos_data/`,
  with only the most recent 14 kept (older ones auto-pruned). Latest backup
  age/count is surfaced on the Dashboard (`/api/system/status`'s
  `db_backup` field).
- **Manual backup/restore + moving to a new machine**:
  `scripts/db_backup.sh` (pulls a fresh `VACUUM INTO` snapshot directly from
  `thanos_data/thanos.db` to `backups/`, plain `python3`/`sqlite3`, no
  Docker indirection) and `scripts/db_restore.sh <file>` (stops Thanos via
  `./run.sh stop`, copies a backup file in as `thanos_data/thanos.db`,
  restarts via `./run.sh start`) - see README's "Backing up / moving the
  database" section for the exact commands. To move Thanos to a brand-new
  machine: run `db_backup.sh` on the old one, copy the resulting file over,
  start Thanos fresh on the new machine (`./run.sh start`), then
  `db_restore.sh <copied-file>`.

## 12. Testing & verification checklist

- Backend: `cd backend && .venv/bin/pytest -q` (should be fully green) and
  `.venv/bin/ruff check .` (should be clean). Test count grows over time -
  check the latest number in README rather than trusting a stale count
  here.
- Frontend: `cd frontend && npx tsc -b` (must be clean - this project has
  no separate lint step beyond TypeScript's own strictness) and
  `npm run build` (Vite production build - watch for chunk-size warnings,
  currently expected/acceptable at this app's size, not an error).
- End-to-end: Playwright is a frontend devDependency
  (`frontend/node_modules/.bin/playwright` - **must** run scripts from
  inside `frontend/`, not the repo root, or `require('playwright')` won't
  resolve). Login flow: `POST /api/auth/login` is multipart form-data
  (`-F "username=admin" -F "******"`), not JSON. Login page
  inputs don't have `type`/`name` attributes - use positional
  `page.$$('input')` indexing in ad-hoc test scripts, not attribute
  selectors. The frontend's `package.json` has `"type": "module"`, so any
  ad-hoc Node test script must use `.cjs` extension (not `.js`) for
  `require()`-based Playwright scripts, or use `import` syntax instead.
  Clean up any ad-hoc verification scripts after use - don't leave them in
  the repo.
- Headless Chromium in this environment lacks an emoji font, so any emoji
  icons used elsewhere in the UI render as tofu/box glyphs in Playwright
  screenshots - this is a **test-environment artifact only**, not an app
  bug; real browsers on real machines render emoji fine.
- There is real user data in the `./thanos_data/` folder (genuine tasks,
  folders) - never wipe/reset that folder
  without being certain that's intended. When testing destructively,
  prefer pytest's isolated `tmp_path`-based SQLite fixture (see
  `tests/conftest.py`) over touching the live container's data.

## 12b. Deployment modes (server vs local)

`./run.sh start --local` runs the same application as `--server` with the
multi-user parts switched off. **Local mode is a switch, not a fork.** There
is one codebase, one schema and one set of components; every difference is a
flag. If you find yourself writing a second implementation of something "for
local mode", stop - that is the thing this design exists to prevent, and it
is what makes a local database restorable onto a server and vice versa.

- **`backend/app/features.py` is the single source of truth.** It holds the
  `DeploymentMode` enum, the `Feature` enum (`user_management`, `teams`,
  `audit_log`, `sharing`) and an explicit `_ENABLED` matrix. Server enables
  all four; local enables none. `current_mode()` reads `settings.mode` **at
  call time**, which is what makes `monkeypatch.setattr(settings, "mode",
  "local")` work in tests.
- **The frontend never keeps its own copy of the matrix.** It calls the
  public `GET /api/system/config` via `useDeploymentConfig()` and derives
  everything from the `features` array. Do not add a `mode === "local"`
  check in a component that really means "is feature X on".
- **`useFeature()` returns `true` while the config request is in flight.**
  This is deliberate and must not be "fixed" to a deny-by-default. These
  flags don't guard access (the API returns 404 for a disabled feature
  regardless of what the UI thinks) - they decide whether team-scoped
  behaviour applies. `CalendarPage` computes
  `canEdit = teamsEnabled ? selectedTeam.can_edit : true`, so a momentary
  `false` would hand every viewer edit affordances on every page load in
  server mode.
- **Disabled features are refused at the API with 404**, via
  `security.require_feature(...)`. 404 rather than 403 because in local mode
  Users and Teams don't exist as concepts at all.
- **Never gate `POST /api/auth/login`, `GET /api/auth/me`,
  `/api/auth/me/preferences` or `PATCH /api/auth/me/password`** - gating any
  of them locks the single local account out of its own install.
- **Local defaults**: `seed.ensure_local_workspace()` provisions one hidden
  `Team(key="local") -> App("General") -> Release("Default")`, and the task
  and recurring routers fall back to it when the client sends no `team_id`.
  Server mode still rejects a missing `team_id` with 422. Both helpers are
  no-ops in server mode and are called from `lifespan` **before** the
  membership helpers, which iterate over the teams that exist when they run.
- **`.env` is authoritative for the local password**
  (`seed.sync_local_admin_password`), because a laptop install has no second
  admin to perform a reset. A forced reset also sets `sessions_valid_from`.
- **Isolation between modes is a safety property, not a convenience**:
  separate data directory (`thanos_data_local/`), separate default port
  (8081) driven by a separate variable (`THANOS_LOCAL_PORT`, so a server
  `.env` pinning `THANOS_PORT` cannot pull local mode onto 8080), and a
  loopback-only bind. `run.sh`'s `kill_stray_port_listener` additionally
  refuses to signal a process belonging to the other mode. Don't collapse
  these - `stop` kills stray listeners on its own port, so a shared port
  would mean `stop --local` could kill the shared server.
- **`gcloud storage` everywhere** - the whole bucket surface shells out
  to `gcloud storage`. The binary comes from `settings.gcloud_path`
  (`THANOS_GCLOUD_PATH`); legacy path variables from before that switch
  are ignored. `--quiet` is a **global** flag and must precede the surface
  name; the legacy `-q` short form is not accepted at all.
- **Bucket backup railguards** (`services/cloud_backup.py`): local mode
  ignores the `THANOS_CLOUD_BACKUP_*` env defaults entirely and starts
  disabled/unset; `_guard_first_push` refuses a first push into a folder
  that already holds Thanos archives; `cloud_backup_state.claimed_uri`
  records the destination this deployment owns, is cleared when an admin
  repoints the bucket, and is backfilled **once** by
  `database._backfill_new_column` (not lazily on read - a lazy backfill
  can't tell "predates the column" from "just deliberately cleared", and
  would silently disarm the guard). `_reclaim_after_restore` switches
  scheduled pushes off in local mode after a pull.
- **Per-user bucket sync** (`services/user_sync.py`, `routers/user_cloud.py`,
  `models/user_sync.py`): the per-*user* counterpart to the admin backup,
  so somebody can move their own data between a local copy and the shared
  server. Distinct concerns, deliberately not merged: `cloud_backup` ships
  the whole database and is admin-only; `user_sync` ships one person's
  notes/to-dos plus the calendar data of teams they can **edit** (viewers
  excluded on purpose - read access is not a licence to export), as
  gzipped JSON under a `thanos-user-` prefix.
  - `effective_destination()` is the **only** place the destination is
    decided: the user's own bucket if they set one, otherwise a folder
    under the admin bucket whose name is *derived from the username*
    (`user_folder()`), never supplied by the caller - that is what stops
    one account aiming its sync at another's folder. Every route is scoped
    to `me` with no path parameter naming a user, for the same reason.
  - **Import is a merge and only ever a merge**: never updates, never
    deletes, matches on natural keys (note title+created_at, folder path,
    task release+title+due date) because the two installs allocate row ids
    independently. Re-running a pull is a no-op - locked in by
    `test_pulling_the_same_archive_twice_changes_nothing`.
  - A pulled team that doesn't exist here, or that the user may only read,
    is **skipped and named** in `skipped_teams` rather than being invented
    or silently dropped. Personal data still lands regardless.
  - `cloud_backup.parse_ls_long()` takes optional `name_pattern`/
    `latest_name` so both prefixes share one parser; the defaults preserve
    the original full-backup behaviour.
  - `scheduler.user_sync_job` (3-hourly) pushes opted-in users one at a
    time; one bad bucket URI must not stop the rest of the sweep.

## 13. Standing constraints (do not violate)

- **Never break server mode while working on local mode.** The whole
  pre-existing backend test suite must keep passing unmodified; if a test
  needs changing to accommodate a local-mode change, that is a signal the
  change altered server behaviour.
- **Never run any `git` command** in this repo as part of agent work -
  the user manages git themselves. This has been an explicit, repeated
  instruction across many rounds.
- The user has granted **full autonomy** to make UI/UX/architecture
  decisions ("you are free to use everything... surprise me") - err on the
  side of shipping a complete, polished solution rather than asking
  permission for routine implementation choices, but do ask if a change is
  genuinely ambiguous or destructive (e.g. "should I delete this data").
- This app is intended to eventually be shared at an organization level -
  keep that bar in mind for anything UI-facing: no placeholder-looking
  states, no inconsistent button styling, no leftover "demo"/neon
  aesthetics (the settled visual direction is a desaturated **matte dark
  theme** - see `index.css`'s `@theme` block and the `.thanos-btn*` shared
  button primitives - avoid glow/gradient/neon effects going forward unless
  explicitly requested again).
- **Single-uvicorn-worker assumption**: the login brute-force lockout
  (`app/security.py`'s `_login_failures`) and the in-process request-history
  sparkline (`main.py`'s `request_history`) are both plain in-memory state,
  correct only because `run.sh` always launches exactly one uvicorn worker
  against one SQLite file. If this ever needs multiple worker processes
  (e.g. after a Postgres migration), both of these need to move to a
  shared store (Redis/DB-backed) first - don't add `--workers N` to run.sh
  without also fixing that.
- **Password minimum is 8 characters**, enforced identically in
  `create_user`/`update_user`/`change_own_password` via
  `security.MIN_PASSWORD_LENGTH` - don't let a new endpoint reintroduce a
  weaker or unvalidated path.
- **`_check_production_config()` in `main.py`** hard-refuses to start with
  the placeholder `THANOS_SECRET_KEY` when `THANOS_ENVIRONMENT=production` -
  don't relax this to a warning; a leaked-by-default signing key is a
  full auth bypass for every install still using it.
