"""Deployment modes and the feature matrix that separates them.

Thanos ships as one codebase with two ways to run it:

* **server** - the shared deployment. Many users, teams, per-team edit
  rights, an audit trail. This is the default, and nothing about it
  changes when local mode exists.
* **local** - a single-person copy someone runs on their own laptop for
  speed and convenience. There is exactly one account (the admin from
  `.env`), so everything that exists purely to mediate between *multiple*
  people is dead weight: user management, teams, per-team sharing, and the
  audit log that records who-did-what.

The important design rule: **local mode is a switch, not a fork.** There is
no second application, no duplicated pages and no parallel schema. Every
difference between the two modes is expressed here as a feature flag, and
both backend and frontend read this same matrix (the frontend gets it from
`GET /api/system/config`). A change to a shared feature therefore lands in
both modes automatically, which is exactly what we want: nobody has to
remember to port a fix twice.

Consequences worth knowing:

* The *database schema is identical* in both modes. Local mode does not
  drop the teams/users tables, it just stops exposing them. That is what
  makes a local database restorable onto a server (and vice versa).
* Disabled features are refused at the API layer, not merely hidden in the
  UI. Hiding a button is a usability choice; refusing the endpoint is what
  actually makes the guarantee true.
"""

from __future__ import annotations

from enum import StrEnum

from app.config import settings


class DeploymentMode(StrEnum):
    server = "server"
    local = "local"


class Feature(StrEnum):
    """Capabilities that differ between deployment modes.

    Anything NOT listed here is unconditionally available - the vast
    majority of Thanos (calendar, release trains, to-dos, notes, script
    registry, runner, freezes, settings) is identical in both modes.
    """

    user_management = "user_management"
    """The Users page and every create/update/delete-user endpoint. Local
    mode has a single account defined in .env, so there is nothing to
    manage and no second person to manage it for."""

    teams = "teams"
    """Teams, team membership, and every place the UI asks 'which
    application/team is this for?'. Locally there is one implicit
    workspace, so the question has exactly one possible answer and asking
    it is pure friction."""

    audit_log = "audit_log"
    """The who-did-what trail. Its value is attributing an action to one of
    several people; with a single account it only ever names you."""

    sharing = "sharing"
    """Sharing notes and runner secrets with a team. Needs someone to share
    *with*."""

    # --- Optional sections, on by default in both modes ---
    #
    # Unlike the four above (which exist because *local mode* structurally
    # cannot support them), everything below is a deliberate on/off switch
    # for a whole area of the app. They default to enabled everywhere and
    # are meant to be turned off from the Settings page by an operator who
    # simply does not use that part of Thanos - an install with no
    # ServiceNow instance behind it, for example, has no reason to render a
    # Freezes page or dial out to SNOW every morning.

    freezes = "freezes"
    """The Freezes page, the /api/freezes endpoints, and the daily
    ServiceNow change-freeze sync (plus the freeze overlays on the calendar
    and dashboard). Turning this off stops Thanos contacting SNOW at all."""

    runner = "runner"
    """The Runner: git-backed shell jobs, their schedules and secrets."""

    notes = "notes"
    """The Notes page and its API."""

    todo = "todo"
    """The To-Do page, its API, and the due-today badge in the sidebar."""

    release_trains = "release_trains"
    """Recurring release trains and their generated occurrences."""


# The matrix itself. Kept explicit (rather than "server minus a list") so
# that adding a Feature forces a deliberate decision for both modes instead
# of silently defaulting one of them on.
#
# Features that exist only to mediate between multiple people. These are
# the ones local mode genuinely cannot support.
_MULTI_USER_ONLY = frozenset(
    {
        Feature.user_management,
        Feature.teams,
        Feature.audit_log,
        Feature.sharing,
    }
)

# Optional sections - available in both modes, switchable at runtime.
_OPTIONAL = frozenset(Feature) - _MULTI_USER_ONLY

_ENABLED: dict[DeploymentMode, frozenset[Feature]] = {
    DeploymentMode.server: frozenset(Feature),
    DeploymentMode.local: _OPTIONAL,
}

# Runtime on/off overrides, layered on top of the matrix above.
#
# Held in a module-level dict rather than read from the database on every
# call so that `is_enabled()` stays *synchronous*: it is called from
# request handlers, dependencies and background jobs alike, and making it
# async would force an `await` into every one of those call sites for a
# value that changes perhaps twice a year.
#
# `app/services/app_settings.py` owns keeping this in sync - it pushes the
# stored overrides in here at startup and again on every settings save.
# The dependency runs one way only (services -> features), so there is no
# import cycle.
_overrides: dict[Feature, bool] = {}


def set_overrides(raw: dict[str, bool]) -> None:
    """Replace the runtime overrides. Unknown names are ignored.

    Called by the settings service; not intended for use anywhere else.
    Unknown keys are tolerated here (rather than raising) because this runs
    during startup - a stale name left in the database by an older version
    should not stop the app from booting. The API layer rejects unknown
    names at write time, which is where a typo can still be reported to
    the person who made it.
    """
    resolved: dict[Feature, bool] = {}
    for name, value in raw.items():
        try:
            resolved[Feature(name)] = bool(value)
        except ValueError:
            continue
    _overrides.clear()
    _overrides.update(resolved)


def default_enabled(mode: DeploymentMode | None = None) -> frozenset[Feature]:
    """The mode's built-in defaults, ignoring any runtime override."""
    return _ENABLED[mode or current_mode()]


def is_overridable(feature: Feature) -> bool:
    """Whether this feature can be switched on in the current mode.

    The multi-user features are structurally unavailable in local mode -
    there is exactly one account, so "manage users" and "share with a
    team" have nothing to act on. Offering a switch that cannot work is
    worse than offering no switch, so they are reported as fixed.
    """
    if is_local() and feature in _MULTI_USER_ONLY:
        return False
    return True


def current_mode() -> DeploymentMode:
    """The mode this process is running in.

    Unrecognised values fall back to `server` rather than raising: the
    strict-but-wrong alternative is a process that refuses to boot because
    of a typo in an env var, and server mode is the safe default because it
    enables *more* access control, not less.
    """
    try:
        return DeploymentMode(settings.mode.strip().lower())
    except ValueError:
        return DeploymentMode.server


def is_local() -> bool:
    return current_mode() is DeploymentMode.local


def is_enabled(feature: Feature) -> bool:
    """Whether a feature is live right now.

    A runtime override wins over the mode default, except where the mode
    structurally cannot support the feature at all - local mode has one
    account, so no amount of toggling makes user management meaningful.
    """
    if not is_overridable(feature):
        return False
    override = _overrides.get(feature)
    if override is not None:
        return override
    return feature in _ENABLED[current_mode()]


def enabled_features() -> list[str]:
    """Sorted list of currently-enabled feature names, for the config endpoint."""
    return sorted(f.value for f in Feature if is_enabled(f))


def all_features() -> list[str]:
    """Every feature name Thanos knows about, enabled or not."""
    return sorted(f.value for f in Feature)


def overridable_features() -> list[str]:
    """Feature names that can actually be toggled in the current mode.

    The Settings page uses this to decide which switches to render as live
    controls and which to show as fixed by the deployment mode.
    """
    return sorted(f.value for f in Feature if is_overridable(f))
