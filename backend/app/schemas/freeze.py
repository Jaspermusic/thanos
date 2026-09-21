from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class FreezeWindowOut(BaseModel):
    id: int
    name: str
    environment: str
    start_at: datetime
    end_at: datetime
    source: str
    synced_at: datetime

    model_config = ConfigDict(from_attributes=True)


class FreezeSyncStatusOut(BaseModel):
    last_run_at: datetime | None
    last_success_at: datetime | None
    success: bool
    windows_count: int
    message: str

    model_config = ConfigDict(from_attributes=True)
