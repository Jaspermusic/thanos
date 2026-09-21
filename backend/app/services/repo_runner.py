"""Sandboxed execution of scripts that live in a user's git repository.

This is the risky part of the git-scripts feature, so the reasoning behind
each guard rail is written down here rather than left implicit.

**Threat model.** Every user of Thanos is a trusted colleague, but "I trust
Jasper" is not the same as "I trust every line of every repo Jasper ever
points at, forever, including whatever a dependency's post-install hook
does". The realistic failures this defends against are accidents, not
attacks: a `rm -rf` with an unset variable, a runaway `while true`, a
fork bomb in a build tool, a script that fills the disk, a `pip install`
that scribbles into `~/.local` and breaks the *next* person's run. The
goal is that a bad script destroys its own sandbox and nothing else.

**What isolation is available.** The deployment target has no root, no
Docker, and no user namespaces, so containers, chroots and cgroups are all
off the table. What POSIX gives an unprivileged process is still
substantial, and it is used in full:

- `setrlimit` in the child, after fork and before exec, for CPU time,
  address space, number of processes, file size and core dumps.
- A private process group (`start_new_session`) so a timeout kills the
  entire process tree rather than just the shell that was waited on.
- A scrubbed environment: nothing is inherited from the server process
  except an explicit allowlist, and every "where do I cache things"
  variable a toolchain might honour is redirected inside the sandbox.
- A disposable working directory that is removed unconditionally
  afterwards, so state cannot leak from one run into the next.

**What this is NOT.** It is not a security boundary against a determined
attacker with a valid login: an unprivileged process on a shared machine
can still read whatever the server account can read. That is a property of
running without root, and it is why repo registration is limited to
authenticated users of an internal tool. It is documented here so nobody
mistakes these guard rails for a sandbox they can expose to the internet.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import resource
import shutil
import signal
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import structlog

from app.config import settings

log = structlog.get_logger()

# Read buffer for a child's stdout, and the point at which a newline-less
# "line" is force-flushed rather than buffered without limit.
_STREAM_CHUNK_BYTES = 256 * 1024


# --------------------------------------------------------------------------
# Execution model
#
# Thanos runs exactly one thing: bash. Earlier versions carried a registry
# of runtimes (Python, Go, Node, TypeScript, Ruby, Perl, PHP) with
# extension and shebang detection to pick between them. That was removed
# deliberately.
#
# The registry never actually bought anything. Every one of those runtimes
# is reachable from a two-line shell script that says so explicitly, and
# the script is a far better place to express it: `uv run main.py` pins an
# interpreter, `go run ./cmd/deploy` picks a package, `npx tsx x.ts` picks
# a loader - none of which a dropdown in this app could have expressed. In
# exchange for expressing none of it, the registry added a guess that could
# be wrong (an extension-less file with a misleading shebang), a per-run
# "is this binary installed" probe, and a field every user had to
# understand before running anything.
#
# So the contract is now one sentence: your entry point is a shell script,
# and what it does inside is entirely yours. That is also what makes stage
# parsing possible at all - see `services/stages.py`, which can only mark
# up a file it knows is bash.
# --------------------------------------------------------------------------

SHELL_COMMAND: tuple[str, ...] = ("bash",)
"""argv prefix for the entry point. Not `bash -e`: the entry script owns
its own error handling, and silently imposing `errexit` on a script that
was written without it changes the meaning of every unchecked command in
it. Setup snippets are different (see `run_setup`) because Thanos, not the
user, decides what running them means."""


class RepoRunError(Exception):
    """A run that failed for a reason the user can act on.

    Separated from unexpected exceptions so the message can be shown
    verbatim in the UI. Anything raised as a plain Exception is a bug and
    gets the generic treatment.
    """


# --------------------------------------------------------------------------
# Sandbox
# --------------------------------------------------------------------------


@dataclass
class Sandbox:
    """A disposable directory tree that one run is confined to."""

    root: Path
    repo: Path
    home: Path
    tmp: Path
    cache: Path
    venv: Path
    """Where a per-run Python virtualenv is created, if the script asked for
    one. Only a path here - `ensure_virtualenv` decides whether it exists,
    because building one costs a second or two and most runs do not need
    it."""
    artifacts: Path
    """Where a script drops files it wants downloadable after the run.
    Created unconditionally; the env var THANOS_ARTIFACTS_DIR points here."""
    go_env: dict[str, str] = field(default_factory=dict)
    """Populated by `ensure_go_env` with GOPATH/GOBIN/etc. pointing inside
    the sandbox. Empty when Go env is not requested."""

    def cleanup(self) -> None:
        """Remove the sandbox. Best-effort by design: a failure to clean up
        must never turn a successful run into a failed one. Anything left
        behind is swept by `purge_stale_sandboxes` later."""
        shutil.rmtree(self.root, ignore_errors=True)


def sandbox_root() -> Path:
    """Where every run's disposable directory lives.

    Public because the admin storage report needs to measure it; computed
    rather than stored so a test can point it at a tmp_path.
    """
    return settings.logs_dir.parent / "runs"


def artifacts_root() -> Path:
    """Where collected artifacts are kept *after* the sandbox is destroyed.

    A sibling of the sandbox root rather than a child of it, because
    `purge_stale_sandboxes` deletes anything under that root by age - and
    an artifact has to outlive the run that produced it in order to be
    downloadable at all.
    """
    return settings.logs_dir.parent / "run_artifacts"


def job_artifacts_dir(job_number: int) -> Path:
    """The directory holding one job's artifacts.

    Keyed by job number, not run id: the run id is an ephemeral uuid that
    is evicted from memory 15 minutes after the run ends, while the job
    number is the durable identifier the download URL is built from.
    """
    return artifacts_root() / str(int(job_number))


def create_sandbox(run_id: str) -> Sandbox:
    """Build the directory tree a single run lives inside.

    Every subdirectory exists so that some tool has a writable place to put
    things *that is not the real filesystem*: `home` catches anything
    honouring $HOME (pip's `~/.local`, go's `~/go`, npm's `~/.npm`), `tmp`
    catches $TMPDIR, `cache` catches XDG_CACHE_HOME and the toolchain
    caches pointed at it.
    """
    root = sandbox_root() / run_id
    if root.exists():  # a recycled run id would silently mix two runs' state
        shutil.rmtree(root, ignore_errors=True)
    sandbox = Sandbox(
        root=root,
        repo=root / "repo",
        home=root / "home",
        tmp=root / "tmp",
        cache=root / "cache",
        venv=root / "venv",
        artifacts=root / "artifacts",
    )
    for path in (sandbox.root, sandbox.home, sandbox.tmp, sandbox.cache, sandbox.artifacts):
        path.mkdir(parents=True, exist_ok=True)
    # 0700: on a shared server, another account must not be able to read a
    # working copy that may contain private source or a script's scratch data.
    os.chmod(sandbox.root, 0o700)
    return sandbox


def purge_stale_sandboxes(max_age_seconds: int = 6 * 3600) -> int:
    """Delete sandboxes left behind by a crash or a hard kill.

    Cleanup normally happens inline in a `finally`, but a SIGKILL (OOM
    killer, `kill -9`, a power loss) skips that, and an orphaned sandbox
    still occupies disk. Runs from the scheduler.
    """
    root = sandbox_root()
    if not root.is_dir():
        return 0
    import time

    cutoff = time.time() - max_age_seconds
    removed = 0
    for child in root.iterdir():
        try:
            if child.is_dir() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    if removed:
        log.info("repo_runner.stale_sandboxes_purged", count=removed)
    return removed


# --------------------------------------------------------------------------
# Environment
# --------------------------------------------------------------------------

# Inherited from the server process, because a script with none of these is
# not usefully runnable at all. Everything else is dropped, so the server's
# own secrets (THANOS_SECRET_KEY, database URL, cloud credentials) can never
# reach a user's script through the environment.
_INHERITED_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "TERM")


def build_environment(sandbox: Sandbox, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The complete environment a sandboxed process runs with.

    Built from nothing rather than copied-and-edited from `os.environ`:
    an allowlist fails safe when a new secret is added to the server's
    environment, whereas a denylist silently leaks it.

    The long tail of `*_CACHE`/`*_HOME` variables is the part that actually
    keeps the server clean. Without them a `pip install` lands in the
    service account's real `~/.local`, a `go build` populates the real
    `~/go/pkg/mod`, and `npx` writes to the real `~/.npm` - all of which
    survive the run, are shared with every other user, and are exactly the
    kind of cross-contamination that makes "it worked yesterday" bugs.
    """
    env: dict[str, str] = {name: os.environ[name] for name in _INHERITED_ENV if name in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")

    home = str(sandbox.home)
    tmp = str(sandbox.tmp)
    cache = str(sandbox.cache)
    env.update(
        {
            "HOME": home,
            "TMPDIR": tmp,
            "TEMP": tmp,
            "TMP": tmp,
            "XDG_CACHE_HOME": cache,
            "XDG_CONFIG_HOME": f"{home}/.config",
            "XDG_DATA_HOME": f"{home}/.local/share",
            # Python
            "PYTHONUSERBASE": f"{home}/.local",
            "PIP_CACHE_DIR": f"{cache}/pip",
            "PYTHONDONTWRITEBYTECODE": "1",
            # uv, so `uv venv`, `uv pip install` and even `uv python install
            # 3.12` all write inside the sandbox. Without UV_PYTHON_INSTALL_DIR
            # a downloaded interpreter lands in the service account's real
            # ~/.local/share/uv and survives every run - hundreds of MB of
            # shared state that nobody owns.
            "UV_CACHE_DIR": f"{cache}/uv",
            "UV_PYTHON_INSTALL_DIR": f"{home}/.uv-python",
            "UV_NO_MODIFY_PATH": "1",
            # Go
            "GOPATH": f"{home}/go",
            "GOMODCACHE": f"{cache}/go/mod",
            "GOCACHE": f"{cache}/go/build",
            "GOFLAGS": "-modcacherw",
            # Node
            "NPM_CONFIG_CACHE": f"{cache}/npm",
            "npm_config_cache": f"{cache}/npm",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            # Ruby / Perl / Cargo, for the same reason as above
            "GEM_HOME": f"{home}/.gem",
            "CARGO_HOME": f"{home}/.cargo",
            # Marks the run for anything that wants to behave differently
            # under automation, and gives scripts a documented way to find
            # their own scratch space.
            "CI": "true",
            "THANOS_RUN": "1",
            "THANOS_SANDBOX": str(sandbox.root),
            "THANOS_REPO_DIR": str(sandbox.repo),
            "THANOS_ARTIFACTS_DIR": str(sandbox.artifacts),
        }
    )
    # A virtualenv is activated the way `activate` does it - by putting its
    # bin directory first on PATH and pointing VIRTUAL_ENV at it - rather
    # than by sourcing a shell script, so it applies identically to the
    # user's bash setup snippet and to a directly-exec'd interpreter.
    # PYTHONHOME is explicitly *not* set (activate doesn't either; setting it
    # breaks a venv).
    if sandbox.venv.is_dir():
        env["VIRTUAL_ENV"] = str(sandbox.venv)
        env["PATH"] = f"{sandbox.venv}/bin:{env['PATH']}"
        env["UV_PROJECT_ENVIRONMENT"] = str(sandbox.venv)
    # Go environment: override the default GOPATH/GOCACHE with the sandbox-
    # local directories created by ensure_go_env, and put GOBIN on PATH so
    # `go install`-ed tools are immediately available.
    if sandbox.go_env:
        env.update(sandbox.go_env)
        go_bin = sandbox.go_env.get("GOBIN")
        if go_bin:
            env["PATH"] = f"{go_bin}:{env['PATH']}"
    if extra:
        env.update(extra)
    return env


VENV_MODES = ("auto", "on", "off")
"""'auto' is retained only so scripts saved before the runner became
shell-only keep working; it now means the same thing as 'off'. It is not
offered as a choice in the UI."""

GO_MODES = ("auto", "on", "off")
"""Mirrors VENV_MODES for Go toolchain isolation. 'auto' means 'off' -
same semantics as the Python venv, for the same reason: a shell script
may or may not touch Go, and Thanos cannot infer which."""


def wants_virtualenv(mode: str) -> bool:
    """Whether this run should get its own Python virtualenv.

    Now that the entry point is always a shell script, Thanos has no way to
    infer this - a shell script may install Python packages or may never
    touch Python at all - so it is an explicit opt-in rather than a guess.

    It stays worth offering as a checkbox rather than leaving entirely to
    the script, because `pip install` is the one package manager here that
    writes *outside* the project directory by default: with no venv it
    either fails against a read-only system site-packages or scribbles into
    the service account's real `~/.local`, where it outlives the run and
    affects everyone else's. `npm install` writes `node_modules/` into the
    disposable checkout and Go's caches are already redirected into the
    sandbox, so neither needs anything from Thanos.
    """
    return (mode or "off").strip().lower() == "on"


async def ensure_virtualenv(*, sandbox: Sandbox, on_line, timeout: int = 120) -> bool:
    """Create the run's private virtualenv, returning whether it exists.

    `uv venv` is preferred purely because it is roughly an order of
    magnitude faster than `python3 -m venv`, and this cost is paid on every
    single run; `python3 -m venv` is the fallback so the feature does not
    depend on uv being installed on the server.

    `--system-site-packages` is deliberately NOT used. Inheriting the
    server's site-packages would let a script import whatever Thanos itself
    depends on, which turns this app's dependency upgrades into silent
    breakage of other people's automation, and quietly widens what a run
    can reach.

    A failure here is reported and returns False rather than raising: the
    run continues without a venv, which is exactly what happened before
    this feature existed, so a broken `uv` cannot take the whole runner
    offline.
    """
    if sandbox.venv.is_dir():
        return True

    base_env = build_environment(sandbox)
    attempts: list[list[str]] = []
    if shutil.which("uv"):
        attempts.append(["uv", "venv", str(sandbox.venv)])
    if shutil.which("python3"):
        attempts.append(["python3", "-m", "venv", str(sandbox.venv)])

    if not attempts:
        on_line("[thanos] no python3 or uv on this server - skipping virtualenv creation")
        return False

    for argv in attempts:
        outcome = await _stream_process(
            argv,
            cwd=sandbox.root,
            env=base_env,
            timeout=timeout,
            on_line=on_line,
        )
        # `is_dir` and not just the exit code: `uv venv` can report success
        # having produced nothing usable if the target path is odd, and a
        # PATH pointing at a non-existent bin directory would then make
        # every later command fail in a completely unrelated-looking way.
        if outcome.exit_code == 0 and (sandbox.venv / "bin").is_dir():
            on_line(f"[thanos] virtualenv ready at {sandbox.venv} (pip installs stay inside this run)")
            return True
        # Blocking rmtree on a half-built venv (thousands of small files)
        # would stall the whole event loop - every other run's log stream
        # and every HTTP request - so push it to a worker thread.
        await asyncio.to_thread(shutil.rmtree, sandbox.venv, ignore_errors=True)

    on_line("[thanos] warning: could not create a virtualenv - continuing without one")
    return False


def wants_go_env(mode: str) -> bool:
    """Whether this run should get an isolated Go toolchain environment.

    Semantics mirror `wants_virtualenv`: 'on' opts in, 'off' and 'auto'
    both mean no. The reasoning is the same - a shell script may or may
    not touch Go, so it is an explicit opt-in.
    """
    return (mode or "off").strip().lower() == "on"


async def ensure_go_env(*, sandbox: Sandbox, on_line) -> bool:
    """Set up a fully sandbox-contained Go workspace.

    Creates dedicated directories for GOPATH, GOMODCACHE, GOCACHE, and
    GOBIN so that `go build`, `go install` etc. never write into the
    invoking user's real home or a shared cache. GOBIN is prepended to
    PATH so tools installed via `go install` are immediately runnable.

    If `go` is not installed on the server, a warning is emitted and the
    run continues - the user's script will fail on its own terms if it
    actually needs Go, exactly as `ensure_virtualenv` does when Python is
    missing.

    The directories and env vars are written into the sandbox; the actual
    application to the subprocess happens in `build_environment` which
    reads the sandbox's `go_env` dict.

    Returns True if Go was found and the environment was prepared.
    """
    go_root = sandbox.root / "go"
    go_bin = go_root / "bin"
    go_mod_cache = go_root / "pkg" / "mod"
    go_build_cache = sandbox.root / "go-build"

    for d in (go_root, go_bin, go_mod_cache, go_build_cache):
        d.mkdir(parents=True, exist_ok=True)

    # Store the env vars on the sandbox so build_environment can pick them up.
    sandbox.go_env = {
        "GOPATH": str(go_root),
        "GOMODCACHE": str(go_mod_cache),
        "GOCACHE": str(go_build_cache),
        "GOBIN": str(go_bin),
    }

    go_binary = shutil.which("go")
    if not go_binary:
        on_line(
            "[thanos] warning: Go toolchain requested but no `go` binary found on PATH - "
            "the run will continue, but go commands will fail"
        )
        return False

    # Log the resolved version - "which Go did it use" is the first question
    # when a build behaves differently from a laptop.
    try:
        result = await asyncio.create_subprocess_exec(
            go_binary,
            "version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            # Explicit env so the probe does not inherit the server's full
            # environment (which includes THANOS_SECRET_KEY and other
            # secrets).  build_environment produces the scrubbed allowlist.
            env=build_environment(sandbox),
        )
        # Bounded: this probe runs before the entry point's own timeout
        # starts counting, so a `go` that hangs here would hang the run with
        # nothing to stop it. Knowing the version is a nicety, not a
        # prerequisite.
        stdout, _ = await asyncio.wait_for(result.communicate(), timeout=15)
        version = stdout.decode("utf-8", errors="replace").strip()
        on_line(f"[thanos] Go environment ready ({version})")
    except (OSError, asyncio.TimeoutError):
        # `result` is unbound if the spawn itself failed, hence the lookup
        # rather than a direct reference.
        proc = locals().get("result")
        if proc is not None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        on_line("[thanos] Go environment ready (could not determine version)")

    return True


# --------------------------------------------------------------------------
# Run artifacts
# --------------------------------------------------------------------------


def _sanitise_artifact_name(relative: str) -> str:
    """Make a relative path safe for storage and later serving.

    Rejects absolute paths, `..` traversals, and path separators that could
    let a download endpoint escape its directory. Preserves subdirectory
    structure as forward-slash-separated relative paths (not flattened),
    because a script producing `reports/summary.csv` and `reports/detail.csv`
    communicates intent through its directory layout.

    The returned name is safe to use as a *relative* path under a known root
    — the download endpoint must join it against its artifact storage dir and
    must not allow `..` in the URL path either (defence in depth).
    """
    # Normalise to forward slashes and strip leading slashes/dots
    cleaned = relative.replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    # Reject any segment that is ".." or starts with one after stripping
    safe_parts: list[str] = []
    for part in parts:
        if part == "..":
            continue
        # Strip characters that are problematic in filenames on any OS
        part = re.sub(r'[<>:"|?*\x00-\x1f]', "_", part)
        if part:
            safe_parts.append(part)
    if not safe_parts:
        return "_unnamed"
    return "/".join(safe_parts)


def collect_artifacts(
    sandbox: Sandbox,
    dest_dir: Path,
    *,
    on_line=None,
) -> list[dict[str, str | int]]:
    """Copy run artifacts out of the sandbox before it is deleted.

    Walks `sandbox.artifacts`, copies each regular file into `dest_dir`
    preserving relative subdirectory structure, and returns metadata
    suitable for JSON storage.

    **Contract for downstream consumers (download endpoint):**
    - Each returned dict has keys: `name` (str, relative path with forward
      slashes, no leading slash, no `..`), `size_bytes` (int).
    - `name` preserves subdirectory structure. To serve a file, join `name`
      against the artifact storage root. The name is sanitised and safe to
      use as a relative path component.

    **Safety:**
    - Symlinks pointing outside the artifacts directory are refused (a
      script could symlink `/etc/passwd` into its artifacts dir).
    - Total size and file count are capped per settings.
    - Unreadable files are skipped with a warning, not a fatal error.
    """
    if on_line is None:

        def on_line(msg: str) -> None:
            pass

    artifacts_dir = sandbox.artifacts
    if not artifacts_dir.is_dir():
        return []

    max_total_bytes = settings.repo_run_artifact_max_total_mb * 1024 * 1024
    max_files = settings.repo_run_artifact_max_files

    # Resolve the artifacts dir itself so containment checks work against
    # the canonical path. Done once, not per file.
    artifacts_resolved = artifacts_dir.resolve()

    collected: list[dict[str, str | int]] = []
    total_bytes = 0
    dest_dir.mkdir(parents=True, exist_ok=True)

    for dirpath, _dirnames, filenames in os.walk(artifacts_dir, followlinks=False):
        for filename in filenames:
            src = Path(dirpath) / filename

            # --- Symlink containment ---
            # A script could `ln -s /etc/passwd artifacts/secrets.txt`.
            # Resolve the actual target and verify it lives within the
            # artifacts directory.
            try:
                resolved = src.resolve()
            except OSError:
                on_line(f"[thanos] artifact skipped (unresolvable): {filename}")
                continue

            if resolved != artifacts_resolved and artifacts_resolved not in resolved.parents:
                on_line(f"[thanos] artifact refused (symlink escape): {filename} -> outside sandbox")
                continue

            if not resolved.is_file():
                continue

            # --- File count cap ---
            if len(collected) >= max_files:
                on_line(
                    f"[thanos] artifact collection stopped: reached {max_files} file limit "
                    f"({len(collected)} files saved, remaining skipped)"
                )
                return collected

            # --- Size check ---
            try:
                size = resolved.stat().st_size
            except OSError:
                on_line(f"[thanos] artifact skipped (unreadable): {filename}")
                continue

            if total_bytes + size > max_total_bytes:
                on_line(
                    f"[thanos] artifact collection stopped: would exceed "
                    f"{settings.repo_run_artifact_max_total_mb} MB total size limit "
                    f"({len(collected)} files saved, remaining skipped)"
                )
                return collected

            # --- Sanitise the relative name ---
            try:
                rel = str(src.relative_to(artifacts_dir))
            except ValueError:
                rel = filename
            safe_name = _sanitise_artifact_name(rel)

            # --- Copy ---
            dest_file = dest_dir / safe_name
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(resolved, dest_file)
            except OSError as exc:
                on_line(f"[thanos] artifact skipped (copy failed): {filename} ({exc})")
                continue

            total_bytes += size
            collected.append({"name": safe_name, "size_bytes": size})

    if collected:
        on_line(f"[thanos] collected {len(collected)} artifact(s), {total_bytes // 1024} KB total")
    return collected


def _current_task_count() -> int:
    """How many tasks (processes *and threads*) this UID already has.

    Needed because RLIMIT_NPROC is not what its name suggests: on Linux the
    kernel checks it against the real UID's total **task** count, threads
    included, and it is checked on every clone() - including the ones a
    thread library makes. So the limit a child gets is shared with every
    thread the Thanos server itself is running.

    Counted in the parent, never in `preexec_fn`: that runs between fork
    and exec where only async-signal-safe work is legal, and walking /proc
    there could deadlock on a lock held by another thread at fork time.
    """
    uid = os.getuid()
    total = 0
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                with open(f"/proc/{entry.name}/status", "rb") as fh:
                    for raw in fh:
                        if raw.startswith(b"Threads:"):
                            total += int(raw.split()[1])
                            break
            except (OSError, ValueError, IndexError):
                # The process exited mid-walk. Normal; skip it.
                continue
    except OSError:
        return 0
    return total


def _nproc_limit() -> int:
    """The RLIMIT_NPROC value to give a child, as *headroom* over what this
    account is already using.

    A fixed value here was a real bug, and a nasty one to diagnose: with
    the server itself holding a few hundred threads, a fixed cap of 256 is
    already exceeded before the script starts, so every run died at its
    first thread with "can't start new thread" - and only once the server
    got busy enough, which made it look intermittent and unrelated.

    Expressing it as headroom keeps the property that actually matters (a
    fork bomb can add at most N tasks before hitting a wall) while making
    it independent of unrelated load. Clamped to the inherited hard limit,
    which an unprivileged process cannot raise.
    """
    headroom = settings.repo_run_max_processes
    if headroom <= 0:
        return 0
    limit = _current_task_count() + headroom
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    except (ValueError, OSError):
        return limit
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    return limit


def _apply_rlimits(nproc_limit: int = 0) -> None:
    """Applied in the child between fork and exec.

    This is the only real resource ceiling available without root, so it
    covers each way a runaway script can hurt the host:

    - RLIMIT_CPU: a `while true` burns one core for N seconds and is then
      killed by the kernel, even if the process ignores our SIGKILL window.
    - RLIMIT_AS: a memory leak dies with a MemoryError instead of inviting
      the OOM killer to shoot the *server* (which, being far larger, is a
      very attractive target for it).
    - RLIMIT_NPROC: a fork bomb hits a wall. This one is per *real UID*
      and counts threads, so the value is computed by `_nproc_limit` as
      headroom above current usage rather than being a fixed number - see
      there for why a fixed number was actively harmful.
    - RLIMIT_FSIZE: a runaway log or a `dd` cannot fill the partition the
      database lives on.
    - RLIMIT_CORE 0: a crash in a large process doesn't dump a
      multi-gigabyte core file into the sandbox.

    Failures are swallowed per-limit: a platform that refuses one of these
    should still run the script with the others applied, rather than
    failing the run outright.
    """

    def _set(which: int, soft: int, hard: int | None = None) -> None:
        try:
            resource.setrlimit(which, (soft, hard if hard is not None else soft))
        except (ValueError, OSError):
            pass

    _set(resource.RLIMIT_CPU, settings.repo_run_cpu_seconds)
    if settings.repo_run_memory_mb > 0:
        _set(resource.RLIMIT_AS, settings.repo_run_memory_mb * 1024 * 1024)
    if nproc_limit > 0:
        _set(resource.RLIMIT_NPROC, nproc_limit)
    if settings.repo_run_max_file_mb > 0:
        _set(resource.RLIMIT_FSIZE, settings.repo_run_max_file_mb * 1024 * 1024)
    _set(resource.RLIMIT_CORE, 0)

    # Detach from the server's process group so a timeout can kill this
    # whole tree. Done here rather than via start_new_session so it is
    # applied in the same preexec pass as the limits above.
    try:
        os.setsid()
    except OSError:
        pass


# --------------------------------------------------------------------------
# Secret redaction
# --------------------------------------------------------------------------

# GitHub's documented token prefixes, plus the classic 40-hex PAT. Used as a
# backstop: the token is never *deliberately* printed, but `git` error
# messages, `set -x` in a user's setup script, and curl's verbose output all
# have a habit of echoing a URL back.
_TOKEN_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"https://[^\s/@]+:[^\s/@]+@"),
)

