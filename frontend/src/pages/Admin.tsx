import { useState } from "react";
import { Link } from "react-router-dom";
import toast from "react-hot-toast";
import {
  useRunnerOverview,
  useDeleteRunnerLogs,
  useDeleteUserRunnerLogs,
  usePurgeSandboxes,
} from "../api/gitHooks";
import {
  useBackups,
  useCreateBackup,
  useDeleteBackup,
  useDataOverview,
  useExportTeamData,
  useExportUserData,
  useIntegrityCheck,
  useQuarantineTeam,
  useQuarantineUser,
  useRestoreBackup,
  useStorageUsage,
  type BackupInfo,
  type TeamDataStats,
  type UserDataStats,
} from "../api/hooks";
import CloudBackupPanel from "../components/CloudBackupPanel";
import { parseServerDate } from "../utils/serverDate";
import { getErrorMessage } from "../utils/errorMessage";
import { formatBytes } from "../utils/formatBytes";
import { useFeature, useIsLocalMode } from "../hooks/useDeploymentConfig";
import { useNow } from "../hooks/useNow";

function SectionCard({ title, description, children }: { title: string; description?: string; children: React.ReactNode }) {
  return (
    <div className="thanos-card p-5">
      <div className="mb-4">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-thanos-text">{title}</h2>
        {description && <p className="mt-1 text-xs text-thanos-text-dim">{description}</p>}
      </div>
      {children}
    </div>
  );
}

