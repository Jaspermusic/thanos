from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class EnvironmentTagBase(BaseModel):
    name: str
    color: str = "#4f9e7a"

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Name is required")
        return normalized

    @field_validator("color")
    @classmethod
    def validate_color(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) != 7 or not normalized.startswith("#"):
            raise ValueError("Color must be a hex value like #4f9e7a")
        try:
            int(normalized[1:], 16)
        except ValueError as exc:  # pragma: no cover - defensive validator branch
            raise ValueError("Color must be a hex value like #4f9e7a") from exc
        return normalized.lower()


class EnvironmentTagCreate(EnvironmentTagBase):
    position: int | None = None


class EnvironmentTagUpdate(BaseModel):
    name: str | None = None
    color: str | None = None
    position: int | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized = value.strip()
        if not normalized:
            raise ValueError("Name is required")
        return normalized

    @field_validator("color")
    @classmethod
    def validate_color(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized = value.strip()
        if len(normalized) != 7 or not normalized.startswith("#"):
            raise ValueError("Color must be a hex value like #4f9e7a")
        try:
            int(normalized[1:], 16)
        except ValueError as exc:  # pragma: no cover - defensive validator branch
            raise ValueError("Color must be a hex value like #4f9e7a") from exc
        return normalized.lower()


class EnvironmentTagReorderItem(BaseModel):
    id: int
    position: int = Field(ge=0)


class EnvironmentTagOut(BaseModel):
    id: int
    name: str
    color: str
    position: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
