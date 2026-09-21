"""The shape of Thanos's global, runtime-editable settings.

Everything in this model can be changed from the Settings page while the
app is running, and takes effect without a restart. That is the whole
point of the file: knobs that used to be constants in the source (or
env vars that needed a redeploy) live here instead, so reconfiguring the
tool never means editing code.

Relationship to `app/config.py`:

* `config.py` (env vars) still owns everything needed to *boot* - the
  database URL, the secret key, filesystem paths, credentials. Those
  cannot live in the database, because you need them before the database
  is reachable.
* This model owns everything needed to *operate* - retention, cadences,
  limits, branding, and which features exist at all.

On first boot every field below is seeded from its `config.py`
counterpart where one exists (see `default_factory`), so an existing
install keeps its current behaviour exactly and `.env` remains the way to
bootstrap a brand-new machine. From then on the database row is
authoritative and the env var is only a fallback.

`extra="forbid"` is deliberate: the Settings page offers a raw JSON
editor, and silently swallowing a typo'd key would mean a setting that
appears saved but does nothing. Rejecting unknown keys turns that into an
immediate, obvious error instead.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import settings
from app.features import Feature


class AppSettings(BaseModel):
    """Global runtime configuration. One instance per deployment."""

    model_config = ConfigDict(extra="forbid")

    # ---------------------------------------------------------------
    # Feature switches
    # ---------------------------------------------------------------
    features: dict[str, bool] = Field(
        default_factory=dict,
        description=(
            "Runtime on/off overrides for named features, layered on top of "
            "the deployment-mode defaults in app/features.py. Only keys "
            "present here override anything; omit a feature to inherit the "
            "default for the current mode."
        ),
    )

    @field_validator("features")
    @classmethod
    def _known_features_only(cls, value: dict[str, bool]) -> dict[str, bool]:
        """Reject unknown feature names rather than storing them.

        A typo like `"freezez": false` would otherwise sit in the database
        looking authoritative while the real feature stayed on, which is a
        genuinely confusing failure to debug.
        """
        known = {f.value for f in Feature}
        unknown = sorted(set(value) - known)
        if unknown:
            raise ValueError(f"Unknown feature name(s): {', '.join(unknown)}. Known: {', '.join(sorted(known))}")
        return value

    # ---------------------------------------------------------------
    # Branding / identity
    # ---------------------------------------------------------------
    app_name: str = Field(default_factory=lambda: settings.app_name, min_length=1, max_length=60)
    app_tagline: str = Field(default="Release Ops", max_length=80)
    support_email: str = Field(default="", max_length=200)

    # ---------------------------------------------------------------
    # ServiceNow freeze sync
    # ---------------------------------------------------------------
    snow_sync_enabled: bool = Field(default_factory=lambda: settings.snow_sync_enabled)
    snow_sync_hour_utc: int = Field(default_factory=lambda: settings.snow_sync_hour_utc, ge=0, le=23)
    snow_sync_minute_utc: int = Field(default=0, ge=0, le=59)
    snow_sync_timeout_seconds: int = Field(default_factory=lambda: settings.snow_sync_timeout_seconds, ge=1, le=600)
    snow_schedules_limit: int = Field(default=500, ge=1, le=10_000)
    snow_spans_limit: int = Field(default=1000, ge=1, le=10_000)
    snow_max_attempts: int = Field(default=3, ge=1, le=10)
    snow_retry_base_delay_seconds: float = Field(default=2.0, ge=0.0, le=60.0)
    snow_floating_timezone: str = Field(
        default="US/Central",
        max_length=64,
        description=(
            "IANA timezone used to interpret ServiceNow schedule spans whose "
            "times carry no trailing 'Z'. ServiceNow stores those as floating "
            "local times against the parent schedule's timezone; when that "
            "schedule leaves its timezone blank, this value is used instead. "
            "Set it to the timezone your ServiceNow instance defaults to."
        ),
    )
    freeze_environments: list[str] = Field(
        default=["prod", "cert"],
        description=(
            "Lower-cased keywords matched against a ServiceNow schedule name "
            "to decide which environment(s) a freeze applies to. A schedule "
            "matching none of these is ignored entirely."
        ),
    )
    freeze_cancelled_keywords: list[str] = Field(
        default=["canceled", "cancelled"],
        description="Schedule names containing any of these are dropped as cancelled.",
    )
    freeze_default_days_back: int = Field(default=45, ge=0, le=3650)
    freeze_default_days_ahead: int = Field(default=180, ge=1, le=3650)

    @field_validator("freeze_environments", "freeze_cancelled_keywords")
    @classmethod
    def _clean_keywords(cls, value: list[str]) -> list[str]:
        """Normalise to lower-case, drop blanks, de-duplicate but keep order.

        The sync matches these with a substring test on a lower-cased
        schedule name, so an entry with stray whitespace or capitals would
        silently never match.
        """
        cleaned: list[str] = []
        for entry in value:
            token = entry.strip().lower()
            if token and token not in cleaned:
                cleaned.append(token)
        return cleaned

    # ---------------------------------------------------------------
    # Retention (days). The nightly maintenance jobs read these.
    # ---------------------------------------------------------------
    audit_retention_days: int = Field(default_factory=lambda: settings.audit_retention_days, ge=1, le=3650)
    execution_log_retention_days: int = Field(
        default_factory=lambda: settings.execution_log_retention_days, ge=1, le=3650
    )
    repo_run_log_retention_days: int = Field(
        default_factory=lambda: settings.repo_run_log_retention_days, ge=1, le=3650
    )

    # ---------------------------------------------------------------
    # Scheduler cadences. Hour/minute are UTC.
    # ---------------------------------------------------------------
    daily_digest_hour_utc: int = Field(default=7, ge=0, le=23)
    daily_digest_minute_utc: int = Field(default=0, ge=0, le=59)
    maintenance_hour_utc: int = Field(
        default=3,
        ge=0,
        le=23,
        description=(
            "Hour the nightly cleanup/retention sweeps run. Each individual "
            "job keeps its own fixed minute offset within this hour so they "
            "never contend for the database at the same instant."
        ),
    )
    db_backup_hour_utc: int = Field(default=2, ge=0, le=23)
    db_backup_minute_utc: int = Field(default=30, ge=0, le=59)
    sandbox_cleanup_interval_hours: int = Field(default=6, ge=1, le=168)
    user_sync_interval_hours: int = Field(default=3, ge=1, le=168)

    # ---------------------------------------------------------------
    # Execution limits
    # ---------------------------------------------------------------
    script_timeout_seconds: int = Field(default_factory=lambda: settings.script_timeout_seconds, ge=1, le=86_400)
    script_max_concurrent_runs: int = Field(default_factory=lambda: settings.script_max_concurrent_runs, ge=1, le=100)
    repo_run_artifact_max_total_mb: int = Field(
        default_factory=lambda: settings.repo_run_artifact_max_total_mb, ge=1, le=10_240
    )
    repo_run_artifact_max_files: int = Field(
        default_factory=lambda: settings.repo_run_artifact_max_files, ge=1, le=10_000
    )
    user_secret_max_per_user: int = Field(default_factory=lambda: settings.user_secret_max_per_user, ge=1, le=10_000)

    # ---------------------------------------------------------------
    # Frontend behaviour. Served to the browser via /api/system/config so
    # the UI can be retuned without a rebuild.
    # ---------------------------------------------------------------
    ui_system_poll_seconds: int = Field(default=60, ge=5, le=3600)
    ui_freeze_poll_seconds: int = Field(default=300, ge=10, le=86_400)
    ui_query_stale_seconds: int = Field(default=15, ge=0, le=3600)
    ui_audit_page_size: int = Field(default=200, ge=1, le=1000)
    ui_calendar_days_back: int = Field(default=60, ge=1, le=3650)
    ui_calendar_days_ahead: int = Field(default=120, ge=1, le=3650)
    ui_freezes_days_back: int = Field(default=365, ge=1, le=3650)
    ui_freezes_days_ahead: int = Field(default=365, ge=1, le=3650)
    ui_runner_history_limit: int = Field(default=20, ge=1, le=500)


def default_settings() -> AppSettings:
    """A fresh instance carrying every default (env-seeded where relevant).

    Used both to seed the first database row and to power the Settings
    page's "reset to defaults" action.
    """
    return AppSettings()
