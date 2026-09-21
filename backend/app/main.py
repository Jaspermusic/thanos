"""Thanos backend - production entrypoint.

Wires together: DB init, JWT auth, all REST/WS
routers, structured request logging, CORS, health/readiness probes, and a
Prometheus metrics endpoint. Background jobs (daily digest, log cleanup)
are started via APScheduler in the lifespan handler.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import time
from collections import deque
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from app import database as db_module
from app import features
from app.config import settings
from app.database import init_db
from app.routers import (
    admin,
    audit,
    auth,
    calendar,
    cloud,
    environment_tags,
    freezes,
    git,
    notes,
    recurring,
    scripts,
    system,
    tasks,
    teams,
    todo,
    user_cloud,
)
from app.routers import (
    app_settings as app_settings_router,
)
from app.seed import (
    ensure_admin_team_memberships,
    ensure_default_viewer_memberships,
    ensure_local_workspace,
    seed_admin,
    sync_local_admin_password,
)
from app.services import app_settings
from app.services.repo_run_service import reconcile_interrupted_runs
from app.services.scheduler import start_scheduler, stop_scheduler
from app.services.snow_sync import sync_freeze_calendar

# --- Logging setup ---
# Structured JSON request logs — the real growth driver — go to their own
# rotating file (`thanos.log` by default, under `settings.logs_dir`). This
# is deliberately a *different* file from the `app.log` that `run.sh`
# captures stdout into via shell redirect (`>> app.log 2>&1`).
#
# Why not reuse `app.log`? Because run.sh's shell redirect holds an
# O_APPEND file descriptor on that inode. RotatingFileHandler rotates by
# renaming `X` → `X.1` and creating a fresh `X` — but the shell's fd still
# points at the old (now renamed) inode. From that moment the two writers
# diverge: stdout output keeps flowing into `X.1`, the handler writes to
# the new `X`, rotation's size accounting is wrong, and `./run.sh logs`
# (which tails `app.log`) sees only the handler's half.
#
# Keeping the names distinct avoids that entirely:
#   thanos.log      — structured JSON, size-rotated by RotatingFileHandler
#   app.log         — uvicorn banner + unhandled tracebacks (low-volume,
#                     bounded in practice), still captured by run.sh
#
# `THANOS_LOG_CONSOLE` controls whether structured output is also printed
# to stdout. In production (run.sh sets `THANOS_LOG_CONSOLE=false`, or the
# admin puts it in .env) it is suppressed so the high-volume JSON lines do
# not flow into `app.log` via the redirect. In development (`uv run
# uvicorn` with no redirect) it defaults to true so the console stays
# useful.

_formatter = logging.Formatter("%(message)s")

# Handlers are attached to the ROOT logger, not to a single named one.
# Only main.py binds `structlog.get_logger("thanos")`; the other twelve
# modules call `structlog.get_logger()` with no name, which under
# structlog's stdlib LoggerFactory resolves to a per-module logger
# ("app.services.scheduler" and friends). Those propagate to root, so
# attaching the handlers here is what makes audit, backup, scheduler and
# script-runner output actually land in the log. Attaching them to a
# "thanos" logger instead silently dropped every one of those records:
# root had no handler, so logging's lastResort swallowed them at INFO.
_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)

# Guard against double-attachment if this module is ever re-imported (the
# test suite builds the app more than once); duplicate handlers would write
# every line twice and corrupt rotation's size accounting.
if not any(getattr(h, "_thanos_handler", False) for h in _root_logger.handlers):
    _log_handler_file = logging.handlers.RotatingFileHandler(
        filename=settings.logs_dir / settings.log_file,
        maxBytes=settings.log_max_bytes,
        backupCount=settings.log_backup_count,
        encoding="utf-8",
    )
    _log_handler_file.setFormatter(_formatter)
    _log_handler_file._thanos_handler = True  # type: ignore[attr-defined]
    _root_logger.addHandler(_log_handler_file)

    if settings.log_console:
        _log_handler_stdout = logging.StreamHandler()
        _log_handler_stdout.setFormatter(_formatter)
        _log_handler_stdout._thanos_handler = True  # type: ignore[attr-defined]
        _root_logger.addHandler(_log_handler_stdout)

structlog.configure(
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.add_log_level,
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    logger_factory=structlog.stdlib.LoggerFactory(),
)
log = structlog.get_logger("thanos")

REQUEST_COUNT = Counter("thanos_http_requests_total", "Total HTTP requests", ["method", "path", "status"])
REQUEST_LATENCY = Histogram("thanos_http_request_duration_seconds", "Request latency", ["method", "path"])

# Rolling one-minute-bucketed request/error counts, kept in-process for the
# Dashboard's small traffic sparkline - deliberately not persisted or shared
# across workers, this is a "glance" indicator, not an audit trail (that's
# what the /api/audit log and Prometheus /metrics are for).
REQUEST_HISTORY_MAXLEN = 60
request_history: deque[dict] = deque(maxlen=REQUEST_HISTORY_MAXLEN)


def _bump_history(status_code: int) -> None:
    minute = int(time.time() // 60)
    if request_history and request_history[-1]["minute"] == minute:
        bucket = request_history[-1]
    else:
        bucket = {"minute": minute, "requests": 0, "errors": 0}
        request_history.append(bucket)
    bucket["requests"] += 1
    if status_code >= 400:
        bucket["errors"] += 1


DEFAULT_SECRET_KEY = "CHANGE_ME_IN_PRODUCTION_use_a_real_random_secret"
DEFAULT_SEED_ADMIN_PASSWORD = "changeme123"


def _check_production_config() -> None:
    """Hard-refuse to boot in production with the placeholder JWT signing
    key baked into source control - anyone who's ever seen this repo (which,
    being internal tooling, is most of the org) could forge admin tokens
    for every install still using it. Not worth a warning; there is no
    legitimate reason to run this in production unchanged, so fail loudly
    and immediately rather than silently exposing every user's session.
    The default seed-admin password only gets a loud warning, not a hard
    stop, since by the time this runs it may just be an unused leftover in
    .env from before someone changed the real account's password via the UI."""
    if settings.environment != "production":
        return
    if settings.secret_key == DEFAULT_SECRET_KEY:
        raise RuntimeError(
            "THANOS_SECRET_KEY is still the placeholder default. Generate a real "
            'secret (`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`) '
            "and set it in .env before running in production."
        )
    if settings.seed_admin_password == DEFAULT_SEED_ADMIN_PASSWORD:
        log.warning(
            "thanos.startup.insecure_default_admin_password",
            hint="THANOS_SEED_ADMIN_PASSWORD is still 'changeme123' - change the admin "
            "account's real password from Settings as soon as you log in.",
        )


