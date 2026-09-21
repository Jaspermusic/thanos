"""Schemas for the git-backed script runner.

Validation here is the *first* line of defence, not the only one: every
value that reaches a subprocess is re-checked at run time by
`services/repo_runner.py` against the working copy that actually exists.
These rules exist to give the user a clear, immediate error at the point
they typed the wrong thing, rather than a confusing one ten seconds into a
clone.
"""

from __future__ import annotations

import re
import shlex
from datetime import datetime

from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, Field, field_validator

from app.config import settings
from app.services.repo_runner import GO_MODES, MIN_REDACT_LEN, VENV_MODES, RepoRunError, normalise_clone_url

# Kept in lockstep with the redactor's floor: a value the log scrubber
# cannot match is a value this app cannot promise to keep out of run
# output, so it must not be storable in the first place.
_MIN_SECRET_LEN = MIN_REDACT_LEN


class GitCredentialIn(BaseModel):
    """A Personal Access Token being saved. Write-only in both directions:
    there is no schema anywhere that returns `token`."""

    token: str = Field(min_length=1, max_length=1024)
    host: str = Field(default="github.com", max_length=255)
    label: str = Field(default="", max_length=128)

    @field_validator("token")
    @classmethod
    def _clean_token(cls, value: str) -> str:
        # Pasting from a terminal or a browser very often brings along a
        # trailing newline or stray spaces, which would otherwise be sent
        # to GitHub verbatim and rejected as an invalid credential - a
        # genuinely baffling failure to debug.
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Token cannot be blank.")
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("A token cannot contain spaces or line breaks - check for a truncated paste.")
        return cleaned

    @field_validator("host")
    @classmethod
    def _clean_host(cls, value: str) -> str:
        return (value or "github.com").strip().lower() or "github.com"


class GitCredentialOut(BaseModel):
    """What the owner is allowed to see about their own stored token."""

    host: str
    label: str
    configured: bool
    hint: str
    """Last four characters only - enough to recognise which token is
    saved, useless to anyone who steals the response."""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_used_at: datetime | None = None


class GitRepoBase(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=512)
    default_ref: str = Field(default="", max_length=255)
    description: str = Field(default="", max_length=4000)
    team_id: int | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Name is required.")
        return cleaned

    @field_validator("url")
    @classmethod
    def _clean_url(cls, value: str) -> str:
        return _validate_clone_url(value)

    @field_validator("default_ref")
    @classmethod
    def _clean_ref(cls, value: str) -> str:
        return _validate_ref(value)


class GitRepoCreate(GitRepoBase):
    pass


class GitRepoUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    url: str | None = Field(default=None, min_length=1, max_length=512)
    default_ref: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=4000)
    team_id: int | None = None
    share: bool = False
    """Whether `team_id` is being changed. Needed because `None` is a
    meaningful value here (un-share, make personal) and so cannot double as
    "field not supplied"."""

    @field_validator("url")
    @classmethod
    def _clean_url(cls, value: str | None) -> str | None:
        return None if value is None else _validate_clone_url(value)

    @field_validator("default_ref")
    @classmethod
    def _clean_ref(cls, value: str | None) -> str | None:
        return None if value is None else _validate_ref(value)


class GitRepoOut(BaseModel):
    id: int
    name: str
    url: str
    default_ref: str
    description: str
    team_id: int | None
    team_name: str | None
    owner_username: str | None
    is_owner: bool
    script_count: int
    created_at: datetime
    updated_at: datetime


class RepoScriptBase(BaseModel):
    repo_id: int
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=4000)
    entry_path: str = Field(min_length=1, max_length=512)
    ref: str = Field(default="", max_length=255)
    setup_command: str = Field(default="", max_length=8000)
    args: str = Field(default="", max_length=2000)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86_400)
    venv_mode: str = Field(default="off", max_length=8)
    go_mode: str = Field(default="off", max_length=8)
    is_enabled: bool = True
    team_id: int | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Name is required.")
        return cleaned

    @field_validator("entry_path")
    @classmethod
    def _clean_entry_path(cls, value: str) -> str:
        return _validate_entry_path(value)

    @field_validator("ref")
    @classmethod
    def _clean_ref(cls, value: str) -> str:
        return _validate_ref(value)

    @field_validator("venv_mode")
    @classmethod
    def _clean_venv_mode(cls, value: str) -> str:
        return _validate_venv_mode(value)

    @field_validator("go_mode")
    @classmethod
    def _clean_go_mode(cls, value: str) -> str:
        return _validate_go_mode(value)

    @field_validator("args")
    @classmethod
    def _clean_args(cls, value: str) -> str:
        return _validate_shell_args(value)


