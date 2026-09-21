from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Guard rails for the note table (see `Note.table_data`). A note's table is
# personal scratch space, not a data warehouse - these caps exist purely so
# a runaway paste or a buggy client can't push an unbounded blob into the
# database (the Notes list endpoint loads every note in full, so one
# oversized table would slow that page down for its owner on every visit).
MAX_TABLE_COLUMNS = 60
MAX_TABLE_ROWS = 2000
MAX_CELL_LENGTH = 10_000
MIN_COLUMN_WIDTH = 48
MAX_COLUMN_WIDTH = 1200
MIN_ROW_HEIGHT = 24
MAX_ROW_HEIGHT = 600


class NoteTableColumn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=255)
    width: int = Field(default=160, ge=MIN_COLUMN_WIDTH, le=MAX_COLUMN_WIDTH)


class NoteTableRow(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    height: int = Field(default=32, ge=MIN_ROW_HEIGHT, le=MAX_ROW_HEIGHT)
    cells: dict[str, str] = Field(default_factory=dict)

    @field_validator("cells")
    @classmethod
    def _cap_cell_length(cls, value: dict[str, str]) -> dict[str, str]:
        for cell in value.values():
            if len(cell) > MAX_CELL_LENGTH:
                raise ValueError(f"Cell text may not exceed {MAX_CELL_LENGTH} characters")
        return value


class NoteTable(BaseModel):
    columns: list[NoteTableColumn] = Field(min_length=1, max_length=MAX_TABLE_COLUMNS)
    rows: list[NoteTableRow] = Field(default_factory=list, max_length=MAX_TABLE_ROWS)

    @field_validator("columns")
    @classmethod
    def _unique_column_ids(cls, value: list[NoteTableColumn]) -> list[NoteTableColumn]:
        ids = [column.id for column in value]
        if len(set(ids)) != len(ids):
            raise ValueError("Column ids must be unique")
        return value

    @field_validator("rows")
    @classmethod
    def _unique_row_ids(cls, value: list[NoteTableRow]) -> list[NoteTableRow]:
        ids = [row.id for row in value]
        if len(set(ids)) != len(ids):
            raise ValueError("Row ids must be unique")
        return value


class NoteCreate(BaseModel):
    title: str = Field(default="Untitled", max_length=255)
    content: str = Field(default="", max_length=200_000)
    tags: str = Field(default="", max_length=2000)
    is_pinned: bool = False
    team_id: int | None = None
    """Create the note straight into a team's shared space. Requires editor
    access on that team; omit (or send null) for a private personal note."""


class NoteUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    content: str | None = Field(default=None, max_length=200_000)
    tags: str | None = Field(default=None, max_length=2000)
    is_pinned: bool | None = None
    team_id: int | None = None
    """Move the note between personal and team space. Like `table_data`,
    absent means "leave as-is" while an explicit null un-shares it back to
    the author's personal notes."""
    expected_updated_at: datetime | None = None
    """Optimistic-concurrency token for shared notes. Send the
    `updated_at` the edit was based on and the write is rejected with 409
    if somebody else saved in the meantime, instead of silently
    overwriting their work. Omit it to force the write through."""
    table_data: NoteTable | None = None
    """`None` is ambiguous on its own here (leave alone vs. remove the
    table), so the router distinguishes the two via pydantic's
    `exclude_unset`: a field that was never sent is left untouched, while
    an explicit `"table_data": null` removes the note's table."""


class NoteReorderEntry(BaseModel):
    """One note's new manual rank. Deliberately carries no `is_pinned` or
    `team_id`: dragging reorders a section, it never moves a note between
    sections."""

    note_id: int
    position: int = Field(ge=0)


class NoteOut(BaseModel):
    id: int
    title: str
    content: str
    tags: str
    is_pinned: bool
    position: int = 0
    table_data: NoteTable | None = None
    team_id: int | None = None
    team_name: str | None = None
    """Resolved team name, so the notes list needs no second lookup."""
    owner_username: str | None = None
    """Who wrote it - only meaningful (and only shown) for team notes."""
    is_owner: bool = False
    """Whether the requesting user is the author. Un-sharing and deleting a
    team note are restricted to the author (or an admin)."""
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
