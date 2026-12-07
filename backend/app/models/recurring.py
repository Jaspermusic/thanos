from __future__ import annotations

from datetime import date

from sqlalchemy import JSON, Date, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class RecurringTask(Base):
    """A recurring release train, e.g. 'ATSEv2 R{n}' every 2 weeks.

    Cadence is defined by an ordered list of RecurrenceRule rows so the
    interval (and future numbering) can be changed mid-flight without
    rewriting history - see app/services/recurrence_engine.py for the
    generation algorithm.
    """

    __tablename__ = "recurring_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    app_name: Mapped[str] = mapped_column(String(128))
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"), nullable=True, index=True)
    """Which team owns this release train. Nullable for the same reason as
    `AppEntity.team_id` - see that field's docstring."""
    title_template: Mapped[str] = mapped_column(String(255))
    start_number: Mapped[int] = mapped_column(Integer, default=1)
    environment: Mapped[str] = mapped_column(String(64), default="prod")
    owner: Mapped[str] = mapped_column(String(128), default="")
    script_ref: Mapped[str] = mapped_column(String(128), default="")
    script_params: Mapped[dict] = mapped_column(JSON, default=dict)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    rules: Mapped[list["RecurrenceRule"]] = relationship(back_populates="recurring_task", cascade="all, delete-orphan")
    overrides: Mapped[list["OccurrenceOverride"]] = relationship(
        back_populates="recurring_task", cascade="all, delete-orphan"
    )


class RecurrenceRule(Base):
    __tablename__ = "recurrence_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    recurring_task_id: Mapped[int] = mapped_column(ForeignKey("recurring_tasks.id"), index=True)
    effective_from: Mapped[date] = mapped_column(Date)
    interval_weeks: Mapped[int] = mapped_column(Integer, default=2)
    start_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Optional number restart: the first occurrence on/after
    `effective_from` takes this number, and the sequence continues +1 from
    there. Release trains reset yearly (R26.26 -> R27.01, R27.12 -> R28.00),
    which a pure +1 sequence can't express. NULL = keep counting."""

    recurring_task: Mapped["RecurringTask"] = relationship(back_populates="rules")


class OccurrenceOverride(Base):
    """Per-occurrence exception: skip, reschedule, rename, or change status
    of one specific instance in a recurring series without touching others.
    """

    __tablename__ = "occurrence_overrides"

    id: Mapped[int] = mapped_column(primary_key=True)
    recurring_task_id: Mapped[int] = mapped_column(ForeignKey("recurring_tasks.id"), index=True)
    occurrence_date: Mapped[date] = mapped_column(Date)
    """The occurrence's *slot* date - i.e. where it falls in the cadence
    sequence. This never changes even if the occurrence is rescheduled
    (see `override_date`) - it's the stable identity used to look up this
    override and to keep the release-number sequence intact."""

    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    cr_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    skipped: Mapped[bool] = mapped_column(default=False)
    """Presentation-only: a skipped occurrence is still generated and still
    occupies its slot in the numbering, it is just struck through on the
    calendar - the same semantics as `Task.is_skipped`. It is *not* a
    delete, and it is reversible from the calendar."""

    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Where this occurrence sorts among everything else due on the same
    day. NULL means "unpositioned", which sorts after anything explicitly
    positioned - so a train that nobody has ever reordered keeps its
    historical placement below the day's one-off tasks."""

    override_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    """If set, the date this occurrence actually displays/drags to on the
    calendar - lets one occurrence move to another date mid-flight without
    disturbing the cadence math or any other occurrence's numbering."""

    recurring_task: Mapped["RecurringTask"] = relationship(back_populates="overrides")