class RepoScriptCreate(RepoScriptBase):
    pass


class RepoScriptUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=4000)
    entry_path: str | None = Field(default=None, min_length=1, max_length=512)
    ref: str | None = Field(default=None, max_length=255)
    setup_command: str | None = Field(default=None, max_length=8000)
    args: str | None = Field(default=None, max_length=2000)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86_400)
    venv_mode: str | None = Field(default=None, max_length=8)
    go_mode: str | None = Field(default=None, max_length=8)
    is_enabled: bool | None = None
    team_id: int | None = None
    share: bool = False

    @field_validator("venv_mode")
    @classmethod
    def _clean_venv_mode(cls, value: str | None) -> str | None:
        return None if value is None else _validate_venv_mode(value)

    @field_validator("go_mode")
    @classmethod
    def _clean_go_mode(cls, value: str | None) -> str | None:
        return None if value is None else _validate_go_mode(value)

    @field_validator("args")
    @classmethod
    def _clean_args(cls, value: str | None) -> str | None:
        return None if value is None else _validate_shell_args(value)

    @field_validator("entry_path")
    @classmethod
    def _clean_entry_path(cls, value: str | None) -> str | None:
        return None if value is None else _validate_entry_path(value)

    @field_validator("ref")
    @classmethod
    def _clean_ref(cls, value: str | None) -> str | None:
        return None if value is None else _validate_ref(value)


class RepoScriptOut(BaseModel):
    id: int
    repo_id: int
    repo_name: str
    repo_url: str
    name: str
    description: str
    entry_path: str
    ref: str
    effective_ref: str
    setup_command: str
    args: str
    timeout_seconds: int | None
    venv_mode: str
    go_mode: str
    is_enabled: bool
    team_id: int | None
    team_name: str | None
    owner_username: str | None
    is_owner: bool
    schedule_count: int
    flow: list[str]
    """Stage names from the last run or refresh. Empty means either "no
    stage markers" or "never run" - the UI distinguishes them with
    `flow_updated_at`."""
    flow_updated_at: datetime | None
    flow_ref: str
    created_at: datetime
    updated_at: datetime


class RepoRunRequest(BaseModel):
    task_ref: str = Field(default="adhoc", max_length=200)
    args: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("args")
    @classmethod
    def _clean_args(cls, value: list[str]) -> list[str]:
        for item in value:
            if len(item) > 2000:
                raise ValueError("Each argument must be 2000 characters or fewer.")
        return value


class RepoRunResponse(BaseModel):
    run_id: str
    job_number: int = 0
    """Durable identifier for this run, shown in the UI as "#412" and used
    by every runs endpoint. Defaults to 0 only so the field is additive for
    any client compiled against the previous shape."""
    warning: str | None = None
    """Set when the run started but something is likely to make it fail -
    currently only "you have no token saved". Deliberately not an error:
    public repos clone fine without one."""


class RunArtifactOut(BaseModel):
    """One file a run left behind in $THANOS_ARTIFACTS_DIR."""

    name: str
    """Relative path with forward slashes - never absolute, never
    containing '..'. Sanitised at collection time; the download endpoint
    re-checks it anyway."""
    size_bytes: int


class RunSummaryOut(BaseModel):
    """One row in a script's run history.

    Deliberately excludes `output`: a history list of twenty runs would
    otherwise ship megabytes of logs to draw twenty lines of text.
    """

    job_number: int
    run_id: str
    script_id: int | None
    script_name: str
    task_ref: str
    triggered_by: str
    status: str
    """One of running | success | failed | cancelled. Derived, not stored:
    'running' is `finished_at IS NULL`, which is the single source of truth
    for whether a run is still going."""
    returncode: int
    duration_s: float
    started_at: datetime
    finished_at: datetime | None
    stages: list[dict] = Field(default_factory=list)
    artifact_count: int = 0


class RunDetailOut(RunSummaryOut):
    """A single run, with everything the run panel needs to render it."""

    output: str
    args: list[str] = Field(default_factory=list)
    artifacts: list[RunArtifactOut] = Field(default_factory=list)


class RunCancelResponse(BaseModel):
    cancelled: bool
    """False when the run had already finished - not an error, just a race
    the user lost."""
    detail: str = ""


class FlowOut(BaseModel):
    """The stage pipeline last seen in a script.

    A cache of what was in the repo, never a copy of it - `stale` is how
    the UI says so, because a flow read from a different ref than the one
    about to run would otherwise look authoritative.
    """

    stages: list[str]
    updated_at: datetime | None
    ref: str
    stale: bool