# Below this length a "secret" matches too much ordinary output to be
# redactable without destroying the log. The schema layer refuses to store
# values shorter than this, so the two numbers must stay in agreement.
MIN_REDACT_LEN = 4


def expand_secret_values(values: tuple[str, ...]) -> tuple[str, ...]:
    """Every substring that must never appear in output, longest first.

    Two things this handles that a naive tuple of values does not:

    - **Multi-line secrets.** A PEM private key is one secret but output is
      redacted a line at a time, so the whole value never matches. Each of
      its lines has to be redacted individually or the key leaks in full,
      one line at a time.
    - **Ordering.** Redacting the shortest match first can leave a longer
      secret partially intact around the hole it punched. Sorting longest
      first makes the result independent of dictionary order.

    Fragments shorter than `MIN_REDACT_LEN` are dropped: they match so much
    ordinary text that redacting them would destroy the log's usefulness
    while protecting a value too small to be a real credential anyway (the
    schema layer refuses to store one that short).
    """
    fragments: set[str] = set()
    for value in values:
        if not value:
            continue
        fragments.add(value)
        if "\n" in value or "\r" in value:
            for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                stripped = line.strip()
                if stripped:
                    fragments.add(stripped)
    return tuple(sorted((f for f in fragments if len(f) >= MIN_REDACT_LEN), key=len, reverse=True))