def _check_single_worker() -> None:
    """Refuse to boot under more than one worker process.

    Several pieces of state - the login-attempt throttle, the in-flight
    script-run registry, the APScheduler jobs - live in this process's own
    memory, not a shared store. `run.sh` never passes `--workers`, so a
    plain `./run.sh start` is always safe, but someone invoking uvicorn/
    gunicorn directly could add one without knowing why that's unsafe here.
    There's no way to see another process's worker count from inside this
    one, so this only catches the common way workers get configured: an
    env var the process manager sets for every worker it spawns.
    """
    for var in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        raw = os.environ.get(var)
        if not raw:
            continue
        try:
            count = int(raw)
        except ValueError:
            continue
        if count > 1:
            raise RuntimeError(
                f"{var}={raw} requests multiple worker processes, which Thanos does not yet "
                "support safely - login throttling, script-run tracking and the scheduler all "
                "live in one process's memory today. Run a single worker (the default; do not "
                "pass --workers) until multi-worker support lands."
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _check_production_config()
    _check_single_worker()
    await init_db()
    async with db_module.SessionLocal() as db:
        # Load the global runtime settings before anything else reads them.
        # Feature switches live here, so seeding, the startup freeze sync
        # and the scheduler must all see the operator's saved values rather
        # than the built-in defaults.
        await app_settings.load(db)
        await seed_admin(db)
        # Local mode only (both are no-ops on a server): keep the single
        # account's password in step with .env - there is no second admin to
        # perform a reset on a laptop install - and make sure the hidden
        # default workspace exists, since local mode never asks the user
        # which application a task belongs to.
        #
        # Ordered BEFORE the membership helpers on purpose: those iterate
        # over the teams that exist at the time they run, so provisioning the
        # workspace afterwards would leave it without membership rows until
        # the next restart.
        await sync_local_admin_password(db)
        await ensure_local_workspace(db)
        await ensure_admin_team_memberships(db)
        await ensure_default_viewer_memberships(db)
        # Best-effort initial freeze sync so the calendar has data immediately
        # on startup rather than waiting for the next cron tick. Skipped
        # entirely when Freezes is switched off, so a deployment with no
        # ServiceNow behind it never dials out. Any failure (e.g. SNOW
        # unreachable in a dev sandbox) is logged, not fatal.
        if features.is_enabled(features.Feature.freezes):
            try:
                await sync_freeze_calendar(db)
            except Exception as exc:  # noqa: BLE001 - defensive, must not block startup
                log.error("freeze_sync.startup_failed", error=str(exc))
    # Runs are recorded from the moment they start, so anything left
    # unfinished belongs to a previous life of this process and will never
    # complete. Close those out before the scheduler can start new ones.
    try:
        await reconcile_interrupted_runs()
    except Exception as exc:  # noqa: BLE001 - tidying history must not block startup
        log.error("repo_run.reconcile_failed", error=str(exc))

    await start_scheduler()
    log.info("thanos.startup", environment=settings.environment)
    yield
    stop_scheduler()
    log.info("thanos.shutdown")


app = FastAPI(title="Thanos", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    # Baseline browser hardening headers - cheap, safe defaults for a
    # server rendering both an API and its own SPA to real users' browsers.
    # No Strict-Transport-Security here: that's the reverse proxy/load
    # balancer's call to make (it terminates TLS, not this process) - see
    # README's deployment section.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    duration = time.time() - start
    path = request.url.path
    # Prometheus labels use the route *template* ("/api/tasks/{task_id}"),
    # never the concrete path. Labelling with the raw path would create a
    # new time series per task id, note id and username - unbounded
    # cardinality that eventually eats the process's memory and makes the
    # metrics endpoint unusable. Unmatched paths (404s, probes, scanners)
    # all collapse into a single "<unmatched>" bucket for the same reason.
    route = request.scope.get("route")
    metric_path = getattr(route, "path", None) or "<unmatched>"
    REQUEST_COUNT.labels(request.method, metric_path, response.status_code).inc()
    REQUEST_LATENCY.labels(request.method, metric_path).observe(duration)
    _bump_history(response.status_code)
    log.info(
        "http.request",
        method=request.method,
        path=path,
        status=response.status_code,
        duration_ms=round(duration * 1000, 2),
    )
    return response


app.include_router(auth.router)
app.include_router(teams.router)
app.include_router(tasks.router)
app.include_router(recurring.router)
app.include_router(environment_tags.router)
app.include_router(scripts.router)
app.include_router(git.router)
app.include_router(calendar.router)
app.include_router(freezes.router)
app.include_router(app_settings_router.router)
app.include_router(audit.router)
app.include_router(todo.router)
app.include_router(notes.router)
app.include_router(system.router)
app.include_router(admin.router)
app.include_router(cloud.router)
app.include_router(user_cloud.router)


# Field name -> what a human calls it, so validation errors read like
# "Password must have at least 8 characters" instead of Pydantic's
# "body -> password: String should have at least 8 characters".
_FRIENDLY_FIELDS = {
    "username": "Username",
    "password": "Password",
    "new_password": "New password",
    "current_password": "Current password",
    "display_name": "Display name",
    "name": "Name",
    "title": "Title",
    "role": "Role",
    "notes": "Notes",
    "content": "Content",
    "status": "Status",
    "environment": "Environment",
    "bucket_uri": "Bucket URI",
}


def _humanize_validation_error(error: dict) -> str:
    """Turn one Pydantic error into a sentence an operator can act on."""
    location = [part for part in error.get("loc", ()) if part not in ("body", "query", "path")]
    field = str(location[-1]) if location else ""
    label = _FRIENDLY_FIELDS.get(field, field.replace("_", " ").capitalize() or "Request")
    kind = error.get("type", "")
    message = str(error.get("msg", "is invalid")).strip()

    # Pattern failures are the worst offenders: nobody can read a regex in
    # a toast. Say what is actually allowed instead.
    if kind == "string_pattern_mismatch":
        if field == "username":
            return "Username may only contain letters, numbers, dots, dashes and underscores."
        return f"{label} contains characters that aren't allowed."
    if kind == "missing":
        return f"{label} is required."
    if kind == "json_invalid":
        return "The request body was not valid JSON."

    # Pydantic phrases its messages about the value ("String should have at
    # least 8 characters"); re-point them at the field instead.
    for prefix, replacement in (
        ("String should have", "must have"),
        ("Value should have", "must have"),
        ("String should", "must"),
        ("Value should", "must"),
        ("Input should", "must"),
    ):
        if message.startswith(prefix):
            message = replacement + message[len(prefix) :]
            break
    message = message.removeprefix("Value error, ")
    message = message.strip()
    if message.startswith("must"):
        return f"{label} {message}."
    return f"{label}: {message}."


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Render Pydantic validation failures as plain English.

    FastAPI's default 422 body is a list of {loc, msg, type} objects whose
    messages quote regexes and internal field paths. The UI surfaces the
    first message verbatim in a toast, so operators were told things like
    "String should match pattern '^[A-Za-z0-9._-]+$'" when a username had a
    space in it. The status code stays 422 (that is what the endpoint
    contract says); only the wording changes.
    """
    errors = exc.errors()
    messages: list[str] = []
    for error in errors[:3]:
        text = _humanize_validation_error(error)
        if text not in messages:
            messages.append(text)
    detail = " ".join(messages) if messages else "The request could not be validated."
    log.info("http.validation_error", path=request.url.path, errors=len(errors), detail=detail)
    return JSONResponse(status_code=422, content={"detail": detail})


@app.get("/health")
async def health():
    return {"status": "ok", "app": settings.app_name, "environment": settings.environment}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# --- Native (no-Docker) frontend serving ---
# See Settings.frontend_dist_dir's docstring in config.py. This block is a
# no-op (skipped entirely) if the frontend hasn't been built, so it never
# interferes with pure-backend dev/test workflows.
if settings.frontend_dist_dir.is_dir():
    assets_dir = settings.frontend_dist_dir / "assets"
    if assets_dir.is_dir():

        class _ImmutableCachedStaticFiles(StaticFiles):
            """Every file under /assets is a Vite build output with a
            content hash baked into its filename (e.g.
            index-DVvXgGo9.js) - if the content ever changes, the filename
            changes with it. That makes it safe (and a meaningful speed
            win, especially on flaky/slow office VPNs) to tell browsers to
            cache these for a full year and never even re-validate with the
            server - a new deploy is automatically a cache-miss because
            it's a different URL, not because the old one expired."""

            async def get_response(self, path: str, scope):
                response = await super().get_response(path, scope)
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                return response

        app.mount("/assets", _ImmutableCachedStaticFiles(directory=assets_dir), name="frontend-assets")

    # index.html and ui-config.json are the two *unhashed* URLs in the whole
    # frontend, so they are the only things a browser can serve stale. Without
    # an explicit Cache-Control, HTTP's heuristic freshness rules (RFC 9111
    # 4.2.2) let a browser reuse a cached copy without ever asking the server
    # - and the staleness window grows the longer the file sits unchanged.
    # A stale index.html points at the previous build's hashed chunks, so
    # users silently keep running old code after a deploy while everything
    # still appears to work. "no-cache" does not mean "don't cache": it means
    # "always revalidate first", so the ETag still turns the common case into
    # a cheap 304 Not Modified.
    NO_CACHE = "no-cache, must-revalidate"

    @app.get("/ui-config.json", include_in_schema=False)
    async def ui_config() -> FileResponse:
        source = settings.ui_config_path
        if not source.is_file():
            source = settings.frontend_dist_dir / "ui-config.json"
        return FileResponse(source, media_type="application/json", headers={"Cache-Control": NO_CACHE})

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> Response:
        # An /api path that reached this handler matched no router, so it
        # does not exist. Serving index.html for it - HTML, with status 200
        # - is actively harmful: the frontend's `res.ok` check passes and
        # the failure resurfaces later as an inscrutable JSON parse error
        # pointing nowhere near the real cause (a typo, or a client left
        # calling an endpoint that has since been removed). Say 404.
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)

        # Serve real static files (favicon, manifest, etc.) if they exist at
        # this path; otherwise fall back to index.html so client-side routes
        # like /calendar or /runner resolve correctly on a hard refresh or
        # direct link. This route is registered LAST, after every API
        # router, so it only ever catches paths no other route matched -
        # /api/*, /health, /metrics, /docs, /openapi.json all take priority.
        candidate = (settings.frontend_dist_dir / full_path).resolve()
        dist_root = settings.frontend_dist_dir.resolve()
        if full_path and candidate.is_file() and candidate.is_relative_to(dist_root):
            return FileResponse(candidate, headers={"Cache-Control": NO_CACHE})
        return FileResponse(dist_root / "index.html", headers={"Cache-Control": NO_CACHE})
