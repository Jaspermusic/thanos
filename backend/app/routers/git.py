"""Git-backed script runner API.

Three resources, one permission model:

- **credentials** - a user's own PAT. Strictly private: no endpoint here
  returns a token to anybody, including admins, including its owner.
- **repos / repo scripts** - personal by default, optionally shared with
  one team, using exactly the same rules as Notes (`can_edit_team`), so
  revoking someone's edit access on an application also revokes their
  access to that application's automations. There is one permission model
  in this app, not three.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app import features
from app.config import settings
from app.database import get_db
from app.features import Feature
from app.models.git import GitCredential, GitRepo, RepoScript, RepoScriptSchedule, UserSecret
from app.models.script import ExecutionLog
from app.models.team import Team
from app.models.user import User
from app.schemas.git import (
    FlowOut,
    GitCredentialIn,
    GitCredentialOut,
    GitRepoCreate,
    GitRepoOut,
    GitRepoUpdate,
    RepoRunRequest,
    RepoRunResponse,
    RepoScheduleCreate,
    RepoScheduleOut,
    RepoScheduleUpdate,
    RepoScriptCreate,
    RepoScriptOut,
    RepoScriptUpdate,
    RunArtifactOut,
    RunCancelResponse,
    RunDetailOut,
    RunSummaryOut,
    UserSecretCreate,
    UserSecretOut,
    UserSecretUpdate,
)
from app.security import Role, assert_can_edit_team, get_current_user, require_feature, role_of
from app.services import audit, repo_run_service, repo_runner, run_access, script_runner, secrets, user_secrets

router = APIRouter(
    prefix="/api/git",
    tags=["git"],
    # Optional section: switching it off in Settings must remove the
    # endpoints too, not just hide the page.
    dependencies=[Depends(require_feature(Feature.runner))],
)


# ---------------------------------------------------------------------------
# Shared access helpers
# ---------------------------------------------------------------------------


# Defined in app.services.run_access so the WebSocket log stream enforces
# exactly the same rule; re-exported here under the original names to keep
# this module's call sites unchanged.
_editable_team_ids = run_access.editable_team_ids


def _visibility_filter(model, user: User, team_ids: set[int]):
    """Rows this user may see: their own, plus anything shared with a team
    they can edit."""
    clauses = [model.user_id == user.id]
    if team_ids:
        clauses.append(model.team_id.in_(team_ids))
    return or_(*clauses)


async def _team_names(db: AsyncSession, team_ids: set[int]) -> dict[int, str]:
    if not team_ids:
        return {}
    result = await db.execute(select(Team.id, Team.name).where(Team.id.in_(team_ids)))
    return {row.id: row.name for row in result}


async def _usernames(db: AsyncSession, user_ids: set[int]) -> dict[int, str]:
    if not user_ids:
        return {}
    result = await db.execute(select(User.id, User.username).where(User.id.in_(user_ids)))
    return {row.id: row.username for row in result}


async def _assert_shareable(db: AsyncSession, user: User, team_id: int | None) -> None:
    """Sharing with a team requires edit access to that team - otherwise
    anyone could push content into any team's shared space."""
    if team_id is not None:
        # In local mode there is nobody to share with, so the concept does
        # not exist. Refuse before checking team membership so the error
        # is honest ("not available") rather than misleading ("no access").
        if not features.is_enabled(Feature.sharing):
            raise HTTPException(status_code=404, detail="Not available in this deployment mode")
        await assert_can_edit_team(db, user, team_id)


async def _assert_secret_shareable(db: AsyncSession, user: User, team_id: int | None) -> None:
    """Sharing a *secret* with a team requires real editor membership.

    Separate from `_assert_shareable` because that one routes through
    `assert_can_edit_team`, which treats an admin as an editor of every
    team. For a repo or a script that shortcut is harmless. For a secret it
    is not: an admin could drop a value into a team they are not part of,
    and every subsequent run by that team would silently pick it up under a
    name the team's own scripts already reference. Planting a value into
    someone else's runs is the mirror image of reading theirs, and both are
    closed here.
    """
    if team_id is None:
        return
    if not features.is_enabled(Feature.sharing):
        raise HTTPException(status_code=404, detail="Not available in this deployment mode")
    if team_id not in await user_secrets.editor_team_ids(db, user.id):
        raise HTTPException(
            status_code=403,
            detail="You need editor access to that team to share a secret with it.",
        )


_owns_or_shared = run_access.owns_or_shared


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