def redact(text_value: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Strip anything that looks like a credential out of run output.

    Belt and braces: the token is passed to git via an askpass helper
    precisely so it never appears in a command line or a URL, but output
    is persisted to the database, streamed over a WebSocket and written to
    a log file, so one leak would be permanent and widely readable.

    The same applies with more force to user-defined secrets, which are
    injected as environment variables and are therefore one `set -x`, one
    `env` call or one stack trace away from stdout.
    """
    result = text_value
    for secret in expand_secret_values(extra_secrets):
        result = result.replace(secret, "***redacted***")
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub(
            lambda m: "https://***redacted***@" if m.group(0).startswith("https://") else "***redacted***",
            result,
        )
    return result


# --------------------------------------------------------------------------
# Clone
# --------------------------------------------------------------------------


def normalise_clone_url(url: str) -> str:
    """Validate and canonicalise a repository URL.

    Only https is accepted. `git@host:org/repo` and `ssh://` are refused
    because they would authenticate as the *server account* using whatever
    key sits in its `~/.ssh`, quietly sidestepping the per-user PAT model
    and giving every user the union of the server's access. `file://` and
    bare local paths are refused because they would turn "register a repo"
    into "read any file the server can read".
    """
    candidate = url.strip()
    if not candidate:
        raise RepoRunError("Repository URL is required.")
    if candidate.startswith("git@") or candidate.startswith("ssh://"):
        raise RepoRunError(
            "SSH URLs aren't supported - they would use the server's key rather than your token. "
            "Use the HTTPS clone URL instead."
        )
    parsed = urlparse(candidate)
    if parsed.scheme != "https":
        raise RepoRunError("Repository URL must start with https://")
    if not parsed.netloc or not parsed.path.strip("/"):
        raise RepoRunError("Repository URL looks incomplete - expected https://host/org/repo")
    if "@" in parsed.netloc:
        raise RepoRunError("Don't put credentials in the URL - save a token in Settings instead.")
    # Drop any query/fragment: they are meaningless for a clone and are a
    # place to smuggle something past the checks above.
    return urlunparse(("https", parsed.netloc, parsed.path.rstrip("/"), "", "", ""))


def repo_host(url: str) -> str:
    """The hostname a repo lives on, used to pick which of the user's
    tokens applies (github.com vs an enterprise instance)."""
    return urlparse(url).netloc.lower()


def _write_askpass(sandbox: Sandbox, token: str) -> Path:
    """Write a helper that feeds credentials to git over stdout.

    Git offers several ways to authenticate and only this one keeps the
    secret out of everything that gets recorded: an embedded URL
    (`https://token@host/...`) is visible in `ps` output to every user on
    the box, ends up in git's own error messages, and is written verbatim
    into `.git/config` inside the sandbox. `GIT_ASKPASS` passes it over a
    pipe instead.

    The token is placed in the helper's environment, not its text, so it
    is never written to disk in any form.
    """
    helper = sandbox.root / "askpass.sh"
    helper.write_text(
        "#!/bin/sh\n"
        "# Git calls this with a prompt; answer the username prompt with a\n"
        "# placeholder and the password prompt with the token.\n"
        'case "$1" in\n'
        "  Username*) printf '%s' \"$THANOS_GIT_USERNAME\" ;;\n"
        "  *) printf '%s' \"$THANOS_GIT_TOKEN\" ;;\n"
        "esac\n"
    )
    helper.chmod(0o700)
    del token  # never written into the helper itself - passed via env at call time
    return helper


def resolve_entry_file(repo_dir: Path, entry_path: str) -> Path:
    """Resolve a script's entry path inside the working copy, refusing to
    escape it.

    Both halves matter. The textual check rejects the obvious
    `../../etc/passwd`. The `resolve()` comparison additionally catches a
    *symlink* committed into the repo that points outside it - which the
    textual check cannot see, and which is the realistic version of this
    problem since anyone can commit a symlink.
    """
    cleaned = (entry_path or "").strip().lstrip("/")
    if not cleaned:
        raise RepoRunError("Entry file path is required.")
    if "\x00" in cleaned:
        raise RepoRunError("Entry file path contains invalid characters.")

    repo_root = repo_dir.resolve()
    candidate = (repo_root / cleaned).resolve()
    if candidate != repo_root and repo_root not in candidate.parents:
        raise RepoRunError(f"Entry file '{entry_path}' resolves outside the repository.")
    if not candidate.exists():
        raise RepoRunError(f"'{entry_path}' does not exist in this repository at the checked-out ref.")
    if not candidate.is_file():
        raise RepoRunError(f"'{entry_path}' is not a file.")
    return candidate


def directory_size_bytes(path: Path) -> int:
    """Total size of a directory tree, not following symlinks.

    `os.walk` with `followlinks=False` (the default) matters here: a repo
    containing a symlink to `/` would otherwise make this walk the entire
    filesystem.
    """
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


@dataclass
class RunOutcome:
    exit_code: int
    lines: list[str] = field(default_factory=list)
    timed_out: bool = False


async def _stream_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    on_line,
    secrets: tuple[str, ...] = (),
    stdin_text: str | None = None,
) -> RunOutcome:
    """Run one command in the sandbox, streaming its output line by line.

    Deliberately `create_subprocess_exec`, never `..._shell`: an argv list
    has no quoting semantics for a repo name or a ref to escape from. The
    one place a shell is genuinely needed (the user's own setup snippet) is
    handled by passing it to `bash` on **stdin**, so even there the text is
    data being read rather than a command line being assembled.

    Output is bounded the same way the built-in runner bounds it, and the
    pipe keeps being drained after the cap so a chatty process can't
    deadlock against a full buffer.
    """
    # Computed here, in the parent, and captured by the closure: see
    # `_current_task_count` for why this cannot happen after the fork.
    nproc_limit = await asyncio.to_thread(_nproc_limit)

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        preexec_fn=lambda: _apply_rlimits(nproc_limit),  # noqa: PLW1509 - the whole point is to constrain the child
        limit=_STREAM_CHUNK_BYTES,
    )

    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    lines: list[str] = []
    chars = 0
    truncated = False
    max_lines = settings.script_max_output_lines
    max_chars = settings.script_max_output_chars

    # How much of a partial line to hold back before flushing it, so that a
    # secret straddling the cut is still matched as one string. Redaction
    # runs on whatever string it is handed, so a value split across two
    # flushes matches neither half and would reach the database, the log
    # file and the live WebSocket in the clear.
    longest_secret = max((len(s) for s in expand_secret_values(secrets)), default=0)
    hold_back = max(longest_secret - 1, 0)

    def _emit(chunk: bytes) -> None:
        """Redact one output line (or partial line) and record it."""
        nonlocal chars, truncated
        line = redact(chunk.decode("utf-8", errors="replace"), secrets)
        if not truncated and len(lines) < max_lines and chars < max_chars:
            lines.append(line)
            chars += len(line) + 1
        elif not truncated:
            truncated = True
            lines.append(f"[thanos] output truncated - exceeded {max_lines} lines / {max_chars} characters")
        on_line(line)

    async def _read() -> None:
        assert proc.stdout is not None
        # Bytes read but not yet emitted: either an incomplete trailing
        # line, or the tail held back from an oversized one.
        pending = bytearray()
        while True:
            # Deliberately NOT readline(): when a line exceeds the stream
            # limit, StreamReader.readline() *clears its internal buffer*
            # before raising ValueError (see its docstring), so a fallback
            # read() afterwards returns only whatever arrived later - the
            # already-buffered chunk is gone. A single 256KB+ line (a JSON
            # dump, a base64 blob, a \r progress bar) therefore silently
            # destroyed almost the entire run log. Reading raw chunks and
            # splitting lines ourselves never discards anything.
            raw = await proc.stdout.read(_STREAM_CHUNK_BYTES)
            if not raw:
                break
            pending.extend(raw)

            # Emit every line that is definitely complete.
            while True:
                newline = pending.find(b"\n")
                if newline == -1:
                    break
                _emit(bytes(pending[:newline]))
                del pending[: newline + 1]

            # The remainder is an unterminated line. Once it grows past a
            # whole chunk it has to be flushed to keep memory bounded, but
            # keep `hold_back` bytes so a secret spanning the cut is still
            # intact on the next pass.
            if len(pending) > _STREAM_CHUNK_BYTES:
                cut = len(pending) - hold_back
                if cut > 0:
                    _emit(bytes(pending[:cut]))
                    del pending[:cut]

        # EOF: whatever is left is a final unterminated line.
        if pending:
            _emit(bytes(pending))

    timed_out = False
    try:
        await asyncio.wait_for(_read(), timeout=timeout)
        exit_code = await proc.wait()
    except asyncio.TimeoutError:
        timed_out = True
        _kill_tree(proc)
        message = f"[thanos] killed after {timeout}s timeout"
        lines.append(message)
        on_line(message)
        exit_code = -1
        await proc.wait()
    except asyncio.CancelledError:
        # Somebody cancelled the run, or the server is shutting down. The
        # child is in its own process group and would otherwise keep running
        # with nothing supervising it - a cancelled deployment that carries
        # on deploying is worse than one that never started. Kill the group
        # and reap it before letting the cancellation propagate, so the
        # process is really gone by the time the sandbox is deleted out from
        # under it.
        _kill_tree(proc)
        with contextlib.suppress(Exception):
            await proc.wait()
        raise

    return RunOutcome(exit_code=exit_code, lines=lines, timed_out=timed_out)


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the process *group*, not just the process we launched.

    `_apply_rlimits` called `setsid`, so the child leads its own group and
    everything it spawned is in that group. Killing only the direct child
    would leave a `go build`, a `pip download` or a backgrounded job of the
    user's running with nothing supervising them.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    except Exception:  # noqa: BLE001 - last resort
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def clone_repo(
    *,
    sandbox: Sandbox,
    url: str,
    ref: str,
    token: str | None,
    on_line,
    timeout: int | None = None,
) -> None:
    """Shallow-clone `url` at `ref` into the sandbox's repo directory.

    `--depth 1` because a run needs one working tree, not a decade of
    history: it is dramatically faster and it is also the cheapest possible
    defence against someone registering a repo whose history is enormous.

    Credentials go through GIT_ASKPASS (see `_write_askpass`); `git`'s own
    interactive prompts are disabled so that a missing or wrong token fails
    immediately with a clear message instead of hanging forever waiting for
    a terminal that will never answer.
    """
    timeout = timeout or settings.repo_clone_timeout_seconds
    env = build_environment(sandbox)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GCM_INTERACTIVE": "never",
        }
    )
    secrets: tuple[str, ...] = ()
    if token:
        askpass = _write_askpass(sandbox, token)
        env["GIT_ASKPASS"] = str(askpass)
        env["THANOS_GIT_USERNAME"] = "x-access-token"
        env["THANOS_GIT_TOKEN"] = token
        secrets = (token,)

    argv = ["git", "clone", "--depth", "1", "--single-branch", "--no-tags"]
    if ref:
        argv += ["--branch", ref]
    argv += ["--", url, str(sandbox.repo)]

    on_line(f"[thanos] cloning {url}" + (f" @ {ref}" if ref else " (default branch)"))
    outcome = await _stream_process(
        argv,
        cwd=sandbox.root,
        env=env,
        timeout=timeout,
        on_line=on_line,
        secrets=secrets,
    )
    if outcome.exit_code != 0:
        raise RepoRunError(_clone_failure_message(outcome, has_token=bool(token), ref=ref))

    # The askpass helper has done its job; remove it so the user's own
    # setup script cannot invoke it to print the token back out.
    (sandbox.root / "askpass.sh").unlink(missing_ok=True)

    size = await asyncio.to_thread(directory_size_bytes, sandbox.repo)
    limit = settings.repo_max_clone_mb * 1024 * 1024
    if limit and size > limit:
        raise RepoRunError(
            f"Repository checkout is {size // (1024 * 1024)} MB, over the "
            f"{settings.repo_max_clone_mb} MB limit for a single run."
        )
    on_line(f"[thanos] checkout ready ({size // 1024} KB)")


def _clone_failure_message(outcome: RunOutcome, *, has_token: bool, ref: str) -> str:
    """Turn git's output into something the user can act on.

    Git reports "repository not found" for a private repo you can't see,
    which sends people hunting for a typo when the real answer is "your
    token is missing or lacks access". Worth translating.
    """
    tail = "\n".join(outcome.lines[-8:])
    if outcome.timed_out:
        return f"Clone timed out after {settings.repo_clone_timeout_seconds}s.\n{tail}"
    lowered = tail.lower()
    if "could not find remote branch" in lowered or "remote branch" in lowered and "not found" in lowered:
        return f"Branch or tag '{ref}' doesn't exist in this repository.\n{tail}"
    if "authentication failed" in lowered or "invalid username or password" in lowered:
        return "GitHub rejected the token. Check it hasn't expired and has 'repo' (or Contents: read) access.\n" + tail
    if "repository not found" in lowered or "not found" in lowered:
        if not has_token:
            return (
                "Repository not found. If it's private, save a GitHub token in Settings - "
                "without one Thanos can only clone public repositories.\n" + tail
            )
        return (
            "Repository not found, or your token doesn't grant access to it. "
            "Check the URL and the token's scopes.\n" + tail
        )
    return f"Clone failed (exit {outcome.exit_code}).\n{tail}"


async def run_setup(
    *,
    sandbox: Sandbox,
    setup_command: str,
    on_line,
    timeout: int,
    extra_env: dict[str, str] | None = None,
) -> RunOutcome:
    """Run the user's own preparation snippet inside the sandbox.

    This is where `pip install -r requirements.txt`, `go mod download` or
    `npm ci` belong. Thanos ships and manages no toolchains by design: the
    user knows what their code needs far better than this app does, and the
    environment it writes into is thrown away afterwards, so there is
    nothing to conflict with anyone else's run.

    Passed to bash on stdin rather than as `-c "..."` so the snippet is
    never interpolated into a command line.

    Secrets are injected here as well as into the entry point: installing
    from a private package index needs the credential at *setup* time, and
    withholding it would push people towards hard-coding it instead.
    """
    on_line("[thanos] running setup")
    env = build_environment(sandbox, extra_env)
    # `-e` so a failed install stops here with a clear error, instead of
    # letting the entry point run against half-installed dependencies and
    # fail later in a much more confusing way.
    return await _stream_process(
        ["bash", "-euo", "pipefail", "-s"],
        cwd=sandbox.repo,
        env=env,
        timeout=timeout,
        on_line=on_line,
        stdin_text=setup_command,
    )


async def run_entry(
    *,
    sandbox: Sandbox,
    entry_file: Path,
    args: list[str],
    on_line,
    timeout: int,
    extra_env: dict[str, str] | None = None,
) -> RunOutcome:
    """Execute the repo's entry point with bash.

    Runs from the *entry file's own directory*, which is what makes
    relative paths inside a script behave the way they do when the author
    runs it locally - the single most common source of "works on my
    machine" failures in this kind of tool.

    The file is passed as an argument rather than piped to stdin so that
    `$0`, `${BASH_SOURCE[0]}` and therefore `cd "$(dirname "$0")"` all
    resolve to the real checked-out path. Stage rewriting (see
    `services/stages.py`) depends on that too: it edits this file in place,
    which is only invisible because the file keeps its identity.
    """
    env = build_environment(sandbox, extra_env)
    argv = [*SHELL_COMMAND, str(entry_file), *args]
    on_line(f"[thanos] running {entry_file.name}")
    return await _stream_process(
        argv,
        cwd=entry_file.parent,
        env=env,
        timeout=timeout,
        on_line=on_line,
    )
