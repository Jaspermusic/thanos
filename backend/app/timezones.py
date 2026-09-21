from __future__ import annotations

from typing import Literal

TimezoneKey = Literal["IST", "CT", "UTC", "KRK"]

TIMEZONES: dict[TimezoneKey, dict[str, str]] = {
    "IST": {"label": "India (IST)", "zone": "Asia/Kolkata", "short": "IST"},
    "CT": {"label": "US Central (CT)", "zone": "America/Chicago", "short": "CT"},
    "UTC": {"label": "UTC", "zone": "UTC", "short": "UTC"},
    "KRK": {"label": "Krakow (CET)", "zone": "Europe/Warsaw", "short": "KRK"},
}

TIMEZONE_ORDER: tuple[TimezoneKey, ...] = ("IST", "CT", "UTC", "KRK")


def get_timezone_zone(key: TimezoneKey) -> str:
    return TIMEZONES[key]["zone"]
