from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_RECURRING_APP_NAME = "General"


class RecurrenceRuleIn(BaseModel):
    effective_from: date
    interval_weeks: int = Field(default=2, ge=1)
    start_number: int | None = Field(default=None, ge=0)


class RecurrenceRuleOut(RecurrenceRuleIn):
    id: int

    model_config = ConfigDict(from_attributes=True)


class RecurringTaskCreate(BaseModel):
    key: str | None = Field(default=None, max_length=128)
    team_id: int | None = None
    app_name: str = Field(default=DEFAULT_RECURRING_APP_NAME, min_length=1, max_length=128)
    title_template: str = Field(default="Release R{n}", min_length=1, max_length=255)
    start_number: int = Field(default=1, ge=1)
    environment: str = Field(default="prod", max_length=64)
    owner: str = Field(default="", max_length=128)
    script_ref: str = Field(default="", max_length=128)
    script_params: dict = Field(default_factory=dict)
    end_date: date | None = None
    first_rule: RecurrenceRuleIn


class RecurringTaskUpdate(BaseModel):
    """Partial update for a release train's own definition (not a specific
    occurrence). Only fields actually present in the request are changed -
    see the router's use of `exclude_unset`."""

    app_name: str | None = Field(default=None, min_length=1, max_length=128)
    title_template: str | None = Field(default=None, min_length=1, max_length=255)
    start_number: int | None = Field(default=None, ge=1)
    environment: str | None = Field(default=None, max_length=64)
    owner: str | None = Field(default=None, max_length=128)
    script_ref: str | None = Field(default=None, max_length=128)
    script_params: dict | None = None
    end_date: date | None = None


class RecurringTaskOut(BaseModel):
    id: int
    key: str
    team_id: int | None
    app_name: str
    title_template: str
    start_number: int
    environment: str
    owner: str
    script_ref: str
    script_params: dict
    end_date: date | None
    rules: list[RecurrenceRuleOut]

    model_config = ConfigDict(from_attributes=True)


class OverrideIn(BaseModel):
    """Per-occurrence exception. `occurrence_date` identifies which slot in
    the cadence this applies to and is always required; every other field
    is optional and only changed if actually present in the request body -
    the router applies these with `exclude_unset` so, e.g., saving just
    `notes` never silently wipes a previously-set `title` or `cr_number`.
    """

    occurrence_date: date
    title: str | None = Field(default=None, max_length=255)
    status: str | None = Field(default=None, max_length=16)
    notes: str | None = Field(default=None, max_length=20_000)
    cr_number: str | None = Field(default=None, max_length=64)
    skipped: bool | None = None
    override_date: date | None = None
    position: int | None = Field(default=None, ge=0)


class OccurrenceOut(BaseModel):
    recurring_task_id: int
    recurring_key: str
    team_id: int | None
    app_name: str
    slot_date: date
    occurrence_date: date
    rescheduled: bool
    number: int
    title: str
    status: str
    environment: str
    owner: str
    notes: str
    cr_number: str
    script_ref: str
    script_params: dict
    skipped: bool = False
    position: int | None = None
