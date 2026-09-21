import { useMemo } from "react";
import { Link } from "react-router-dom";
import { format } from "date-fns";
import clsx from "clsx";
import { useCalendar, useFreezeSyncStatus, useTeams } from "../api/hooks";
import { useSystemHistory, useSystemStatus } from "../api/systemHooks";
import { useTodoFolders, useTodoItems, useUpdateTodoItem } from "../api/todoHooks";
import EnvChip from "../components/EnvChip";
import toast from "react-hot-toast";
import { useAuthStore } from "../store/authStore";
import { parseServerDate } from "../utils/serverDate";
import { openTodayTodos } from "../utils/todoToday";
import { useFeature } from "../hooks/useDeploymentConfig";
import { useNow } from "../hooks/useNow";

function todayISO() {
  return format(new Date(), "yyyy-MM-dd");
}

function formatUptime(seconds: number): string {
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

function formatBackupAge(isoTimestamp: string, now: number): string {
  // Server timestamps are UTC but carry no zone marker - see
  // utils/serverDate. Parsing them raw made a fresh backup read as hours
  // old (or in the future) depending on the viewer's offset.
  //
  // `now` is passed in rather than read here so the label re-renders on
  // the shared clock tick; a dashboard left open would otherwise keep
  // reporting the backup age it had when the page first loaded.
  const ms = now - parseServerDate(isoTimestamp).getTime();
  const hours = Math.floor(ms / 3_600_000);
  if (hours < 1) return "< 1h ago";
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

export default function Dashboard() {
  const now = useNow();
  const today = todayISO();
  const { data: entries = [] } = useCalendar(
    format(new Date(Date.now() - 1 * 86400000), "yyyy-MM-dd"),
    format(new Date(Date.now() + 1 * 86400000), "yyyy-MM-dd")
  );
  const { data: teams = [] } = useTeams();
  const { role } = useAuthStore();
  const { data: folders = [] } = useTodoFolders("active");
  const { data: items = [] } = useTodoItems();
  const { data: status } = useSystemStatus();
  const { data: history = [] } = useSystemHistory();
  const { data: freezeSync } = useFreezeSyncStatus();
  const freezesEnabled = useFeature("freezes");
  const updateTodoItem = useUpdateTodoItem();

  // Which applications this dashboard speaks for.
  //
  // Everyone is auto-enrolled as a *viewer* of every team, so "teams I
  // belong to" is the same set for everybody and would leave this page
  // identical for all users. Editor access is the meaningful signal - it
  // marks the applications a person actually works on - and it is the same
  // rule Notes and Runner already use.
  //
  // Admins keep the full view on purpose: theirs is the one account that
  // needs to see across every application.
  const myTeamIds = useMemo(() => new Set(teams.filter((t) => t.can_edit).map((t) => t.id)), [teams]);
  const isAdmin = role === "admin";
  // A pure viewer owns no applications; scoping to an empty set would hand
  // them a permanently empty dashboard, which is worse than a broad one.
  const scoped = !isAdmin && myTeamIds.size > 0;

  const visibleEntries = useMemo(
    () => (scoped ? entries.filter((e) => e.team_id !== null && myTeamIds.has(e.team_id)) : entries),
    [entries, myTeamIds, scoped]
  );
  const dueTodayEntries = visibleEntries.filter((e) => e.date === today);

  const activeFolderIds = useMemo(() => new Set(folders.map((f) => f.id)), [folders]);
  // Bucket by calendar day via the shared helper rather than comparing the
  // raw string: a deadline carrying a time component ("2026-08-26T00:00:00")
  // is never string-equal to "2026-08-26", so it silently vanished from here
  // while still showing up in My Day.
  const dueTodayTodos = useMemo(
    () => openTodayTodos(items, today).filter((i) => activeFolderIds.has(i.folder_id)),
    [items, activeFolderIds, today]
  );
  const folderName = (id: number) => folders.find((f) => f.id === id)?.name ?? "—";

  const maxRequests = Math.max(1, ...history.map((h) => h.requests));

  async function toggleTodo(id: number, done: boolean) {
    try {
      await updateTodoItem.mutateAsync({ id, payload: { done: !done } });
    } catch {
      toast.error("Failed to update task");
    }
  }

  return (
    <div className="mx-auto max-w-6xl px-8 py-8">
      <header className="mb-8">
        <h1 className="text-2xl font-semibold text-thanos-text">Dashboard</h1>
        <p className="text-sm text-thanos-text-dim">
          {format(new Date(), "EEEE, MMMM d yyyy")} — system health and what's due today, at a glance.
        </p>
      </header>

      {/* Health strip */}
      <section className={clsx("mb-8 grid grid-cols-2 gap-4", freezesEnabled ? "md:grid-cols-5" : "md:grid-cols-4")}>
        <StatCard
          label="Backend"
          value={status?.status === "ok" ? "Healthy" : "Unknown"}
          tone={status?.status === "ok" ? "green" : "red"}
        />
        <StatCard label="Uptime" value={status ? formatUptime(status.uptime_seconds) : "—"} tone="arc" />
        <StatCard label="Memory" value={status ? `${status.memory_mb} MB` : "—"} tone="arc" />
        {freezesEnabled && (
          <StatCard
            label="Freeze Sync"
            value={freezeSync?.success ? "OK" : freezeSync ? "Stale" : "—"}
            tone={freezeSync?.success ? "green" : "gold"}
          />
        )}
        <StatCard
          label="DB Backup"
          value={status?.db_backup.latest_at ? formatBackupAge(status.db_backup.latest_at, now) : "Pending"}
          tone={status?.db_backup.latest_at ? "green" : "gold"}
        />
      </section>

      {/* Traffic sparkline */}
      <section className="thanos-card mb-8 p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-sm font-semibold text-thanos-text">Request traffic (last hour)</h2>
          <span className="text-[11px] text-thanos-text-dim">
            {history.reduce((sum, h) => sum + h.requests, 0)} requests · {history.reduce((sum, h) => sum + h.errors, 0)} errors
          </span>
        </div>
        {history.length === 0 ? (
          <p className="py-4 text-center text-sm text-thanos-text-dim">No traffic recorded yet this session.</p>
        ) : (
          <div className="flex h-24 items-end gap-1">
            {history.map((h) => (
              <div
                key={h.minute}
                className="group relative flex-1 rounded-t bg-thanos-arc/30 transition-colors hover:bg-thanos-arc/50"
                style={{ height: `${Math.max(4, (h.requests / maxRequests) * 100)}%` }}
                title={`${h.requests} requests, ${h.errors} errors`}
              >
                {h.errors > 0 && <div className="absolute inset-x-0 bottom-0 h-1 rounded-t bg-thanos-red" />}
              </div>
            ))}
          </div>
        )}
      </section>

      {/* Record counts */}
      {status && (
        <section className="mb-8 grid grid-cols-2 gap-3 md:grid-cols-4 lg:grid-cols-5">
          <CountCard label="Tasks" value={status.counts.tasks} to="/calendar" />
          <CountCard label="Release Trains" value={status.counts.recurring_trains} to="/recurring" />
          {freezesEnabled && <CountCard label="Freeze Windows" value={status.counts.freeze_windows} to="/freezes" />}
          <CountCard label="To-Do Folders" value={status.counts.todo_folders} to="/todo" />
          <CountCard label="To-Do Items" value={status.counts.todo_items} to="/todo" />
        </section>
      )}

      {/* Today, from Calendar */}
      <section className="mb-6">
        <h2 className="mb-2 flex items-center justify-between text-sm font-semibold uppercase tracking-wider text-thanos-text-dim">
          <span>
            Due today · Release Calendar
            {scoped && <span className="ml-2 normal-case text-[11px] font-normal">your applications</span>}
          </span>
          <Link to="/calendar" className="text-[11px] normal-case text-thanos-arc hover:underline">
            Open calendar →
          </Link>
        </h2>
        <div className="thanos-card divide-y divide-thanos-border">
          {dueTodayEntries.length === 0 ? (
            <p className="py-6 text-center text-sm text-thanos-text-dim">Nothing due today. Enjoy the calm.</p>
          ) : (
            dueTodayEntries.map((e) => (
              <div key={e.ref} className="flex items-center justify-between px-4 py-3">
                <div className="flex items-center gap-3">
                  <EnvChip env={e.environment} />
                  <div>
                    <div className={clsx("text-sm font-medium text-thanos-text", e.is_skipped && "line-through opacity-45")}>{e.title}</div>
                    <div className="text-xs text-thanos-text-dim">{e.app_name}</div>
                  </div>
                </div>
              </div>
            ))
          )}
        </div>
      </section>

      {/* Today, from To-Do List */}
      <section className="mb-6">
        <h2 className="mb-2 flex items-center justify-between text-sm font-semibold uppercase tracking-wider text-thanos-text-dim">
          <span>Due today · To-Do List</span>
          <Link to="/todo" className="text-[11px] normal-case text-thanos-arc hover:underline">
            Open to-do list →
          </Link>
        </h2>
        <div className="thanos-card divide-y divide-thanos-border">
          {dueTodayTodos.length === 0 ? (
            <p className="py-6 text-center text-sm text-thanos-text-dim">No to-do items due today.</p>
          ) : (
            dueTodayTodos.map((item) => (
              <label key={item.id} className="flex cursor-pointer items-center gap-3 px-4 py-3 hover:bg-thanos-panel-light">
                <input
                  type="checkbox"
                  checked={item.done}
                  onChange={() => toggleTodo(item.id, item.done)}
                  className="h-4 w-4 accent-thanos-arc"
                />
                <div>
                  <div className="text-sm font-medium text-thanos-text">{item.title}</div>
                  <div className="text-xs text-thanos-text-dim">{folderName(item.folder_id)}</div>
                </div>
              </label>
            ))
          )}
        </div>
      </section>
    </div>
  );
}

function StatCard({ label, value, tone }: { label: string; value: string; tone: "red" | "arc" | "gold" | "green" }) {
  const toneMap = {
    red: "text-thanos-red border-thanos-red/30",
    arc: "text-thanos-arc border-thanos-arc/30",
    gold: "text-thanos-gold border-thanos-gold/30",
    green: "text-thanos-green border-thanos-green/30",
  } as const;
  return (
    <div className={clsx("thanos-card border p-5", toneMap[tone])}>
      <div className="truncate text-xl font-bold">{value}</div>
      <div className="text-xs uppercase tracking-wider text-thanos-text-dim">{label}</div>
    </div>
  );
}

function CountCard({ label, value, to }: { label: string; value: number; to: string }) {
  return (
    <Link to={to} className="thanos-card p-4 transition-colors hover:border-thanos-arc/50">
      <div className="text-2xl font-bold text-thanos-text">{value}</div>
      <div className="text-[11px] uppercase tracking-wider text-thanos-text-dim">{label}</div>
    </Link>
  );
}
