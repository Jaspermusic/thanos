"""Application configuration - all runtime knobs come from environment
variables (with sane local defaults), so this is container/12-factor ready.
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
# All persistent runtime data (DB, logs) defaults into <repo_root>/thanos_data
# - the same folder run.sh documents as "the only place your data lives" and
# expects the whole app to be portable to just by deleting. Previously these
# defaulted into backend/data/ instead, which meant any invocation that
# didn't go through run.sh's env-var overrides (a bare `uv run uvicorn`, a
# misconfigured service manager, etc.) would silently read/write a *second*,
# un-deleted copy of the database there - exactly why data could reappear
# after wiping thanos_data/. Keeping the correct location as the hardcoded
# default (not just relying on THANOS_DATABASE_URL/THANOS_LOGS_DIR being set)
# means there's only ever one real data directory regardless of how the
# process is launched.
DATA_DIR = BASE_DIR.parent / "thanos_data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="THANOS_", env_file=".env", extra="ignore")

    # --- Core ---
    app_name: str = "Thanos"
    environment: str = "development"  # development | staging | production
    debug: bool = False

    # Deployment mode: "server" (shared, multi-user - the default) or
    # "local" (single-account copy on someone's own machine). Set by
    # `./run.sh start --local`. See app/features.py for what actually
    # differs; the schema is identical either way, so a database can move
    # between the two. Anything unrecognised falls back to "server", which
    # is the safe direction because it enables more access control.
    mode: str = "server"

    # --- Database ---
    # SQLite by default for zero-friction local/dev use. In production, point
    # this at Postgres, e.g. postgresql+asyncpg://user:pass@host/db - no code
    # changes needed since we use SQLAlchemy's async engine abstraction.
    database_url: str = f"sqlite+aiosqlite:///{DATA_DIR / 'thanos.db'}"

    # --- Auth ---
    # These two placeholder values are checked against at production startup
    # (see main.py's `_check_production_config`) - keep DEFAULT_SECRET_KEY /
    # DEFAULT_SEED_ADMIN_PASSWORD there in sync if these ever change.
    secret_key: str = "CHANGE_ME_IN_PRODUCTION_use_a_real_random_secret"
    access_token_expire_minutes: int = 60 * 12  # 12 hours
    algorithm: str = "HS256"

    # --- Seed admin (first-run only, ignored if any user already exists) ---
    seed_admin_username: str = "admin"
    seed_admin_password: str = "changeme123"

    # --- Script execution ---
    scripts_dir: Path = BASE_DIR / "scripts"
    logs_dir: Path = DATA_DIR / "logs"
    quarantine_dir: Path = DATA_DIR / "quarantine"
    script_timeout_seconds: int = 600

    # --- Structured application log rotation ---
    # The backend writes its own structured JSON log (the per-request lines
    # that are the real growth driver) to a *separate* file from the
    # `app.log` that run.sh captures stdout into. Two independent writers
    # on the same file would break rotation (see run.sh's O_APPEND fd vs.
    # RotatingFileHandler's rename-and-recreate cycle), so the filenames
    # must differ. cleanup_old_logs already excludes this name pattern from
    # its *.log sweep (`_is_run_log` only matches `_{unix_ts}.log`).
    log_file: str = "thanos.log"
    log_max_bytes: int = 20 * 1024 * 1024  # 20 MB per file
    log_backup_count: int = 5  # keep 5 rotated copies (~100 MB ceiling)
    # When true, structured log lines are *also* printed to stdout (useful
    # for `uv run uvicorn` during development, where there is no shell
    # redirect). When false — the default for production — only the file
    # handler is active, so run.sh's `>> app.log` redirect receives just
    # the uvicorn startup banner and unhandled tracebacks (low-volume,
    # effectively bounded), and `./run.sh logs` keeps working.
    log_console: bool = True
    # Ceiling on simultaneously running scripts. Each run is a real
    # subprocess (often spawning gcloud/kubectl children of its own), so
    # without a limit a stuck schedule or an impatient double-click can
    # spawn processes until the box runs out of memory or PIDs and takes
    # the whole app down with it. Extra runs queue and start as slots free
    # up rather than being refused.
    script_max_concurrent_runs: int = 5
    # Hard caps on how much output one run may accumulate in memory, in the
    # database, and in the replay backlog. A script that accidentally cats
    # a binary or tails a busy log can otherwise produce gigabytes inside
    # the timeout window. Output past the cap is dropped with a clear
    # marker - the process keeps running, and its exit status is still
    # recorded truthfully.
    script_max_output_lines: int = 20_000
    script_max_output_chars: int = 2_000_000

    # --- Frontend static serving (native/no-Docker mode) ---
    # When this directory exists (i.e. `npm run build` has been run - see
    # run.sh), the backend serves the built React app itself: static assets
    # under /assets, and a catch-all SPA fallback for client-side routes.
    # This means Thanos is a single process on a single port with no nginx/
    # Docker/reverse-proxy required. If the directory doesn't exist (e.g.
    # plain `uv run uvicorn app.main:app --reload` during frontend-less
    # backend dev, or in CI/tests), this feature is silently skipped and the
    # backend behaves as a pure API - see main.py.
    frontend_dist_dir: Path = BASE_DIR.parent / "frontend" / "dist"
    # ui-config.json is served from its *source* location (not the dist/
    # copy) so operators can edit colors/font sizes and just refresh the
    # browser, with no rebuild - see config/uiConfig.ts's docstring.
    ui_config_path: Path = BASE_DIR.parent / "frontend" / "public" / "ui-config.json"

    # --- CORS ---
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8080", "http://localhost:3000"]

    # --- Off-site (GCS bucket) backup ---
    # These are only the *initial* values: on first boot they seed the
    # singleton `cloud_backup_state` row, and from then on the admin owns
    # them from the Admin page (see services/cloud_backup.py). That split
    # is deliberate - a brand new server must be able to reach the bucket
    # before anyone has logged in (that's the whole point: clone the repo,
    # boot, pull the data back), but day-to-day changes shouldn't require
    # editing .env and restarting the process.
    cloud_backup_enabled: bool = True
    # Empty by default on purpose: a fresh clone (by anyone, anywhere) must
    # not silently start trying to push its data to this project's own
    # bucket. `cloud_backup_job`/`sync_cloud_backup_job` already treat an
    # empty bucket_uri as "disabled", so leaving this blank is completely
    # safe - offsite backup simply stays off until an operator sets
    # THANOS_CLOUD_BACKUP_URI (or configures it from the Admin page).
    cloud_backup_uri: str = ""
    cloud_backup_interval_hours: int = 3
    # 56 archives = 7 days of history at the default 3-hour cadence.
    cloud_backup_keep: int = 56
    cloud_backup_timeout_seconds: int = 900
    # Resolved via PATH by default. Set to an absolute path if the service
    # account running Thanos has a different PATH than an interactive shell
    # (a very common cause of "works when I run it by hand" backup
    # failures under systemd).
    #
    # Bucket access uses the `gcloud storage` surface. If an old .env still
    # sets a legacy path variable from before that switch it is now ignored
    # (extra="ignore" above) - point THANOS_GCLOUD_PATH at the `gcloud`
    # binary instead.
    gcloud_path: str = "gcloud"

    # --- ServiceNow freeze/blackout calendar sync ---
    # Blank by default - freeze sync is separately gated on both
    # `snow_api_username`/`snow_api_password` being set (see
    # services/snow_sync.py), so an unconfigured install never dials a
    # SNOW instance at all. Point THANOS_SNOW_BASE_URL at your own instance
    # when you set credentials, e.g. https://yourcompany.service-now.com.
    snow_base_url: str = ""
    snow_api_username: str = ""
    snow_api_password: str = ""
    snow_sync_enabled: bool = True
    snow_sync_hour_utc: int = 5  # daily cron hour (UTC) the background sync runs at
    snow_sync_timeout_seconds: int = 30

    # --- Retention ---
    # How long to keep audit_log rows before the nightly retention job prunes
    # them. A year keeps plenty of history for compliance reviews while
    # preventing the fastest-growing table from ballooning unboundedly.
    audit_retention_days: int = 365
    # execution_logs stores full script stdout/stderr in a TEXT column. 90
    # days is long enough to debug any recent run; older output is almost
    # never consulted and can grow to gigabytes on active installs.
    execution_log_retention_days: int = 90

    # --- Git repo script runner sandbox ---
    # Every repo-backed run happens in a throwaway directory under a scrubbed
    # environment with POSIX rlimits applied. These are the guard rails: a
    # runaway script hits them instead of taking down the whole box. All of
    # them can be raised per-install via THANOS_* env vars if a legitimate
    # workload needs more headroom.
    #
    # CPU seconds (RLIMIT_CPU). Wall-clock timeouts are enforced separately;
    # this caps busy-loops that never block on I/O.
    repo_run_cpu_seconds: int = 300
    # Address-space cap (RLIMIT_AS) in MB. 0 disables. Note this limits virtual
    # memory, so runtimes that reserve large arenas up front (JVM, some Go
    # builds) may need this raised even when their real usage is modest.
    repo_run_memory_mb: int = 2048
    # Max processes/threads (RLIMIT_NPROC), the fork-bomb guard. 0 disables.
    repo_run_max_processes: int = 256
    # Max size of any single file the run may create (RLIMIT_FSIZE) in MB, so a
    # runaway log cannot fill the disk. 0 disables.
    repo_run_max_file_mb: int = 512
    # Wall-clock budget for `git clone` alone, kept separate from the script
    # timeout so a slow/hanging remote fails fast with a clear message.
    repo_clone_timeout_seconds: int = 180
    # Hard cap on the size of a cloned working tree. Checked after clone so a
    # mistakenly-registered monorepo cannot exhaust the disk.
    repo_max_clone_mb: int = 512
    # Runner run logs are far chattier than the handful of blessed built-in
    # scripts - a team on a 15-minute cron produces ~2700 rows a month, each
    # holding full stdout. Kept deliberately separate from
    # execution_log_retention_days so tightening the noisy source does not
    # silently shorten the operational history everyone relies on.
    repo_run_log_retention_days: int = 7
    # Ceiling on how many secrets one user may store. Not a security control -
    # it stops a runaway client from turning the secrets table into a blob
    # store, and keeps the injected environment a sane size.
    user_secret_max_per_user: int = 100
    # Longest a single secret value may be. Generous enough for a PEM private
    # key, small enough that it cannot be abused as file storage.
    user_secret_max_value_bytes: int = 16 * 1024

    # --- Run artifacts ---
    # Scripts may drop files into $THANOS_ARTIFACTS_DIR for download after
    # the run. These caps prevent a script from abusing the feature as bulk
    # storage or from exfiltrating huge amounts of data.
    repo_run_artifact_max_total_mb: int = 50
    repo_run_artifact_max_files: int = 50


settings = Settings()
settings.logs_dir.mkdir(parents=True, exist_ok=True)
settings.quarantine_dir.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)
