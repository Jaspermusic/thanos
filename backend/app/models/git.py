"""Git-backed scripts: run code straight out of a GitHub repository.

The original script registry (`models/script.py`) assumes the code already
lives on the server: an admin puts a file under `scripts/`, registers its
path, and everyone runs that. That is fine for the handful of blessed
operational scripts, but it makes every new automation an admin+deploy
ceremony, which is exactly the friction this app exists to remove.

This module adds the other half: a user points Thanos at a repo they
already maintain, names a file inside it, and runs it. Think Jenkins, but
for the Python/Shell/Go work an SRE team actually keeps in git.

Two deliberate design choices:

- **Ownership mirrors Notes, not the script registry.** A repo script is
  personal by default and can be shared with one team, reusing
  `security.can_edit_team` so revoking someone's edit access on an
  application also revokes their access to that application's automations.
  There is one permission model in this app, not three.
- **Nothing here trusts the repo.** The path, ref and entry file are all
  treated as untrusted input and are validated at run time
  (`services/repo_runner.py`), not at registration time - a repo's
  contents can change between registering and running, so registration-time
  checks would be security theatre.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class GitCredential(Base):
    """One user's Personal Access Token for a git host.

    Stored encrypted (see `services/secrets.py`) and never returned to
    anyone, including its owner and including admins - the API only ever
    exposes "configured yes/no" plus the last four characters, which is
    enough for someone to recognise which of their tokens is saved and not
    enough to use it.

    Per user rather than per repo or global on purpose: the token is that
    person's identity against GitHub. A shared service token would make
    every clone look like the same actor in GitHub's audit log and would
    let anyone who can register a repo borrow someone else's access.
    """

    __tablename__ = "git_credentials"
    __table_args__ = (UniqueConstraint("user_id", "host", name="uq_git_credential_user_host"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    host: Mapped[str] = mapped_column(String(255), default="github.com", index=True)
    """Which git host this token authenticates against. Keyed alongside
    user_id so someone can hold separate tokens for github.com and an
    internal GitHub Enterprise instance without one overwriting the other."""
    encrypted_token: Mapped[str] = mapped_column(Text)
    token_hint: Mapped[str] = mapped_column(String(8), default="")
    """Trailing characters of the token, shown back to its owner so they
    can tell which credential is stored. Never the whole thing."""
    label: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    """When a clone last authenticated with this token - so a user can tell
    at a glance whether the token they saved is actually being used, and
    spot one that silently stopped working."""


class GitRepo(Base):
    """A registered repository plus the default branch/tag to check out."""

    __tablename__ = "git_repos"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    url: Mapped[str] = mapped_column(String(512))
    """HTTPS clone URL. SSH URLs are rejected at the schema layer: they
    would authenticate with whatever key happens to sit in the server
    account's ~/.ssh, i.e. the *server's* identity rather than the
    requesting user's, silently bypassing the per-user PAT model."""
    default_ref: Mapped[str] = mapped_column(String(255), default="")
    """Branch, tag or commit to check out when a script doesn't name its
    own. Empty means "whatever the remote's default branch is", which
    keeps working if the repo renames master to main."""
    description: Mapped[str] = mapped_column(Text, default="")

    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    team_id: Mapped[int | None] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True, default=None
    )
    """NULL for a personal repo, set to share it with one application team
    - identical semantics to `Note.team_id`, including the deliberate
    exclusion of team *viewers* (everyone is a viewer of every team, so
    including them would mean sharing with the whole company)."""

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class RepoScript(Base):
    """A runnable entry point inside a registered repo."""

    __tablename__ = "repo_scripts"

    id: Mapped[int] = mapped_column(primary_key=True)
    repo_id: Mapped[int] = mapped_column(ForeignKey("git_repos.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    description: Mapped[str] = mapped_column(Text, default="")

    entry_path: Mapped[str] = mapped_column(String(512))
    """Path to the file to execute, relative to the repo root. Validated
    against traversal at run time, once the working copy exists and
    symlinks can actually be resolved - a check done at registration time
    could be defeated by simply changing the repo afterwards."""
    ref: Mapped[str] = mapped_column(String(255), default="")
    """Per-script override of the repo's `default_ref`; empty inherits it."""
    runtime: Mapped[str] = mapped_column(String(32), default="shell")
    """Vestigial. The runner executes bash and nothing else, so this is no
    longer read anywhere. The column is kept because this app's migration
    helper only ever ADDs columns - dropping it would mean hand-writing a
    table rebuild for a value nothing consumes."""
    setup_command: Mapped[str] = mapped_column(Text, default="")
    """Optional shell snippet run in the sandbox before the entry point -
    `pip install -r requirements.txt`, `go mod download`, `npm ci`. Deliberately
    the user's own responsibility: Thanos installs and manages no
    toolchains, it just gives their commands a private, disposable place to
    write to."""
    args: Mapped[str] = mapped_column(Text, default="")
    """Fixed arguments appended to the entry point, parsed with shlex."""
    timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    """Per-script override of the global script timeout, clamped to the
    configured maximum so one script can't pin a worker indefinitely."""
    venv_mode: Mapped[str] = mapped_column(String(8), default="off")
    """'on' to create a throwaway Python virtualenv for the run, 'off' not
    to. 'auto' also exists but only as a legacy value from when Thanos
    guessed a runtime per file; it is treated as 'off' and is not offered
    in the UI. See `repo_runner.wants_virtualenv` for why this is worth a
    checkbox rather than being left to the script."""
    go_mode: Mapped[str] = mapped_column(String(8), default="off")
    """'on' to provision a sandboxed Go toolchain environment (GOPATH,
    GOMODCACHE, GOCACHE, GOBIN all inside the run's own directory) before
    the script starts, 'off' not to. Mirrors `venv_mode` deliberately: the
    two are the same idea applied to two toolchains, and a script that
    builds a Go binary and drives it from Python may want both."""
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    flow_json: Mapped[list] = mapped_column(JSON, default=list)
    """The stage names last seen in this script, cached purely so the UI can
    draw the pipeline before a run starts.

    Deliberately a *cache of the flow, not a copy of the script*. Thanos
    never stores anyone's code: the repo is the single source of truth and
    is re-cloned on every run, at which point this is refreshed from what
    was actually pulled. So a stale entry here is cosmetic and self-heals,
    and there is no path where Thanos runs one thing while showing another.
    """
    flow_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    flow_ref: Mapped[str] = mapped_column(String(255), default="")
    """Which ref the cached flow came from, so the UI can say "this is from
    main, you're about to run a tag" instead of silently showing stages
    that belong to different code."""

    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    team_id: Mapped[int | None] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True, default=None
    )
    """Sharing scope, same rules as `GitRepo.team_id`. Held on the script
    as well as the repo so a user can keep a private script pointing at a
    repo their team shares."""

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class UserSecret(Base):
    """A named secret one user (or one team) can expose to their runs.

    The GitHub Actions model, deliberately: a run never contains a
    credential in its source, it names one, and the platform injects the
    value as an environment variable at execution time. That is what makes
    it safe to keep automation in a repo other people can read.

    Three properties this type has to guarantee, all of which are tested:

    - **Write-only.** The plaintext is never returned by any endpoint, to
      anybody, including the owner and including admins. The API exposes
      the name, a length, and a four-character hint - enough to recognise
      which secret is stored, useless for impersonating it.
    - **Encrypted at rest** under a key label distinct from the PAT store,
      so a bug that confuses the two ciphertext types fails closed instead
      of decrypting across purposes.
    - **Redacted from output.** Every value in scope for a run is fed to
      `repo_runner.redact` before a single line is streamed, persisted or
      logged, because the most likely way a secret escapes is not an
      attack - it is `set -x`, or a stack trace, or someone debugging with
      `env`.

    Sharing mirrors Notes and repo scripts (personal by default, optionally
    scoped to one team's *editors*) so there is one permission model in
    this app rather than a fourth one to reason about.
    """

    __tablename__ = "user_secrets"
    __table_args__ = (
        # Uniqueness is per (owner, team, name). A NULL team_id means
        # personal; SQLite treats NULLs as distinct in a UNIQUE index, so
        # this constraint does not actually stop two personal secrets with
        # the same name - the router enforces that explicitly. Kept anyway
        # as a backstop for the non-NULL (team) case.
        UniqueConstraint("user_id", "team_id", "name", name="uq_user_secret_scope_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    """The environment variable the value is injected as. Constrained at the
    schema layer to `[A-Z_][A-Z0-9_]*` - not cosmetic: a name containing
    `=` or a NUL byte could otherwise smuggle a second, unintended variable
    into the child's environment."""
    encrypted_value: Mapped[str] = mapped_column(Text)
    value_hint: Mapped[str] = mapped_column(String(8), default="")
    value_length: Mapped[int] = mapped_column(Integer, default=0)
    """Plaintext length, kept so the UI can say "32 characters" and a user
    can spot a truncated paste without the value being readable."""
    description: Mapped[str] = mapped_column(Text, default="")

    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    team_id: Mapped[int | None] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True, default=None
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    """Set when a run actually injected this secret. The cheapest way for
    someone to find the stale credentials they can safely delete, and the
    fastest way to notice one being used by something they forgot about."""


class RepoScriptSchedule(Base):
    """A cron schedule that fires one runner script.

    Separate from `ScriptSchedule` rather than a nullable-FK union of the
    two: that model's `script_name` is a real foreign key to
    `script_entries.name` with ON UPDATE CASCADE, and making it optional
    would trade a database-enforced guarantee for an application-level
    "exactly one of these two is set" check that nothing stops a future
    bug from violating. Two small tables beat one ambiguous one.
    """

    __tablename__ = "repo_script_schedules"

    id: Mapped[int] = mapped_column(primary_key=True)
    repo_script_id: Mapped[int] = mapped_column(ForeignKey("repo_scripts.id", ondelete="CASCADE"), index=True)
    cron_expression: Mapped[str] = mapped_column(String(64))
    timezone: Mapped[str] = mapped_column(String(64), default="IST")
    args: Mapped[str] = mapped_column(Text, default="")
    """Extra arguments appended to the script's own, for this schedule only -
    so one script can serve a nightly `--full` run and an hourly `--quick`
    one without being registered twice."""
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    """Whose credentials and secrets the scheduled run executes with.

    The single most important field here. A cron run has no HTTP caller to
    take an identity from, so without this it would have to run as nobody -
    meaning no PAT (private repos stop working the moment they are
    scheduled) or, far worse, some shared identity that quietly grants
    every scheduled script access to every user's secrets. It is the
    creator, captured at creation time.
    """

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
