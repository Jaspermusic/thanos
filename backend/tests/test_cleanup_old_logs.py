"""Regression test: cleanup_old_logs must never delete application logs.

The logs directory contains both per-run script logs (the Script Registry
used to write these via `script_runner._persist_log`; Runner keeps its
logs in the DB instead, so only legacy files remain, and old ones are
still worth pruning) and the application's own log files (app.log,
rotation suffixes like thanos.log.1). The scheduled cleanup must only
remove run logs, or an idle server loses its live application log —
see the bug report for the full failure mode.
"""

import time
from pathlib import Path
from unittest.mock import patch

from app.services.scheduler import _is_run_log, cleanup_old_logs


def test_is_run_log_recognises_script_runner_filenames():
    """Legacy filenames the old Script Registry produced still match."""
    assert _is_run_log("adhoc_deploy_1722345678.log") is True
    assert _is_run_log("script_schedule_5_build_1722345678.log") is True
    assert _is_run_log("repo_schedule_12_my-script_1722345679.log") is True


def test_is_run_log_rejects_application_logs():
    """Application log files must never be considered run logs."""
    assert _is_run_log("app.log") is False
    assert _is_run_log("thanos.log") is False
    assert _is_run_log("thanos.log.1") is False
    assert _is_run_log("uvicorn.log") is False
    assert _is_run_log("access.log") is False
    # Rotation with date suffix
    assert _is_run_log("thanos-2026-07-01.log") is False


async def test_cleanup_old_logs_does_not_delete_app_log(tmp_path: Path):
    """The live application log must survive cleanup even when old."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    # Create an application log that is old enough to be prunable.
    app_log = logs_dir / "app.log"
    app_log.write_text("server output here\n")
    old_mtime = time.time() - (60 * 86400)  # 60 days ago
    import os

    os.utime(app_log, (old_mtime, old_mtime))

    # Create a rotated app log — also old.
    rotated = logs_dir / "thanos.log.1"
    rotated.write_text("rotated\n")
    os.utime(rotated, (old_mtime, old_mtime))

    # Create a legitimate old run log that SHOULD be deleted.
    run_log = logs_dir / "adhoc_deploy_1700000000.log"
    run_log.write_text("script output\n")
    os.utime(run_log, (old_mtime, old_mtime))

    # Create a recent run log that should be kept.
    recent_log = logs_dir / "adhoc_build_1722345678.log"
    recent_log.write_text("recent run\n")

    with patch("app.services.scheduler.settings") as mock_settings:
        mock_settings.logs_dir = logs_dir
        await cleanup_old_logs(days=30)

    # Application logs must survive.
    assert app_log.exists(), "app.log was deleted — the original bug"
    assert rotated.exists(), "rotated app log was deleted"
    # Old run log should be gone.
    assert not run_log.exists(), "old run log should have been pruned"
    # Recent run log should survive.
    assert recent_log.exists(), "recent run log should not be pruned"
