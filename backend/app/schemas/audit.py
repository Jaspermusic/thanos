from datetime import datetime

from pydantic import BaseModel, ConfigDict


class AuditLogOut(BaseModel):
    id: int
    timestamp: datetime
    actor: str
    action: str
    target: str
    detail: dict
    ip: str

    model_config = ConfigDict(from_attributes=True)
