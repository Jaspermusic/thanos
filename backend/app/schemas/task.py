from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The four states the UI knows how to render. Constrained here rather than
# left as a free-form string so a typo (or a stale client) can never store
# a status the calendar has no colour, filter or icon for - it becomes a
# clear 422 instead of an invisible task.
TaskStatus = Literal["pending", "in_progress", "blocked", "done"]

# Generous but finite ceilings. Every one of these lands in a SQLite TEXT
# column and is rendered in the calendar, so the only thing an unbounded
# field buys is the ability for one person to paste a novel into a title
# and break the layout (or the disk).
MAX_TITLE = 300
MAX_SHORT_FIELD = 200
MAX_NOTES = 20_000


class TaskCreate(BaseModel):
    team_id: int | None = None
    app_name: str = Field(default="General", min_length=1, max_length=MAX_SHORT_FIELD)
    release_name: str = Field(default="Default", min_length=1, max_length=MAX_SHORT_FIELD)
    title: str = Field(min_length=1, max_length=MAX_TITLE)
    due_date: date | None = None
    environment: str = Field(default="prod", max_length=MAX_SHORT_FIELD)
    owner: str = Field(default="", max_length=MAX_SHORT_FIELD)
    cr_number: str = Field(default="", max_length=MAX_SHORT_FIELD)
    notes: str = Field(default="", max_length=MAX_NOTES)
    script_ref: str = Field(default="", max_length=MAX_SHORT_FIELD)
    script_params: dict = Field(default_factory=dict)


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=MAX_TITLE)
    due_date: date | None = None
    position: int | None = Field(default=None, ge=0)
    environment: str | None = Field(default=None, max_length=MAX_SHORT_FIELD)
    status: TaskStatus | None = None
    is_skipped: bool | None = None
    owner: str | None = Field(default=None, max_length=MAX_SHORT_FIELD)
    cr_number: str | None = Field(default=None, max_length=MAX_SHORT_FIELD)
    notes: str | None = Field(default=None, max_length=MAX_NOTES)
    script_ref: str | None = Field(default=None, max_length=MAX_SHORT_FIELD)
    script_params: dict | None = None


class TaskReorderItem(BaseModel):
    id: int
    position: int = Field(ge=0)


class TaskOut(BaseModel):
    id: int
    team_id: int | None
    app_name: str
    release_name: str
    title: str
    due_date: date | None
    position: int
    environment: str
    status: str
    is_skipped: bool
    owner: str
    cr_number: str
    notes: str
    script_ref: str
    script_params: dict
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
