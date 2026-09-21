from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ScriptEntry(Base):
    """A registered runnable - the extensible 'wrapper' at the heart of Thanos.

    `path` is an executable on disk and params are passed positionally.

    `kind` is always 'shell'. It once also allowed 'python', which imported
    and called a function inside the API process; that is gone (see
    `script_runner.LEGACY_PYTHON_MESSAGE`). The column survives so rows
    written by the old version stay readable and can be deleted from the
    UI - this app's migration helper only ever adds columns.
    """

    __tablename__ = "script_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(16), default="shell")
    path: Mapped[str] = mapped_column(String(512))
    description: Mapped[str] = mapped_column(Text, default="")

    params: Mapped[list["ScriptParam"]] = relationship(
        back_populates="script",
        cascade="all, delete-orphan",
        order_by=lambda: ScriptParam.id,
    )
    executions: Mapped[list["ExecutionLog"]] = relationship(back_populates="script", cascade="all, delete-orphan")
    schedules: Mapped[list["ScriptSchedule"]] = relationship(back_populates="script", cascade="all, delete-orphan")


class ScriptParam(Base):
    __tablename__ = "script_params"

    id: Mapped[int] = mapped_column(primary_key=True)
    script_id: Mapped[int] = mapped_column(ForeignKey("script_entries.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(128), default="")
    type: Mapped[str] = mapped_column(String(16), default="str")  # str | int | bool | choice
    default: Mapped[str] = mapped_column(String(255), default="")
    choices: Mapped[list] = mapped_column(JSON, default=list)
    required: Mapped[bool] = mapped_column(Boolean, default=False)

    script: Mapped["ScriptEntry"] = relationship(back_populates="params")


class ExecutionLog(Base):
    """Durable audit record of every script run, ever."""

    __tablename__ = "execution_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    script_id: Mapped[int | None] = mapped_column(ForeignKey("script_entries.id"), nullable=True, index=True)
    script_name: Mapped[str] = mapped_column(String(128), index=True)
    task_ref: Mapped[str] = mapped_column(String(255), default="adhoc")  # what triggered this run
    triggered_by: Mapped[str] = mapped_column(String(128), default="")
    params: Mapped[dict] = mapped_column(JSON, default=dict)

    success: Mapped[bool] = mapped_column(Boolean, default=False)
    returncode: Mapped[int] = mapped_column(Integer, default=-1)
    output: Mapped[str] = mapped_column(Text, default="")
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    script: Mapped["ScriptEntry"] = relationship(back_populates="executions")

    repo_script_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True, default=None)
    """Set when this run came from the repo runner instead of the built-in
    registry. Runner runs and built-in runs deliberately share one history
    table - the Scripts page, the log viewer and the retention job all work
    on both without special cases - but they need telling apart for
    per-source retention and for the admin usage report.

    Not a ForeignKey, on purpose. A run log is an audit record and must
    outlive the thing it ran: with a FK the choice is a cascade (deleting a
    script silently erases the evidence of everything it ever did) or a
    restrict (a script can never be deleted once used). A plain integer
    keeps the history and simply stops resolving to a name. It also means
    the additive-column migration behaves identically on a pre-existing
    database, where `ALTER TABLE ADD COLUMN` cannot attach a constraint.
    """
    run_owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True, default=None)
    """Which user's identity the run executed under. `triggered_by` is a
    display string that has historically held usernames, `cron:<id>` and
    other markers, so it cannot be aggregated on reliably; the admin usage
    report needs a stable key."""
    stages: Mapped[list] = mapped_column(JSON, default=list)
    """Per-stage timeline for runner runs: name, status, offset, duration.

    Stored alongside the flat output rather than derived from it on read,
    because the timings only exist while the run is streaming - once the
    log is a block of text, "how long did Deploy take" is unrecoverable.
    Empty for built-in registry runs and for scripts with no stage markers,
    which the log viewer treats as a single implicit block."""

    # --- Live-run tracking -------------------------------------------------
    # Runner runs insert their row when the run STARTS, not when it ends.
    # That is what gives a run a stable, human-quotable job number (`id`)
    # while it is still streaming, and it is what lets "cancel job #412" and
    # "re-run job #412" address something durable instead of a uuid that
    # only exists in memory for 15 minutes. Built-in registry runs still
    # write their row once, at the end; both shapes coexist because
    # `finished_at` tells them apart.
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None, index=True)
    """NULL means the run is still in flight (or was interrupted by a
    process restart and later reconciled).

    Every aggregate over this table MUST exclude unfinished rows. A running
    row necessarily carries `success=False` and `returncode=-1` because
    those are the columns' defaults, so counting it would silently report
    in-progress work as failures in the admin usage report. Retention
    deletes must exclude them too - deleting the row of a live run orphans
    it, and the finalizer would then quietly do nothing."""

    run_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    """The in-memory streaming id (`script_runner.begin_run()`), so the UI
    can go from a history row straight to the live WebSocket while the run
    is still going. Empty once the stream has expired, or for rows written
    by the built-in registry path."""

    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    """Set when a human stopped the run. Distinct from a plain failure: a
    cancelled deployment is not a broken script, and conflating the two
    makes the failure count useless as a signal."""

    artifacts: Mapped[list] = mapped_column(JSON, default=list)
    """Files the script left in $THANOS_ARTIFACTS_DIR, as
    `[{"name": str, "size_bytes": int}, ...]`. The sandbox is destroyed
    after every run, so these are copied out before cleanup and served from
    a per-job directory."""


class ScriptSchedule(Base):
    __tablename__ = "script_schedules"

    id: Mapped[int] = mapped_column(primary_key=True)
    script_name: Mapped[str] = mapped_column(
        ForeignKey("script_entries.name", ondelete="CASCADE", onupdate="CASCADE"),
        index=True,
    )
    cron_expression: Mapped[str] = mapped_column(String(64))
    timezone: Mapped[str] = mapped_column(String(16), default="IST")
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    script: Mapped["ScriptEntry"] = relationship(back_populates="schedules")
