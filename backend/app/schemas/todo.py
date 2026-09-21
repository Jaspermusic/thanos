from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TodoFolderState = Literal["active", "completed", "archived"]

# Ceilings matching the model's column widths - a clean 422 instead of a
# database-layer truncation or error when someone pastes War and Peace.
MAX_FOLDER_NAME = 255
MAX_TODO_TITLE = 255
MAX_TODO_NOTES = 20_000
MAX_COLOR = 32


class TodoFolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_FOLDER_NAME)
    color: str = Field(default="", max_length=MAX_COLOR)
    state: TodoFolderState = "active"
    parent_id: int | None = None
    is_system: bool = False
    """Only the Tasks-tab inbox sets this; see `TodoFolder.is_system`."""


class TodoFolderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=MAX_FOLDER_NAME)
    color: str | None = Field(default=None, max_length=MAX_COLOR)
    state: TodoFolderState | None = None
    parent_id: int | None = None
    position: int | None = None


class TodoFolderReorderEntry(BaseModel):
    folder_id: int
    parent_id: int | None = None
    position: int


class TodoItemReorderEntry(BaseModel):
    """One item's new home after a drag: which list it belongs to and where
    it sits in that list."""

    item_id: int
    folder_id: int
    position: int


class TodoMyDayReorderEntry(BaseModel):
    """One item's new rank in the cross-list My Day view.

    Deliberately carries no folder_id: this reorder never moves a task
    between lists, it only re-prioritises the day.
    """

    item_id: int
    my_day_position: int


class TodoFolderOut(BaseModel):
    id: int
    parent_id: int | None
    name: str
    color: str
    state: TodoFolderState
    is_system: bool = False
    position: int
    created_at: datetime
    item_count: int
    direct_item_count: int
    pending_item_count: int

    model_config = ConfigDict(from_attributes=True)


class TodoItemCreate(BaseModel):
    folder_id: int
    title: str = Field(min_length=1, max_length=MAX_TODO_TITLE)
    notes: str = Field(default="", max_length=MAX_TODO_NOTES)
    deadline: date | None = None
    done: bool = False
    is_favorite: bool = False


class TodoItemUpdate(BaseModel):
    folder_id: int | None = None
    title: str | None = Field(default=None, min_length=1, max_length=MAX_TODO_TITLE)
    notes: str | None = Field(default=None, max_length=MAX_TODO_NOTES)
    deadline: date | None = None
    done: bool | None = None
    is_favorite: bool | None = None
    position: int | None = None


class TodoItemOut(BaseModel):
    id: int
    folder_id: int
    title: str
    notes: str
    deadline: date | None
    done: bool
    is_favorite: bool
    position: int
    my_day_position: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class TodoBreadcrumbSegment(BaseModel):
    id: int
    name: str


class TodoSearchResultOut(BaseModel):
    id: int
    folder_id: int
    title: str
    notes: str
    deadline: date | None
    done: bool
    is_favorite: bool
    updated_at: datetime
    folder_path: list[TodoBreadcrumbSegment]