function BackupRestorePanel() {
  const { data: backups = [], isLoading } = useBackups();
  const createBackup = useCreateBackup();
  const restoreBackup = useRestoreBackup();
  const deleteBackup = useDeleteBackup();
  const [confirming, setConfirming] = useState<BackupInfo | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState<BackupInfo | null>(null);

  async function handleBackupNow() {
    try {
      await createBackup.mutateAsync();
      toast.success("Backup created");
    } catch (err) {
      toast.error(getErrorMessage(err, "Backup failed"));
    }
  }

  async function handleRestore(backup: BackupInfo) {
    try {
      await restoreBackup.mutateAsync(backup.filename);
      toast.success(`Restored from ${backup.filename} - a safety snapshot of the pre-restore state was also taken`);
      setConfirming(null);
    } catch (err) {
      toast.error(getErrorMessage(err, "Restore failed"));
    }
  }

  async function handleDelete(backup: BackupInfo) {
    try {
      await deleteBackup.mutateAsync(backup.filename);
      toast.success(`Deleted ${backup.filename}`);
      setConfirmingDelete(null);
      // Never leave a restore prompt pointing at a file that no longer exists.
      if (confirming?.filename === backup.filename) setConfirming(null);
    } catch (err) {
      toast.error(getErrorMessage(err, "Delete failed"));
    }
  }

  const latest = backups[0];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <button
          onClick={() => void handleBackupNow()}
          disabled={createBackup.isPending}
          className="thanos-btn thanos-btn-primary thanos-btn-sm"
        >
          {createBackup.isPending ? "Backing up…" : "Backup now"}
        </button>
        {latest && (
          <button
            onClick={() => setConfirming(latest)}
            disabled={restoreBackup.isPending}
            className="thanos-btn thanos-btn-sm"
          >
            Restore latest backup
          </button>
        )}
        <span className="text-xs text-thanos-text-dim">
          {isLoading ? "Loading…" : `${backups.length} snapshot${backups.length === 1 ? "" : "s"} available`}
        </span>
      </div>

      {confirming && (
        <div className="rounded border border-thanos-red/50 bg-thanos-red/10 p-3 text-sm">
          <p className="text-thanos-text">
            Restore the database to <span className="font-semibold">{confirming.filename}</span> (
            {parseServerDate(confirming.created_at).toLocaleString()})? Everything created or changed after that snapshot
            will be lost from the live database - a safety snapshot of the current state is taken automatically
            first, so this itself can always be undone.
          </p>
          <div className="mt-3 flex gap-2">
            <button
              onClick={() => void handleRestore(confirming)}
              disabled={restoreBackup.isPending}
              className="thanos-btn thanos-btn-danger thanos-btn-sm"
            >
              {restoreBackup.isPending ? "Restoring…" : "Yes, restore"}
            </button>
            <button onClick={() => setConfirming(null)} className="thanos-btn thanos-btn-sm">
              Cancel
            </button>
          </div>
        </div>
      )}

      {backups.length > 0 && (
        <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
          {backups.map((backup) => (
            <div key={backup.filename} className="flex items-center justify-between gap-3 px-4 py-2 text-sm">
              <div className="min-w-0">
                <p className="truncate text-thanos-text">{backup.filename}</p>
                <p className="text-xs text-thanos-text-dim">
                  {parseServerDate(backup.created_at).toLocaleString()} · {formatBytes(backup.size_bytes)}
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-2">
                {confirmingDelete?.filename === backup.filename ? (
                  <>
                    <span className="text-xs text-thanos-text-dim">Delete permanently?</span>
                    <button
                      onClick={() => void handleDelete(backup)}
                      disabled={deleteBackup.isPending}
                      className="thanos-btn thanos-btn-danger thanos-btn-sm"
                    >
                      {deleteBackup.isPending ? "Deleting…" : "Yes, delete"}
                    </button>
                    <button onClick={() => setConfirmingDelete(null)} className="thanos-btn thanos-btn-sm">
                      Cancel
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      onClick={() => setConfirming(backup)}
                      disabled={restoreBackup.isPending}
                      className="thanos-btn thanos-btn-sm"
                    >
                      Restore
                    </button>
                    <button
                      onClick={() => setConfirmingDelete(backup)}
                      disabled={deleteBackup.isPending}
                      title="Delete this snapshot"
                      className="thanos-btn thanos-btn-ghost thanos-btn-sm text-thanos-red"
                    >
                      Delete
                    </button>
                  </>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function DiagnosticsPanel() {
  const { data: storage } = useStorageUsage();
  const integrityCheck = useIntegrityCheck();
  const [result, setResult] = useState<string | null>(null);

  async function runCheck() {
    try {
      const res = await integrityCheck.mutateAsync();
      setResult(res.detail);
      if (res.ok) toast.success("Database integrity check passed");
      else toast.error("Database integrity check found problems - see details below");
    } catch (err) {
      toast.error(getErrorMessage(err, "Integrity check failed"));
    }
  }

  return (
    <div className="space-y-4">
      {storage && (
        <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
          <div>
            <dt className="text-xs text-thanos-text-dim">Live database</dt>
            <dd className="text-thanos-text">{formatBytes(storage.live_db_bytes)}</dd>
          </div>
          <div>
            <dt className="text-xs text-thanos-text-dim">Backups on disk</dt>
            <dd className="text-thanos-text">{formatBytes(storage.backups_dir_bytes)}</dd>
          </div>
          <div>
            <dt className="text-xs text-thanos-text-dim">Backup count</dt>
            <dd className="text-thanos-text">{storage.backup_count}</dd>
          </div>
        </dl>
      )}
      <div>
        <button onClick={() => void runCheck()} disabled={integrityCheck.isPending} className="thanos-btn thanos-btn-sm">
          {integrityCheck.isPending ? "Checking…" : "Run database integrity check"}
        </button>
        {result && <p className="mt-2 text-xs text-thanos-text-dim">{result}</p>}
      </div>
    </div>
  );
}

function relativeTime(iso: string | null, now: number): string {
  if (!iso) return "No activity yet";
  const then = parseServerDate(iso).getTime();
  const diffMs = now - then;
  const minutes = Math.round(diffMs / 60000);
  if (minutes < 1) return "Just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  return `${days}d ago`;
}

/** "Xm ago" that keeps counting. Takes its clock from the shared ticker so
 * a page left open overnight does not still claim the last activity was
 * two minutes ago. */
function RelativeTime({ iso }: { iso: string | null }) {
  const now = useNow();
  return <>{relativeTime(iso, now)}</>;
}

function QuarantineTeamRow({ team }: { team: TeamDataStats }) {
  const exportTeam = useExportTeamData();
  const quarantineTeam = useQuarantineTeam();
  const [confirming, setConfirming] = useState(false);
  const [typed, setTyped] = useState("");
  const empty = team.apps === 0 && team.tasks === 0 && team.release_trains === 0;

  async function handleExport() {
    try {
      await exportTeam.mutateAsync({ id: team.team_id, key: team.team_key });
    } catch (err) {
      toast.error(getErrorMessage(err, "Export failed"));
    }
  }

  async function handleQuarantine() {
    try {
      await quarantineTeam.mutateAsync({ teamId: team.team_id, confirmName: typed });
      toast.success(`${team.team_name}'s calendar data was exported then cleared`);
      setConfirming(false);
      setTyped("");
    } catch (err) {
      toast.error(getErrorMessage(err, "Quarantine failed"));
    }
  }

  return (
    <div className="px-4 py-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate font-medium text-thanos-text">{team.team_name}</p>
          <p className="text-xs text-thanos-text-dim">
            {team.apps} apps · {team.releases} releases · {team.tasks} tasks · {team.release_trains} release trains ·{" "}
            <RelativeTime iso={team.last_activity} />
          </p>
        </div>
        <div className="flex shrink-0 gap-2">
          <button onClick={() => void handleExport()} disabled={exportTeam.isPending} className="thanos-btn thanos-btn-sm">
            Export
          </button>
          <button
            onClick={() => setConfirming(true)}
            disabled={empty || quarantineTeam.isPending}
            title={empty ? "Nothing to clear - this team already has no calendar data" : undefined}
            className="thanos-btn thanos-btn-danger thanos-btn-sm"
          >
            Clear data
          </button>
        </div>
      </div>
      {confirming && (
        <div className="mt-3 rounded border border-thanos-red/50 bg-thanos-red/10 p-3">
          <p className="text-thanos-text">
            This exports <span className="font-semibold">{team.team_name}</span>'s apps, releases, tasks, and release
            trains to a recoverable file, then deletes them. The team itself and its member roster are kept - only
            the calendar content is cleared. Type the team name (<span className="font-semibold">{team.team_name}</span>)
            to confirm.
          </p>
          <input
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder={team.team_name}
            className="thanos-input mt-2 w-full text-sm"
          />
          <div className="mt-3 flex gap-2">
            <button
              onClick={() => void handleQuarantine()}
              disabled={typed !== team.team_name || quarantineTeam.isPending}
              className="thanos-btn thanos-btn-danger thanos-btn-sm"
            >
              {quarantineTeam.isPending ? "Clearing…" : "Yes, clear this team's data"}
            </button>
            <button
              onClick={() => {
                setConfirming(false);
                setTyped("");
              }}
              className="thanos-btn thanos-btn-sm"
            >
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function QuarantineUserRow({ user }: { user: UserDataStats }) {
  const exportUser = useExportUserData();
  const quarantineUser = useQuarantineUser();
  const [confirming, setConfirming] = useState(false);
  const [typed, setTyped] = useState("");
  const empty = user.notes === 0 && user.todo_items === 0;

  async function handleExport() {
    try {
      await exportUser.mutateAsync({ id: user.user_id, username: user.username });
    } catch (err) {
      toast.error(getErrorMessage(err, "Export failed"));
    }
  }

  async function handleQuarantine() {
    try {
      await quarantineUser.mutateAsync({ userId: user.user_id, confirmUsername: typed });
      toast.success(`${user.username}'s notes and to-dos were exported then cleared`);
      setConfirming(false);
      setTyped("");
    } catch (err) {
      toast.error(getErrorMessage(err, "Quarantine failed"));
    }
  }

  return (
    <div className="px-4 py-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate font-medium text-thanos-text">{user.username}</p>
          <p className="text-xs text-thanos-text-dim">
            {user.notes} notes · {user.todo_folders} folders · {user.todo_items} to-dos · <RelativeTime iso={user.last_activity} />
          </p>
        </div>
        <div className="flex shrink-0 gap-2">
          <button onClick={() => void handleExport()} disabled={exportUser.isPending} className="thanos-btn thanos-btn-sm">
            Export
          </button>
          <button
            onClick={() => setConfirming(true)}
            disabled={empty || quarantineUser.isPending}
            title={empty ? "Nothing to clear - this user has no notes or to-dos" : undefined}
            className="thanos-btn thanos-btn-danger thanos-btn-sm"
          >
            Clear data
          </button>
        </div>
      </div>
      {confirming && (
        <div className="mt-3 rounded border border-thanos-red/50 bg-thanos-red/10 p-3">
          <p className="text-thanos-text">
            This exports <span className="font-semibold">{user.username}</span>'s notes and to-dos to a recoverable
            file, then deletes them. Their account, role, and team access are kept - only personal notes/to-do
            content is cleared. Type the username (<span className="font-semibold">{user.username}</span>) to
            confirm.
          </p>
          <input
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder={user.username}
            className="thanos-input mt-2 w-full text-sm"
          />
          <div className="mt-3 flex gap-2">
            <button
              onClick={() => void handleQuarantine()}
              disabled={typed !== user.username || quarantineUser.isPending}
              className="thanos-btn thanos-btn-danger thanos-btn-sm"
            >
              {quarantineUser.isPending ? "Clearing…" : "Yes, clear this user's data"}
            </button>
            <button
              onClick={() => {
                setConfirming(false);
                setTyped("");
              }}
              className="thanos-btn thanos-btn-sm"
            >
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function DataManagementPanel() {
  const { data, isLoading } = useDataOverview();

  if (isLoading) return <p className="text-sm text-thanos-text-dim">Loading…</p>;
  if (!data) return null;

  return (
    <div className="space-y-5">
      <div>
        <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">By application team</h3>
        <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
          {data.teams.map((team) => (
            <QuarantineTeamRow key={team.team_id} team={team} />
          ))}
        </div>
      </div>
      <div>
        <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">By user (personal notes/to-dos)</h3>
        <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
          {data.users.map((user) => (
            <QuarantineUserRow key={user.user_id} user={user} />
          ))}
        </div>
      </div>
      {data.quarantine_exports.length > 0 && (
        <div>
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">
            Recoverable exports on disk (thanos_data/quarantine/)
          </h3>
          <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
            {data.quarantine_exports.map((exp) => (
              <div key={exp.filename} className="flex items-center justify-between px-4 py-2 text-xs text-thanos-text-dim">
                <span className="truncate">{exp.filename}</span>
                <span>{parseServerDate(exp.created_at).toLocaleString()}</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function RunnerAdminPanel() {
  const { data: overview, isLoading } = useRunnerOverview();
  const deleteLogs = useDeleteRunnerLogs();
  const deleteUserLogs = useDeleteUserRunnerLogs();
  const purgeSandboxes = usePurgeSandboxes();
  const [confirmDeleteAll, setConfirmDeleteAll] = useState(false);
  const [logDays, setLogDays] = useState(7);
  const [purgeHours, setPurgeHours] = useState(6);

  if (isLoading) return <p className="text-sm text-thanos-text-dim">Loading…</p>;
  if (!overview) return null;

  const { counts, totals, storage, per_user, top_scripts_30d } = overview;
  const successRate = totals.total_runs > 0 ? ((totals.success_count / totals.total_runs) * 100).toFixed(1) : "—";

  async function handleDeleteLogs(days: number) {
    if (days === 0) {
      setConfirmDeleteAll(true);
      return;
    }
    try {
      const res = await deleteLogs.mutateAsync(days);
      toast.success(`Deleted ${res.rows_deleted} log rows (${formatBytes(res.bytes_freed)} freed)`);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete logs"));
    }
  }

  async function handleConfirmDeleteAll() {
    try {
      const res = await deleteLogs.mutateAsync(0);
      toast.success(`Deleted ALL ${res.rows_deleted} runner log rows (${formatBytes(res.bytes_freed)} freed)`);
      setConfirmDeleteAll(false);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete logs"));
    }
  }

  async function handleDeleteUserLogs(userId: number, username: string) {
    if (!window.confirm(`Delete all runner logs for ${username}?`)) return;
    try {
      const res = await deleteUserLogs.mutateAsync(userId);
      toast.success(`Deleted ${res.rows_deleted} log rows for ${username}`);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete user logs"));
    }
  }

  async function handlePurgeSandboxes() {
    if (!window.confirm(`Purge sandboxes older than ${purgeHours} hours?`)) return;
    try {
      const res = await purgeSandboxes.mutateAsync(purgeHours);
      toast.success(`Removed ${res.sandboxes_removed} sandbox(es)`);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to purge sandboxes"));
    }
  }

  const sortedUsers = [...per_user].sort((a, b) => b.runs_30d - a.runs_30d);

  return (
    <div className="space-y-5">
      {/* Totals */}
      <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
        <div>
          <dt className="text-xs text-thanos-text-dim">Total runs</dt>
          <dd className="text-thanos-text">{totals.total_runs}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Last 24h / 7d / 30d</dt>
          <dd className="text-thanos-text">{totals.runs_24h} / {totals.runs_7d} / {totals.runs_30d}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Success rate</dt>
          <dd className="text-thanos-text">{successRate}%</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Avg duration</dt>
          <dd className="text-thanos-text">{totals.avg_duration_s.toFixed(1)}s</dd>
        </div>
      </dl>

      {/* Counts */}
      <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
        <div>
          <dt className="text-xs text-thanos-text-dim">Repos</dt>
          <dd className="text-thanos-text">{counts.repos}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Scripts</dt>
          <dd className="text-thanos-text">{counts.scripts}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Active schedules</dt>
          <dd className="text-thanos-text">{counts.enabled_schedules}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Secrets</dt>
          <dd className="text-thanos-text">{counts.secrets}</dd>
        </div>
      </dl>

      {/* Storage */}
      <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
        <div>
          <dt className="text-xs text-thanos-text-dim">Runner log storage</dt>
          <dd className="text-thanos-text">{formatBytes(storage.runner_output_bytes)}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Built-in log storage</dt>
          <dd className="text-thanos-text">{formatBytes(storage.builtin_output_bytes)}</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Active sandboxes</dt>
          <dd className="text-thanos-text">{storage.sandbox_count} ({formatBytes(storage.sandbox_bytes)})</dd>
        </div>
        <div>
          <dt className="text-xs text-thanos-text-dim">Log retention</dt>
          <dd className="text-thanos-text">{storage.repo_run_log_retention_days} days</dd>
        </div>
      </dl>

      {/* Per-user table */}
      {sortedUsers.length > 0 && (
        <div>
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">Per-user (30d runs)</h3>
          <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
            {sortedUsers.map((u, i) => (
              <div key={u.user_id ?? `unknown-${i}`} className="flex items-center justify-between gap-3 px-4 py-2 text-sm">
                <div className="min-w-0">
                  <p className="truncate font-medium text-thanos-text">{u.username || (u.user_id ? `user #${u.user_id}` : "unknown")}</p>
                  <p className="text-xs text-thanos-text-dim">
                    {u.runs_30d} runs (30d) · {u.failure_count} failures · {u.total_duration_s.toFixed(1)}s total · {formatBytes(u.output_bytes)}
                    {u.last_run_at && (
                      <>
                        {" · last "}
                        <RelativeTime iso={u.last_run_at} />
                      </>
                    )}
                  </p>
                </div>
                {u.user_id !== null && (
                  <button
                    onClick={() => void handleDeleteUserLogs(u.user_id!, u.username || `user #${u.user_id}`)}
                    disabled={deleteUserLogs.isPending}
                    className="thanos-btn thanos-btn-sm thanos-btn-danger shrink-0"
                  >
                    Clear logs
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Top scripts */}
      {top_scripts_30d.length > 0 && (
        <div>
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">Top scripts (30d)</h3>
          <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
            {top_scripts_30d.map((s) => (
              <div key={s.repo_script_id} className="flex items-center justify-between px-4 py-2 text-sm">
                <span className="text-thanos-text">{s.script_name} <span className="text-thanos-text-dim">({s.repo_name})</span></span>
                <span className="text-xs text-thanos-text-dim">{s.run_count_30d} runs</span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Log cleanup */}
      <div className="space-y-3">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">Log cleanup</h3>
        <div className="flex flex-wrap items-end gap-3">
          <label className="text-xs text-thanos-text-dim">
            Older than (days)
            <input
              type="number"
              value={logDays}
              onChange={(e) => setLogDays(Number(e.target.value))}
              min={0}
              className="thanos-input mt-1 w-24"
            />
          </label>
          <button
            onClick={() => void handleDeleteLogs(logDays)}
            disabled={deleteLogs.isPending}
            className="thanos-btn thanos-btn-sm thanos-btn-danger"
          >
            {deleteLogs.isPending ? "Deleting…" : `Delete logs >${logDays}d`}
          </button>
          <button
            onClick={() => void handleDeleteLogs(0)}
            disabled={deleteLogs.isPending}
            className="thanos-btn thanos-btn-sm thanos-btn-danger"
          >
            Delete ALL logs
          </button>
        </div>

        {confirmDeleteAll && (
          <div className="rounded border border-thanos-red/50 bg-thanos-red/10 p-3 text-sm">
            <p className="text-thanos-text">
              This will delete <strong>every</strong> runner log entry. This cannot be undone.
            </p>
            <div className="mt-3 flex gap-2">
              <button
                onClick={() => void handleConfirmDeleteAll()}
                disabled={deleteLogs.isPending}
                className="thanos-btn thanos-btn-danger thanos-btn-sm"
              >
                {deleteLogs.isPending ? "Deleting…" : "Yes, delete all runner logs"}
              </button>
              <button onClick={() => setConfirmDeleteAll(false)} className="thanos-btn thanos-btn-sm">
                Cancel
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Sandbox purge */}
      <div className="space-y-3">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">Sandbox cleanup</h3>
        <div className="flex flex-wrap items-end gap-3">
          <label className="text-xs text-thanos-text-dim">
            Older than (hours)
            <input
              type="number"
              value={purgeHours}
              onChange={(e) => setPurgeHours(Number(e.target.value))}
              min={0}
              className="thanos-input mt-1 w-24"
            />
          </label>
          <button
            onClick={() => void handlePurgeSandboxes()}
            disabled={purgeSandboxes.isPending}
            className="thanos-btn thanos-btn-sm"
          >
            {purgeSandboxes.isPending ? "Purging…" : "Purge old sandboxes"}
          </button>
        </div>
      </div>
    </div>
  );
}

export default function Admin() {
  const userManagement = useFeature("user_management");
  const auditLog = useFeature("audit_log");
  const isLocal = useIsLocalMode();

  return (
    <div className="mx-auto max-w-3xl space-y-6 px-8 py-8">
      <header>
        <h1 className="text-2xl font-semibold text-thanos-text">Admin</h1>
        <p className="text-sm text-thanos-text-dim">
          Site-wide controls only visible to admins - data protection tools plus a shortcut to everything else you
          manage.
        </p>
      </header>

      <SectionCard
        title="Backup & restore"
        description="Snapshots capture the entire database (tasks, teams, users, scripts, audit log - everything) as one file. Restoring always takes one more safety snapshot of the current state first, so a restore can itself always be undone."
      >
        <BackupRestorePanel />
      </SectionCard>

      <SectionCard
        title="Off-site backup (GCS bucket)"
        description={
          isLocal
            ? "Ships a full copy of your data to a Google Cloud Storage bucket on a schedule, and pulls it back — this is also how you carry your data between this machine and any other Thanos copy (local or server)."
            : "Local snapshots die with the server. This ships a full copy of everything - database plus recoverable exports - to a Google Cloud Storage bucket on a schedule, and pulls it back. Recovering onto a brand new machine is: clone the repo, start it, log in, then Restore latest from bucket."
        }
      >
        <CloudBackupPanel />
      </SectionCard>

      <SectionCard title="Diagnostics" description="Storage usage and a full database health check.">
        <DiagnosticsPanel />
      </SectionCard>

      <SectionCard
        title="Runner"
        description="Runner script execution stats, log storage, sandbox cleanup, and per-user breakdowns."
      >
        <RunnerAdminPanel />
      </SectionCard>

      {userManagement && (
        <SectionCard
          title="Data management"
          description="Per-team and per-user visibility into what's stored, plus the ability to export or safely clear just one team's calendar data or one user's notes/to-dos - always exported to a recoverable file first, never destroyed outright."
        >
          <DataManagementPanel />
        </SectionCard>
      )}

      <SectionCard title="Everything else" description="Full control lives on these existing pages - nothing here is admin-restricted.">
        <ul className="list-inside list-disc space-y-1 text-sm text-thanos-text-dim">
          {userManagement && (
            <li>
              <Link to="/users" className="text-thanos-arc hover:underline">
                Users &amp; Team Access
              </Link>{" "}
              - create/rename/deactivate/delete users, manage per-team editors
            </li>
          )}
          <li>
            <Link to="/runner" className="text-thanos-arc hover:underline">
              Runner
            </Link>{" "}
            - register/run/schedule automation scripts from Git repositories
          </li>
          <li>
            <Link to="/calendar/config" className="text-thanos-arc hover:underline">
              Calendar Config
            </Link>{" "}
            - environment tags and other calendar setup
          </li>
          {auditLog && (
            <li>
              <Link to="/audit" className="text-thanos-arc hover:underline">
                Audit Log
              </Link>{" "}
              - full history of every mutating action across the app
            </li>
          )}
        </ul>
      </SectionCard>
    </div>
  );
}
