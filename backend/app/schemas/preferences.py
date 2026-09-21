"""Per-user UI preferences (the Settings page).

Kept deliberately permissive about *values* and strict about *shape*: the
backend validates lengths and character sets so nothing dangerous or
unbounded can be stored, but it does not hard-code the list of theme ids or
calendar view names. Those belong to the frontend, and pinning them here
would mean a backend release every time a theme is added - the failure mode
for an unknown value is trivial anyway (the UI falls back to its default).
"""

from __future__ import annotations

from typing import Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator

Density = Literal["comfortable", "compact"]
ClockFormat = Literal["24h", "12h"]

# A short slug: theme ids ("jetbrains-dark"), calendar view names
# ("dayGridMonth") and timezone codes ("IST", "NYC-OFFICE") all fit, and
# nothing else does.
SLUG_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$"
# An in-app route. Anchored and restricted to a leading slash plus lowercase
# path characters so this can never be turned into an open redirect
# ("//evil.example.com" and "javascript:..." both fail to match).
ROUTE_PATTERN = r"^/[a-z0-9/-]{0,63}$"
# Generous cap so a person's timezone bar can never grow into something
# that costs real time to render or scroll through - there is no legitimate
# reason to track more zones than there are on the planet's UTC offsets.
MAX_TIMEZONES = 30


class TimezoneEntry(BaseModel):
    """One row in a user's own timezone bar. Deliberately just a label and
    an IANA zone name - anyone, anywhere can add whichever zone their team
    cares about, with nothing hard-coded to a specific company's offices."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=SLUG_PATTERN)
    label: str = Field(min_length=1, max_length=60)
    zone: str = Field(min_length=1, max_length=80)

    @field_validator("zone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        if value not in available_timezones():
            raise ValueError(f"'{value}' is not a recognised IANA timezone name.")
        return value


class UserPreferences(BaseModel):
    """The full preference set. Every field is optional so the client can
    PATCH a single setting without having to send (and risk clobbering)
    the others - see `merge` below."""

    model_config = ConfigDict(extra="forbid")

    theme_id: str | None = Field(default=None, pattern=SLUG_PATTERN)
    # The code of whichever entry in `timezones` is currently active/default.
    # A plain slug rather than a fixed set of choices - which zones exist is
    # entirely up to the person using this, not something this codebase can
    # know in advance.
    timezone: str | None = Field(default=None, pattern=SLUG_PATTERN)
    timezones: list[TimezoneEntry] | None = Field(default=None, max_length=MAX_TIMEZONES)
    density: Density | None = None
    clock_format: ClockFormat | None = None
    calendar_default_view: str | None = Field(default=None, pattern=SLUG_PATTERN)
    landing_page: str | None = Field(default=None, pattern=ROUTE_PATTERN)
    default_team_id: int | None = Field(default=None, ge=1)

    @field_validator("timezones")
    @classmethod
    def _at_least_one_unique(cls, value: list[TimezoneEntry] | None) -> list[TimezoneEntry] | None:
        if value is None:
            return value
        if not value:
            raise ValueError("At least one timezone is required - there is always a default.")
        codes = [entry.code for entry in value]
        if len(set(codes)) != len(codes):
            raise ValueError("Timezone codes must be unique.")
        return value

    def merge(self, updates: UserPreferences) -> UserPreferences:
        """Return a copy with only the fields the client actually sent
        overwritten. `exclude_unset` is what makes "clear this setting"
        (explicitly sending null) distinguishable from "don't touch it"
        (omitting the key)."""
        return self.model_copy(update=updates.model_dump(exclude_unset=True))