def _validate_clone_url(value: str) -> str:
    """Rejects SSH URLs and URLs with embedded credentials.

    SSH matters most: it would authenticate with whatever key sits in the
    server account's ~/.ssh - the *server's* identity rather than the
    requesting user's - quietly defeating the whole per-user PAT model.
    """
    try:
        return normalise_clone_url(value)
    except RepoRunError as exc:
        raise ValueError(str(exc)) from exc


def _validate_entry_path(value: str) -> str:
    """Textual containment check on the path inside the repo.

    Only the first of two checks: `repo_runner.resolve_entry_file` repeats
    it against the real checkout, where symlinks can finally be resolved. A
    repo's contents can change between saving this and running it, so this
    check alone could never be sufficient.
    """
    cleaned = value.strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        raise ValueError("Entry path is required, e.g. scripts/deploy.py")
    if ".." in cleaned.split("/"):
        raise ValueError("Entry path cannot contain '..' - it must stay inside the repository.")
    if cleaned == ".git" or cleaned.startswith(".git/"):
        raise ValueError("Entry path cannot point inside the .git directory.")
    return cleaned


def _validate_shell_args(value: str) -> str:
    """Reject an argument string the runner could not later split.

    `shlex.split` raises on an unbalanced quote. Without this the string
    saves happily and the failure surfaces much later - and for a
    *scheduled* run, in a background job with no HTTP response to carry
    the error, so it would look like a cron that simply never fires.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    try:
        shlex.split(cleaned)
    except ValueError as exc:
        raise ValueError(f"Arguments could not be parsed ({exc}) - check for an unclosed quote.") from exc
    return cleaned


def _validate_venv_mode(value: str) -> str:
    cleaned = (value or "auto").strip().lower()
    if cleaned not in VENV_MODES:
        raise ValueError(f"venv_mode must be one of: {', '.join(VENV_MODES)}.")
    return cleaned


def _validate_go_mode(value: str) -> str:
    cleaned = (value or "off").strip().lower()
    if cleaned not in GO_MODES:
        raise ValueError(f"go_mode must be one of: {', '.join(GO_MODES)}.")
    return cleaned


def _validate_ref(value: str | None) -> str:
    """Reject anything that isn't a plausible branch/tag/commit.

    The ref reaches `git clone --branch <ref>` as a distinct argv element,
    so there is no shell to escape from, but a leading dash would be parsed
    by git itself as an option - the one injection that argv separation
    does not prevent.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("-"):
        raise ValueError("A ref cannot start with '-'.")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("A ref cannot contain spaces.")
    for bad in ("..", "~", "^", ":", "?", "*", "[", "\\"):
        if bad in cleaned:
            raise ValueError(f"A ref cannot contain {bad!r}.")
    return cleaned


# ---------------------------------------------------------------------------
# Run secrets
# ---------------------------------------------------------------------------

_SECRET_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

# Names that would break, hijack or silently neuter the sandbox if a user
# could set them. PATH and LD_PRELOAD are the dangerous pair - either one
# lets a secret redirect what "python3" or any linked library actually is,
# turning a value the platform injects into arbitrary code execution under
# someone else's run. The rest are refused because overwriting them would
# quietly undo the isolation (HOME, TMPDIR) or produce failures that look
# nothing like their cause.
RESERVED_SECRET_NAMES = frozenset(
    {
        "PATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "BASH_ENV",
        "ENV",
        "IFS",
        "SHELL",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "VIRTUAL_ENV",
        "GIT_ASKPASS",
        "GIT_SSH_COMMAND",
        "GIT_CONFIG_GLOBAL",
        "GIT_TERMINAL_PROMPT",
    }
)


def _validate_secret_name(value: str) -> str:
    cleaned = (value or "").strip().upper()
    if not cleaned:
        raise ValueError("A secret needs a name.")
    if not _SECRET_NAME_RE.match(cleaned):
        raise ValueError(
            "A secret name must look like an environment variable: capital letters, "
            "digits and underscores only, and it cannot start with a digit. Example: DEPLOY_TOKEN."
        )
    if cleaned in RESERVED_SECRET_NAMES:
        raise ValueError(
            f"{cleaned} is reserved - it controls how the sandbox itself runs, so it cannot be "
            "overridden by a secret. Pick a different name."
        )
    if cleaned.startswith("THANOS_"):
        raise ValueError("Names beginning with THANOS_ are reserved for the platform's own variables.")
    return cleaned


class UserSecretCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    value: str = Field(min_length=1)
    description: str = Field(default="", max_length=500)
    team_id: int | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        return _validate_secret_name(value)

    @field_validator("value")
    @classmethod
    def _clean_value(cls, value: str) -> str:
        return _validate_secret_value(value)


class UserSecretUpdate(BaseModel):
    """Only the value and description are editable.

    Renaming is deliberately absent: the name *is* the reference every
    script uses, and a rename would break them all silently at the next
    run with no indication of why. Delete and re-create is the honest
    operation, and it makes the breakage visible.
    """

    value: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, max_length=500)
    team_id: int | None = None
    share: bool = False

    @field_validator("value")
    @classmethod
    def _clean_value(cls, value: str | None) -> str | None:
        return None if value is None else _validate_secret_value(value)


class UserSecretOut(BaseModel):
    """Metadata only. There is deliberately no schema anywhere in this app
    that returns a secret's value - not to its owner, not to an admin."""

    id: int
    name: str
    description: str
    hint: str
    value_length: int
    team_id: int | None
    team_name: str | None
    owner_username: str | None
    is_owner: bool
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None = None


def _validate_secret_value(value: str) -> str:
    # No .strip(): a secret's leading/trailing whitespace can be
    # significant, and silently altering a credential would produce an
    # authentication failure with no visible cause. Only a sole trailing
    # newline is removed, because that one is almost always an artefact of
    # `cat`-ing a key file rather than part of the value.
    cleaned = value[:-1] if value.endswith("\n") else value
    if not cleaned:
        raise ValueError("A secret cannot be empty.")
    if len(cleaned) < _MIN_SECRET_LEN:
        # Shorter values cannot be reliably scrubbed from run output
        # without mangling it, so accepting one would mean promising
        # protection this app cannot deliver.
        raise ValueError(
            f"A secret must be at least {_MIN_SECRET_LEN} characters, otherwise it cannot be "
            "reliably hidden from run logs."
        )
    if len(cleaned.encode("utf-8")) > settings.user_secret_max_value_bytes:
        raise ValueError(f"A secret cannot exceed {settings.user_secret_max_value_bytes // 1024} KB.")
    if "\x00" in cleaned:
        raise ValueError("A secret cannot contain a NUL byte - environment variables cannot carry one.")
    return cleaned


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------


class RepoScheduleBase(BaseModel):
    repo_script_id: int
    cron_expression: str = Field(min_length=1, max_length=64)
    timezone: str = Field(default="IST", max_length=64)
    args: str = Field(default="", max_length=2000)
    enabled: bool = True

    @field_validator("cron_expression")
    @classmethod
    def _clean_cron(cls, value: str) -> str:
        return _validate_cron(value)

    @field_validator("args")
    @classmethod
    def _clean_args(cls, value: str) -> str:
        return _validate_shell_args(value)


class RepoScheduleCreate(RepoScheduleBase):
    pass


class RepoScheduleUpdate(BaseModel):
    cron_expression: str | None = Field(default=None, min_length=1, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)
    args: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None

    @field_validator("cron_expression")
    @classmethod
    def _clean_cron(cls, value: str | None) -> str | None:
        return None if value is None else _validate_cron(value)

    @field_validator("args")
    @classmethod
    def _clean_args(cls, value: str | None) -> str | None:
        return None if value is None else _validate_shell_args(value)


class RepoScheduleOut(BaseModel):
    id: int
    repo_script_id: int
    script_name: str
    repo_name: str
    cron_expression: str
    timezone: str
    args: str
    enabled: bool
    owner_username: str | None
    is_owner: bool
    last_triggered_at: datetime | None
    next_run_at: datetime | None
    """Computed from the live APScheduler job, not from the expression, so
    what the user sees is what the server will actually do - including
    'never', when a schedule exists in the database but its job failed to
    register."""
    created_at: datetime
    updated_at: datetime


def _validate_cron(value: str) -> str:
    """Check the expression by building the real trigger.

    APScheduler's own parser is the only definition of what this app will
    accept that cannot drift, and it is what will run the job. A
    hand-written regex would inevitably disagree with it somewhere, and
    the failure would show up as a schedule that saves happily and then
    never fires.
    """
    cleaned = " ".join((value or "").split())
    if not cleaned:
        raise ValueError("A cron expression is required, e.g. '0 6 * * 1-5' for weekdays at 6am.")
    try:
        CronTrigger.from_crontab(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"{cleaned!r} is not a valid cron expression: {exc}. "
            "The format is 'minute hour day month weekday', e.g. '30 2 * * *' for 2:30am daily."
        ) from exc
    return cleaned