@router.get("/credentials", response_model=list[GitCredentialOut])
async def list_credentials(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[GitCredentialOut]:
    """The current user's own tokens - metadata only, never the secret."""
    rows = (await db.execute(select(GitCredential).where(GitCredential.user_id == user.id))).scalars().all()
    return [
        GitCredentialOut(
            host=row.host,
            label=row.label,
            configured=True,
            hint=row.token_hint,
            created_at=row.created_at,
            updated_at=row.updated_at,
            last_used_at=row.last_used_at,
        )
        for row in rows
    ]


@router.put("/credentials", response_model=GitCredentialOut)
async def save_credential(
    payload: GitCredentialIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GitCredentialOut:
    """Store (or replace) the current user's token for one host.

    Idempotent upsert rather than create+update: from the user's point of
    view there is exactly one token per host, and making them delete before
    re-saving would be pure ceremony.
    """
    existing = (
        await db.execute(
            select(GitCredential).where(GitCredential.user_id == user.id, GitCredential.host == payload.host)
        )
    ).scalar_one_or_none()

    encrypted = secrets.encrypt(payload.token)
    hint = secrets.last4(payload.token)

    if existing is None:
        existing = GitCredential(user_id=user.id, host=payload.host)
        db.add(existing)
    existing.encrypted_token = encrypted
    existing.token_hint = hint
    existing.label = payload.label
    # A replaced token has never been used yet; carrying the old timestamp
    # over would make a broken new token look like it was working.
    existing.last_used_at = None
    await db.commit()
    await db.refresh(existing)

    # The token itself is never in the audit detail - only the fact that
    # one was saved and which host it was for.
    await audit.record(
        db,
        user.username,
        "git.credential.saved",
        target=payload.host,
        detail={"hint": hint},
        ip=request.client.host if request.client else "",
    )
    return GitCredentialOut(
        host=existing.host,
        label=existing.label,
        configured=True,
        hint=existing.token_hint,
        created_at=existing.created_at,
        updated_at=existing.updated_at,
        last_used_at=existing.last_used_at,
    )


@router.delete("/credentials/{host}", status_code=204)
async def delete_credential(
    host: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    row = (
        await db.execute(
            select(GitCredential).where(GitCredential.user_id == user.id, GitCredential.host == host.strip().lower())
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="No token saved for that host.")
    await db.delete(row)
    await db.commit()
    await audit.record(
        db,
        user.username,
        "git.credential.deleted",
        target=host,
        ip=request.client.host if request.client else "",
    )


# ---------------------------------------------------------------------------
# Repos
# ---------------------------------------------------------------------------


async def _repo_out(db: AsyncSession, user: User, repos: list[GitRepo]) -> list[GitRepoOut]:
    """Decorate a batch of repos in a fixed number of queries rather than
    one lookup per row."""
    team_names = await _team_names(db, {r.team_id for r in repos if r.team_id})
    usernames = await _usernames(db, {r.user_id for r in repos if r.user_id})
    counts: dict[int, int] = {}
    if repos:
        result = await db.execute(
            select(RepoScript.repo_id, func.count())
            .where(RepoScript.repo_id.in_([r.id for r in repos]))
            .group_by(RepoScript.repo_id)
        )
        counts = {row[0]: row[1] for row in result}
    return [
        GitRepoOut(
            id=r.id,
            name=r.name,
            url=r.url,
            default_ref=r.default_ref,
            description=r.description,
            team_id=r.team_id,
            team_name=team_names.get(r.team_id) if r.team_id else None,
            owner_username=usernames.get(r.user_id) if r.user_id else None,
            is_owner=r.user_id == user.id,
            script_count=counts.get(r.id, 0),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in repos
    ]


@router.get("/repos", response_model=list[GitRepoOut])
async def list_repos(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[GitRepoOut]:
    team_ids = await _editable_team_ids(db, user)
    rows = (
        (await db.execute(select(GitRepo).where(_visibility_filter(GitRepo, user, team_ids)).order_by(GitRepo.name)))
        .scalars()
        .all()
    )
    return await _repo_out(db, user, list(rows))


@router.post("/repos", response_model=GitRepoOut, status_code=201)
async def create_repo(
    payload: GitRepoCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GitRepoOut:
    await _assert_shareable(db, user, payload.team_id)
    repo = GitRepo(
        name=payload.name,
        url=payload.url,
        default_ref=payload.default_ref,
        description=payload.description,
        team_id=payload.team_id,
        user_id=user.id,
    )
    db.add(repo)
    await db.commit()
    await db.refresh(repo)
    await audit.record(
        db,
        user.username,
        "git.repo.created",
        target=repo.name,
        detail={"url": repo.url, "team_id": repo.team_id},
        ip=request.client.host if request.client else "",
    )
    return (await _repo_out(db, user, [repo]))[0]


async def _get_repo_or_404(db: AsyncSession, user: User, repo_id: int) -> GitRepo:
    repo = await db.get(GitRepo, repo_id)
    team_ids = await _editable_team_ids(db, user)
    if repo is None or not _owns_or_shared(repo, user, team_ids):
        # 404 rather than 403 throughout: a personal repo is private, so
        # its existence should not be discoverable by probing ids.
        raise HTTPException(status_code=404, detail="Repository not found")
    return repo


@router.patch("/repos/{repo_id}", response_model=GitRepoOut)
async def update_repo(
    repo_id: int,
    payload: GitRepoUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GitRepoOut:
    repo = await _get_repo_or_404(db, user, repo_id)
    if payload.share:
        await _assert_shareable(db, user, payload.team_id)
        repo.team_id = payload.team_id
    for field in ("name", "url", "default_ref", "description"):
        value = getattr(payload, field)
        if value is not None:
            setattr(repo, field, value)
    await db.commit()
    await db.refresh(repo)
    await audit.record(
        db,
        user.username,
        "git.repo.updated",
        target=repo.name,
        ip=request.client.host if request.client else "",
    )
    return (await _repo_out(db, user, [repo]))[0]


@router.delete("/repos/{repo_id}", status_code=204)
async def delete_repo(
    repo_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    repo = await _get_repo_or_404(db, user, repo_id)
    name = repo.name
    # Scripts are removed explicitly rather than relying on the FK cascade:
    # SQLite only enforces ON DELETE CASCADE when foreign_keys pragma is on
    # for that connection, so trusting it here would risk orphan rows that
    # point at a repo that no longer exists.
    await db.execute(RepoScript.__table__.delete().where(RepoScript.repo_id == repo.id))
    await db.delete(repo)
    await db.commit()
    await audit.record(
        db,
        user.username,
        "git.repo.deleted",
        target=name,
        ip=request.client.host if request.client else "",
    )


# ---------------------------------------------------------------------------
# Repo scripts
# ---------------------------------------------------------------------------


async def _script_out(db: AsyncSession, user: User, scripts: list[RepoScript]) -> list[RepoScriptOut]:
    repo_ids = {s.repo_id for s in scripts}
    repos: dict[int, GitRepo] = {}
    if repo_ids:
        rows = (await db.execute(select(GitRepo).where(GitRepo.id.in_(repo_ids)))).scalars().all()
        repos = {r.id: r for r in rows}
    team_names = await _team_names(db, {s.team_id for s in scripts if s.team_id})
    usernames = await _usernames(db, {s.user_id for s in scripts if s.user_id})
    # One grouped count rather than a query per script: the list endpoint
    # renders every script a user can see, so a per-row query here would
    # scale with the size of the page.
    schedule_counts: dict[int, int] = {}
    if scripts:
        rows = await db.execute(
            select(RepoScriptSchedule.repo_script_id, func.count(RepoScriptSchedule.id))
            .where(RepoScriptSchedule.repo_script_id.in_([s.id for s in scripts]))
            .group_by(RepoScriptSchedule.repo_script_id)
        )
        schedule_counts = {row[0]: row[1] for row in rows}
    out: list[RepoScriptOut] = []
    for s in scripts:
        repo = repos.get(s.repo_id)
        out.append(
            RepoScriptOut(
                id=s.id,
                repo_id=s.repo_id,
                repo_name=repo.name if repo else "(deleted repo)",
                repo_url=repo.url if repo else "",
                name=s.name,
                description=s.description,
                entry_path=s.entry_path,
                ref=s.ref,
                effective_ref=s.ref or (repo.default_ref if repo else ""),
                setup_command=s.setup_command,
                args=s.args,
                timeout_seconds=s.timeout_seconds,
                venv_mode=s.venv_mode,
                go_mode=s.go_mode,
                is_enabled=s.is_enabled,
                team_id=s.team_id,
                team_name=team_names.get(s.team_id) if s.team_id else None,
                owner_username=usernames.get(s.user_id) if s.user_id else None,
                is_owner=s.user_id == user.id,
                schedule_count=schedule_counts.get(s.id, 0),
                flow=list(s.flow_json or []),
                flow_updated_at=s.flow_updated_at,
                flow_ref=s.flow_ref,
                created_at=s.created_at,
                updated_at=s.updated_at,
            )
        )
    return out


@router.get("/scripts", response_model=list[RepoScriptOut])
async def list_repo_scripts(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[RepoScriptOut]:
    team_ids = await _editable_team_ids(db, user)
    rows = (
        (
            await db.execute(
                select(RepoScript).where(_visibility_filter(RepoScript, user, team_ids)).order_by(RepoScript.name)
            )
        )
        .scalars()
        .all()
    )
    return await _script_out(db, user, list(rows))


@router.post("/scripts", response_model=RepoScriptOut, status_code=201)
async def create_repo_script(
    payload: RepoScriptCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RepoScriptOut:
    # Checked before anything is written: registering a script against a
    # repo you cannot see would otherwise leak that the repo exists.
    await _get_repo_or_404(db, user, payload.repo_id)
    await _assert_shareable(db, user, payload.team_id)
    script = RepoScript(
        repo_id=payload.repo_id,
        name=payload.name,
        description=payload.description,
        entry_path=payload.entry_path,
        ref=payload.ref,
        setup_command=payload.setup_command,
        args=payload.args,
        timeout_seconds=payload.timeout_seconds,
        is_enabled=payload.is_enabled,
        team_id=payload.team_id,
        user_id=user.id,
    )
    db.add(script)
    await db.commit()
    await db.refresh(script)
    await audit.record(
        db,
        user.username,
        "git.script.created",
        target=script.name,
        detail={"repo_id": script.repo_id, "entry_path": script.entry_path},
        ip=request.client.host if request.client else "",
    )
    return (await _script_out(db, user, [script]))[0]


async def _get_script_or_404(db: AsyncSession, user: User, script_id: int) -> RepoScript:
    script = await db.get(RepoScript, script_id)
    team_ids = await _editable_team_ids(db, user)
    if script is None or not _owns_or_shared(script, user, team_ids):
        raise HTTPException(status_code=404, detail="Script not found")
    return script


@router.patch("/scripts/{script_id}", response_model=RepoScriptOut)
async def update_repo_script(
    script_id: int,
    payload: RepoScriptUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RepoScriptOut:
    script = await _get_script_or_404(db, user, script_id)
    if payload.share:
        await _assert_shareable(db, user, payload.team_id)
        script.team_id = payload.team_id
    for field in (
        "name",
        "description",
        "entry_path",
        "ref",
        "setup_command",
        "args",
        "venv_mode",
        "go_mode",
        "is_enabled",
    ):
        value = getattr(payload, field)
        if value is not None:
            setattr(script, field, value)
    # timeout_seconds is handled apart from the loop because None is a
    # legitimate stored value ("inherit the global timeout"), so it cannot
    # use None as the "not supplied" sentinel the others rely on.
    if "timeout_seconds" in payload.model_fields_set:
        script.timeout_seconds = payload.timeout_seconds
    await db.commit()
    await db.refresh(script)
    await audit.record(
        db,
        user.username,
        "git.script.updated",
        target=script.name,
        ip=request.client.host if request.client else "",
    )
    return (await _script_out(db, user, [script]))[0]


@router.delete("/scripts/{script_id}", status_code=204)
async def delete_repo_script(
    script_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    script = await _get_script_or_404(db, user, script_id)
    name = script.name
    await db.delete(script)
    await db.commit()
    await audit.record(
        db,
        user.username,
        "git.script.deleted",
        target=name,
        ip=request.client.host if request.client else "",
    )


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


async def _token_for(db: AsyncSession, user: User, repo: GitRepo) -> tuple[str | None, str | None]:
    """The clone token for this user and repo, plus a warning if there is
    no usable one.

    Always the *acting* user's token, never the script author's: a shared
    script must not let a teammate borrow the owner's GitHub access to
    reach repos they cannot otherwise see.

    Missing or undecryptable is a warning rather than an error because
    public repositories clone fine without a token, and refusing outright
    would block a legitimate case to guard against one git reports clearly
    on its own.
    """
    host = repo_runner.repo_host(repo.url)
    credential = (
        await db.execute(select(GitCredential).where(GitCredential.user_id == user.id, GitCredential.host == host))
    ).scalar_one_or_none()

    if credential is None:
        return None, (
            f"No {host} token is saved for your account. Public repositories will still clone, "
            f"but a private one will fail. Add a Personal Access Token in Settings."
        )

    token = secrets.decrypt(credential.encrypted_token)
    if token is None:
        # decrypt() returns None (rather than raising) when the key can no
        # longer open the ciphertext - almost always because
        # THANOS_SECRET_KEY was rotated. Say so plainly; "clone failed"
        # would send the user hunting through GitHub permissions.
        return None, (
            f"Your saved {host} token could not be decrypted - this happens when the server's "
            f"secret key changes. Please re-enter it in Settings."
        )

    credential.last_used_at = datetime.now(timezone.utc)
    await db.commit()
    return token, None


@router.post("/scripts/{script_id}/run", response_model=RepoRunResponse)
async def run_repo_script(
    script_id: int,
    payload: RepoRunRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RepoRunResponse:
    """Start a run and return its id immediately.

    The caller then attaches to `/api/scripts/runs/{run_id}/logs` - the
    same WebSocket built-in scripts use, because from the client's point of
    view a run is a run.
    """
    script = await _get_script_or_404(db, user, script_id)
    if not script.is_enabled:
        raise HTTPException(status_code=409, detail="This script is disabled.")
    repo = await db.get(GitRepo, script.repo_id)
    if repo is None:
        raise HTTPException(status_code=409, detail="The repository this script points at no longer exists.")

    token, warning = await _token_for(db, user, repo)

    run_id, job_number = await repo_run_service.execute_repo_script(
        script=script,
        repo=repo,
        token=token,
        triggered_by=user.username,
        task_ref=payload.task_ref,
        extra_args=payload.args,
        run_as_user_id=user.id,
    )
    await audit.record(
        db,
        user.username,
        "git.script.run",
        target=f"{repo.name}/{script.name}",
        detail={"run_id": run_id, "job_number": job_number, "task_ref": payload.task_ref},
        ip=request.client.host if request.client else "",
    )
    return RepoRunResponse(run_id=run_id, job_number=job_number, warning=warning)


# ---------------------------------------------------------------------------
# Run history, cancellation and artifacts
#
# A run is written to `execution_logs` when it *starts*, so these endpoints
# can show it live, and `finished_at IS NULL` is the one definition of
# "still running" they all share.
# ---------------------------------------------------------------------------

RUN_HISTORY_MAX = 100
"""Ceiling on how many runs one history request can return. The rows carry
no output, but an unbounded limit is still a free way for a client to make
the server read the whole table."""


def _run_status(row: ExecutionLog) -> str:
    """Derive a run's status rather than storing it.

    A stored status would be a third copy of information already implied by
    `finished_at`, `cancelled` and `success` - and the copy that goes stale
    when a process dies mid-run.
    """
    if row.finished_at is None:
        return "running"
    if row.cancelled:
        return "cancelled"
    return "success" if row.success else "failed"


def _run_summary(row: ExecutionLog) -> RunSummaryOut:
    return RunSummaryOut(
        job_number=row.id,
        run_id=row.run_id or "",
        script_id=row.repo_script_id,
        script_name=row.script_name,
        task_ref=row.task_ref,
        triggered_by=row.triggered_by,
        status=_run_status(row),
        returncode=row.returncode,
        duration_s=row.duration_s,
        started_at=row.started_at,
        finished_at=row.finished_at,
        stages=list(row.stages or []),
        artifact_count=len(row.artifacts or []),
    )


async def _get_run_or_404(db: AsyncSession, user: User, job_number: int) -> ExecutionLog:
    """Fetch a run the caller is allowed to see.

    Visibility follows the script: if you can see the script, you can see
    its runs, which is what makes a shared script's history useful to the
    team it is shared with. When the script has since been deleted the
    script check cannot be made, so it falls back to the run's own owner -
    otherwise deleting a script would silently expose its history to
    everyone, or hide it from the person who ran it.
    """
    row = await db.get(ExecutionLog, job_number)
    if row is None or row.repo_script_id is None:
        raise HTTPException(status_code=404, detail="Run not found")

    script = await db.get(RepoScript, row.repo_script_id)
    if script is None:
        if row.run_owner_id != user.id and role_of(user) != Role.admin:
            raise HTTPException(status_code=404, detail="Run not found")
        return row

    team_ids = await _editable_team_ids(db, user)
    if not _owns_or_shared(script, user, team_ids):
        raise HTTPException(status_code=404, detail="Run not found")
    return row


@router.get("/scripts/{script_id}/runs", response_model=list[RunSummaryOut])
async def list_script_runs(
    script_id: int,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[RunSummaryOut]:
    """Recent runs of one script, newest first, without their output."""
    await _get_script_or_404(db, user, script_id)
    capped = max(1, min(int(limit), RUN_HISTORY_MAX))
    rows = (
        (
            await db.execute(
                select(ExecutionLog)
                .options(defer(ExecutionLog.output))
                .where(ExecutionLog.repo_script_id == script_id)
                .order_by(ExecutionLog.id.desc())
                .limit(capped)
            )
        )
        .scalars()
        .all()
    )
    return [_run_summary(row) for row in rows]


@router.get("/runs/{job_number}", response_model=RunDetailOut)
async def get_run(
    job_number: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RunDetailOut:
    """One run in full, including the stored output.

    This is how a run is read *after* its live WebSocket stream is gone -
    the in-memory backlog is evicted 15 minutes after a run ends, but the
    row is kept for the whole retention window.
    """
    row = await _get_run_or_404(db, user, job_number)
    params = row.params if isinstance(row.params, dict) else {}
    raw_args = params.get("args") or []
    summary = _run_summary(row)
    return RunDetailOut(
        **summary.model_dump(),
        output=row.output or "",
        args=[str(a) for a in raw_args] if isinstance(raw_args, list) else [],
        artifacts=[
            RunArtifactOut(name=str(a.get("name", "")), size_bytes=int(a.get("size_bytes", 0)))
            for a in (row.artifacts or [])
            if isinstance(a, dict) and a.get("name")
        ],
    )


@router.post("/runs/{job_number}/cancel", response_model=RunCancelResponse)
async def cancel_run(
    job_number: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RunCancelResponse:
    """Stop a run that is still going.

    Losing the race is not an error: the run finishing on its own a
    moment before the click is the same outcome the user wanted, so this
    reports `cancelled: false` with an explanation rather than a 409 the
    UI would have to render as a failure.
    """
    row = await _get_run_or_404(db, user, job_number)
    if row.finished_at is not None:
        return RunCancelResponse(cancelled=False, detail="This run had already finished.")
    if not row.run_id:
        raise HTTPException(status_code=409, detail="This run predates cancellation support.")

    signalled = script_runner.request_cancel(row.run_id)
    if not signalled:
        # The row says running but no live task owns it: the process that
        # started it is gone (a restart mid-run). Close the row out here so
        # it stops showing as running forever.
        row.finished_at = datetime.now(timezone.utc)
        row.cancelled = True
        row.success = False
        await db.commit()
        return RunCancelResponse(cancelled=True, detail="This run was no longer active and has been closed out.")

    await audit.record(
        db,
        user.username,
        "git.run.cancel",
        target=f"#{job_number}",
        detail={"run_id": row.run_id},
        ip=request.client.host if request.client else "",
    )
    return RunCancelResponse(cancelled=True)


@router.post("/runs/{job_number}/rerun", response_model=RepoRunResponse)
async def rerun_run(
    job_number: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RepoRunResponse:
    """Run the same script again with the same arguments.

    Re-runs as *the caller*, not as whoever ran it originally: the run
    reads that identity's secrets, and replaying somebody else's run must
    not become a way to borrow their credentials. The script is re-read
    from the repo as always, so this repeats the inputs, not the code.
    """
    row = await _get_run_or_404(db, user, job_number)
    if row.repo_script_id is None:
        raise HTTPException(status_code=409, detail="This run cannot be repeated.")

    script = await _get_script_or_404(db, user, row.repo_script_id)
    if not script.is_enabled:
        raise HTTPException(status_code=409, detail="This script is disabled.")
    repo = await db.get(GitRepo, script.repo_id)
    if repo is None:
        raise HTTPException(status_code=409, detail="The repository this script points at no longer exists.")

    params = row.params if isinstance(row.params, dict) else {}
    raw_args = params.get("args") or []
    args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []

    token, warning = await _token_for(db, user, repo)
    run_id, new_job = await repo_run_service.execute_repo_script(
        script=script,
        repo=repo,
        token=token,
        triggered_by=user.username,
        task_ref=row.task_ref or "adhoc",
        extra_args=args,
        run_as_user_id=user.id,
    )
    await audit.record(
        db,
        user.username,
        "git.script.run",
        target=f"{repo.name}/{script.name}",
        detail={"run_id": run_id, "job_number": new_job, "rerun_of": job_number},
        ip=request.client.host if request.client else "",
    )
    return RepoRunResponse(run_id=run_id, job_number=new_job, warning=warning)


@router.get("/runs/{job_number}/artifacts/{name:path}")
async def download_run_artifact(
    job_number: int,
    name: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> FileResponse:
    """Download one file a run produced.

    Three independent checks stand between the URL and the filesystem:
    the name must be one this run actually recorded, the resolved path must
    still be inside that job's directory, and the target must be a regular
    file. The first alone would be enough today, but it depends on
    collection-time sanitisation staying correct forever.
    """
    row = await _get_run_or_404(db, user, job_number)

    recorded = {str(a.get("name")) for a in (row.artifacts or []) if isinstance(a, dict) and a.get("name")}
    if name not in recorded:
        raise HTTPException(status_code=404, detail="Artifact not found")

    base = repo_runner.job_artifacts_dir(job_number).resolve()
    try:
        target = (base / name).resolve()
    except OSError:
        raise HTTPException(status_code=404, detail="Artifact not found") from None
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")
    # Reject symlinks: a file that was regular at collection time could be
    # replaced by a symlink pointing outside the artifacts directory. The
    # resolve() check above would still pass because it follows the link
    # *before* comparing, but between that check and FileResponse actually
    # reading the file the link target could change (TOCTOU). Refusing
    # symlinks at any level closes this window.
    if target.is_symlink():
        raise HTTPException(status_code=404, detail="Artifact not found")

    return FileResponse(
        target,
        # Everything here is script output of unknown provenance. Serving it
        # as octet-stream means a browser downloads it instead of rendering
        # it, so an artifact called report.html cannot run script in the
        # user's session against this origin.
        media_type="application/octet-stream",
        filename=target.name,
    )


@router.post("/scripts/{script_id}/flow", response_model=FlowOut)
async def refresh_script_flow(
    script_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> FlowOut:
    """Pull the repo and re-read the script's stages without running it.

    The cached flow is also refreshed by every run, so this exists for the
    case that matters most: seeing what a script *will* do before running
    it for the first time.
    """
    script = await _get_script_or_404(db, user, script_id)
    repo = await db.get(GitRepo, script.repo_id)
    if repo is None:
        raise HTTPException(status_code=409, detail="The repository this script points at no longer exists.")

    token, _ = await _token_for(db, user, repo)
    try:
        flow = await repo_run_service.refresh_flow(script=script, repo=repo, token=token)
    except repo_runner.RepoRunError as exc:
        # Every failure here is something the user can act on - a bad entry
        # path, a private repo with no token, a branch that does not exist.
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    script.flow_json = flow
    script.flow_ref = (script.ref or repo.default_ref or "").strip()
    script.flow_updated_at = datetime.now(timezone.utc)
    await db.commit()
    return FlowOut(stages=flow, updated_at=script.flow_updated_at, ref=script.flow_ref, stale=False)


# ---------------------------------------------------------------------------
# Run secrets
#
# The GitHub Actions model: a script names a credential, it never contains
# one. Everything here is write-only - no endpoint returns a value, and
# `_secret_out` is the only serializer, so there is exactly one place that
# could ever leak one.
# ---------------------------------------------------------------------------


async def _secret_out(db: AsyncSession, user: User, rows: list[UserSecret]) -> list[UserSecretOut]:
    team_names = await _team_names(db, {r.team_id for r in rows if r.team_id})
    usernames = await _usernames(db, {r.user_id for r in rows if r.user_id})
    return [
        UserSecretOut(
            id=r.id,
            name=r.name,
            description=r.description,
            hint=r.value_hint,
            value_length=r.value_length,
            team_id=r.team_id,
            team_name=team_names.get(r.team_id) if r.team_id else None,
            owner_username=usernames.get(r.user_id) if r.user_id else None,
            is_owner=r.user_id == user.id,
            created_at=r.created_at,
            updated_at=r.updated_at,
            last_used_at=r.last_used_at,
        )
        for r in rows
    ]


async def _secret_scope_ids(db: AsyncSession, user: User) -> set[int]:
    """Teams whose secrets this user's runs may read.

    Note this is `user_secrets.editor_team_ids`, NOT `_editable_team_ids`:
    the latter grants admins every team, which is right for managing repos
    and scripts but wrong for secrets. See the note in
    `services/user_secrets.py` - an admin override there would let anyone
    with the role read every credential in the company out of a one-line
    script, which is a capability no other admin power in this app grants.
    """
    return await user_secrets.editor_team_ids(db, user.id)


@router.get("/secrets", response_model=list[UserSecretOut])
async def list_secrets(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[UserSecretOut]:
    rows = await user_secrets.visible_to(db, user.id)
    return await _secret_out(db, user, rows)


@router.post("/secrets", response_model=UserSecretOut, status_code=201)
async def create_secret(
    payload: UserSecretCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UserSecretOut:
    await _assert_secret_shareable(db, user, payload.team_id)

    count = (await db.execute(select(func.count(UserSecret.id)).where(UserSecret.user_id == user.id))).scalar_one()
    if count >= settings.user_secret_max_per_user:
        raise HTTPException(
            status_code=409,
            detail=f"You already have the maximum of {settings.user_secret_max_per_user} secrets. "
            "Delete one you no longer use.",
        )

    # Checked explicitly rather than relying on the unique constraint:
    # SQLite treats NULLs as distinct, so the constraint does not fire for
    # two personal secrets sharing a name, and a duplicate would silently
    # shadow the other at run time depending on row order.
    if payload.team_id is None:
        scope_clause = (UserSecret.user_id == user.id, UserSecret.team_id.is_(None))
        scope_label = "you"
    else:
        # Team scope ignores the owner: two people adding DEPLOY_TOKEN to
        # the same team is the collision that actually matters, since only
        # one of them can win when the run resolves the name.
        scope_clause = (UserSecret.team_id == payload.team_id,)
        scope_label = "this team"
    clash = (
        await db.execute(select(UserSecret.id).where(UserSecret.name == payload.name, *scope_clause))
    ).scalar_one_or_none()
    if clash is not None:
        raise HTTPException(status_code=409, detail=f"A secret named {payload.name} already exists for {scope_label}.")

    row = UserSecret(
        name=payload.name,
        encrypted_value=secrets.encrypt_user_secret(payload.value),
        value_hint=secrets.last4(payload.value),
        value_length=len(payload.value),
        description=payload.description,
        user_id=user.id,
        team_id=payload.team_id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    # The name is auditable, the value is not - and never appears in any
    # audit detail, which is itself readable by admins.
    await audit.record(
        db,
        user.username,
        "git.secret.created",
        target=row.name,
        detail={"team_id": row.team_id},
        ip=request.client.host if request.client else "",
    )
    return (await _secret_out(db, user, [row]))[0]


async def _get_secret_or_404(db: AsyncSession, user: User, secret_id: int) -> UserSecret:
    """A secret is reachable only by its owner, or by an editor of the team
    it was explicitly shared with.

    There is deliberately **no admin branch here**. Everywhere else in
    Thanos the admin role is absolute, and this is the single exception:
    a secret belongs to the person who created it, full stop. An admin who
    could replace a value could swap in one they know and read it back out
    of the next run's environment, which makes "admins can manage but never
    read" an illusion rather than a boundary. Deleting is no better - it is
    an unrecoverable action on data the admin cannot see to judge.

    The consequences are accepted, not overlooked:

    - A departed user's secrets are cleaned up by the row's `ON DELETE
      CASCADE`, so removing the account removes them. That is the supported
      path, and it is the only one that stays honest about what an admin
      can and cannot touch.
    - An admin needing a team's shared secret joins the team as an editor,
      which leaves a membership record. Granting themselves access is fine;
      doing it invisibly is not.

    Note this is a *server-side application* boundary, not a cryptographic
    one: whoever holds THANOS_SECRET_KEY and the database file can decrypt
    any of it. That is documented for operators rather than papered over.
    """
    row = await db.get(UserSecret, secret_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    team_ids = await _secret_scope_ids(db, user)
    if not _owns_or_shared(row, user, team_ids):
        # 404 rather than 403 for something the caller cannot see, so the
        # response does not confirm that a given secret id exists.
        raise HTTPException(status_code=404, detail="Secret not found")
    return row


@router.patch("/secrets/{secret_id}", response_model=UserSecretOut)
async def update_secret(
    secret_id: int,
    payload: UserSecretUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UserSecretOut:
    row = await _get_secret_or_404(db, user, secret_id)
    if payload.share:
        await _assert_secret_shareable(db, user, payload.team_id)
        row.team_id = payload.team_id
    if payload.description is not None:
        row.description = payload.description
    if payload.value is not None:
        row.encrypted_value = secrets.encrypt_user_secret(payload.value)
        row.value_hint = secrets.last4(payload.value)
        row.value_length = len(payload.value)
    await db.commit()
    await db.refresh(row)
    await audit.record(
        db,
        user.username,
        "git.secret.updated",
        target=row.name,
        detail={"value_changed": payload.value is not None},
        ip=request.client.host if request.client else "",
    )
    return (await _secret_out(db, user, [row]))[0]


@router.delete("/secrets/{secret_id}", status_code=204)
async def delete_secret(
    secret_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    row = await _get_secret_or_404(db, user, secret_id)
    name = row.name
    await db.delete(row)
    await db.commit()
    await audit.record(
        db,
        user.username,
        "git.secret.deleted",
        target=name,
        ip=request.client.host if request.client else "",
    )


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------


async def _schedule_out(db: AsyncSession, user: User, rows: list[RepoScriptSchedule]) -> list[RepoScheduleOut]:
    from app.services.scheduler import repo_schedule_job_id, scheduler

    script_ids = {r.repo_script_id for r in rows}
    scripts: dict[int, RepoScript] = {}
    repos: dict[int, GitRepo] = {}
    if script_ids:
        found = (await db.execute(select(RepoScript).where(RepoScript.id.in_(script_ids)))).scalars().all()
        scripts = {s.id: s for s in found}
        repo_ids = {s.repo_id for s in found}
        if repo_ids:
            repo_rows = (await db.execute(select(GitRepo).where(GitRepo.id.in_(repo_ids)))).scalars().all()
            repos = {r.id: r for r in repo_rows}
    usernames = await _usernames(db, {r.user_id for r in rows if r.user_id})

    out: list[RepoScheduleOut] = []
    for r in rows:
        script = scripts.get(r.repo_script_id)
        repo = repos.get(script.repo_id) if script else None
        # Read from the live scheduler rather than recomputing the cron
        # expression: if a job failed to register, "next run: never" is the
        # truth the user needs to see, and a recomputed time would hide it.
        job = scheduler.get_job(repo_schedule_job_id(r.id)) if scheduler.running else None
        out.append(
            RepoScheduleOut(
                id=r.id,
                repo_script_id=r.repo_script_id,
                script_name=script.name if script else "(deleted script)",
                repo_name=repo.name if repo else "",
                cron_expression=r.cron_expression,
                timezone=r.timezone,
                args=r.args,
                enabled=r.enabled,
                owner_username=usernames.get(r.user_id) if r.user_id else None,
                is_owner=r.user_id == user.id,
                last_triggered_at=r.last_triggered_at,
                next_run_at=getattr(job, "next_run_time", None) if job else None,
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
        )
    return out


@router.get("/schedules", response_model=list[RepoScheduleOut])
async def list_repo_schedules(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[RepoScheduleOut]:
    """Schedules attached to any script the caller can see.

    Scoped through the *script*, not through the schedule's own owner: a
    shared script's cron is part of that script's behaviour, and a teammate
    debugging an unexpected run needs to be able to see it exists.
    """
    team_ids = await _editable_team_ids(db, user)
    visible_scripts = (
        (await db.execute(select(RepoScript.id).where(_visibility_filter(RepoScript, user, team_ids)))).scalars().all()
    )
    if not visible_scripts:
        return []
    rows = (
        (
            await db.execute(
                select(RepoScriptSchedule)
                .where(RepoScriptSchedule.repo_script_id.in_(visible_scripts))
                .order_by(RepoScriptSchedule.id)
            )
        )
        .scalars()
        .all()
    )
    return await _schedule_out(db, user, list(rows))


@router.post("/schedules", response_model=RepoScheduleOut, status_code=201)
async def create_repo_schedule(
    payload: RepoScheduleCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RepoScheduleOut:
    from app.services.scheduler import sync_repo_schedule_job

    # Raises 404 if the caller cannot see the script, so a schedule can
    # never be attached to somebody else's automation.
    await _get_script_or_404(db, user, payload.repo_script_id)

    row = RepoScriptSchedule(
        repo_script_id=payload.repo_script_id,
        cron_expression=payload.cron_expression,
        timezone=payload.timezone,
        args=payload.args,
        enabled=payload.enabled,
        # The run will execute as whoever created the schedule, using their
        # PAT and their secrets. Recorded here, once, because at fire time
        # there is no request to infer an identity from.
        user_id=user.id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    await sync_repo_schedule_job(row.id)
    await audit.record(
        db,
        user.username,
        "git.schedule.created",
        target=str(row.repo_script_id),
        detail={"cron": row.cron_expression, "timezone": row.timezone},
        ip=request.client.host if request.client else "",
    )
    return (await _schedule_out(db, user, [row]))[0]


async def _get_schedule_or_404(db: AsyncSession, user: User, schedule_id: int) -> RepoScriptSchedule:
    row = await db.get(RepoScriptSchedule, schedule_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    # Access flows through the script, matching the list endpoint: whoever
    # can edit the script can manage its schedules.
    await _get_script_or_404(db, user, row.repo_script_id)
    return row


@router.patch("/schedules/{schedule_id}", response_model=RepoScheduleOut)
async def update_repo_schedule(
    schedule_id: int,
    payload: RepoScheduleUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RepoScheduleOut:
    from app.services.scheduler import sync_repo_schedule_job

    row = await _get_schedule_or_404(db, user, schedule_id)
    for field in ("cron_expression", "timezone", "args", "enabled"):
        value = getattr(payload, field)
        if value is not None:
            setattr(row, field, value)
    await db.commit()
    await db.refresh(row)
    # Re-registering is what makes the change take effect; without it the
    # database would say one thing and the scheduler keep doing another.
    await sync_repo_schedule_job(row.id)
    await audit.record(
        db,
        user.username,
        "git.schedule.updated",
        target=str(row.repo_script_id),
        detail={"cron": row.cron_expression, "enabled": row.enabled},
        ip=request.client.host if request.client else "",
    )
    return (await _schedule_out(db, user, [row]))[0]


@router.delete("/schedules/{schedule_id}", status_code=204)
async def delete_repo_schedule(
    schedule_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    from app.services.scheduler import remove_repo_schedule_job

    row = await _get_schedule_or_404(db, user, schedule_id)
    script_id = row.repo_script_id
    await db.delete(row)
    await db.commit()
    # After the commit: if the delete fails the job must stay, and if the
    # job removal fails the row is already gone and the next restart will
    # not re-register it.
    remove_repo_schedule_job(schedule_id)
    await audit.record(
        db,
        user.username,
        "git.schedule.deleted",
        target=str(script_id),
        ip=request.client.host if request.client else "",
    )
