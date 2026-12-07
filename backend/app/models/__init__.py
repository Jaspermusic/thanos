"""Import all model modules so Base.metadata knows about every table before
init_db() runs create_all(). Order doesn't matter for SQLAlchemy declarative
registration but this makes the dependency explicit.

The retired Runner / Script-registry tables (`git_credentials`, `git_repos`,
`repo_scripts`, `repo_script_schedules`, `user_secrets`, `execution_logs`,
`script_entries`, `script_params`, `script_schedules`) are intentionally no
longer mapped. Existing databases keep them, untouched; fresh databases
simply never create them.
"""

from app.models.app_setting import AppSetting  # noqa: F401
from app.models.audit import AuditLog  # noqa: F401
from app.models.cloud_backup import CloudBackupState  # noqa: F401
from app.models.environment_tag import EnvironmentTag  # noqa: F401
from app.models.freeze import FreezeSyncStatus, FreezeWindow  # noqa: F401
from app.models.note import Note  # noqa: F401
from app.models.recurring import OccurrenceOverride, RecurrenceRule, RecurringTask  # noqa: F401
from app.models.task import AppEntity, Release, Task  # noqa: F401
from app.models.team import Team, TeamMembership  # noqa: F401
from app.models.todo import TodoFolder, TodoItem  # noqa: F401
from app.models.user import User  # noqa: F401
from app.models.user_preference import UserPreference  # noqa: F401
from app.models.user_sync import UserSyncState  # noqa: F401
