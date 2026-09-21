import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import FullCalendar from "@fullcalendar/react";
import dayGridPlugin from "@fullcalendar/daygrid";
import timeGridPlugin from "@fullcalendar/timegrid";
import listPlugin from "@fullcalendar/list";
import interactionPlugin, { type DateClickArg } from "@fullcalendar/interaction";
import type { DayCellContentArg, EventClickArg, EventContentArg, EventDropArg, EventMountArg } from "@fullcalendar/core";
import { format } from "date-fns";
import { fromZonedTime } from "date-fns-tz";
import toast from "react-hot-toast";
import clsx from "clsx";
import {
  useCalendar,
  useClearOverride,
  useCreateTask,
  useDeleteTask,
  useEnvironmentTags,
  useFreezes,
  useReorderCalendarDay,
  useSetOverride,
  useTeams,
  useUpdateTask,
} from "../api/hooks";
import { useRepoScripts } from "../api/gitHooks";
import type { CalendarEntry, EnvironmentTag, FreezeWindow } from "../types";
import type { RepoScriptOut } from "../types/git";
import EnvChip from "../components/EnvChip";
import ModalShell from "../components/ModalShell";
import FreezeChip from "../components/FreezeChip";
import ScriptRunPanel from "../components/ScriptRunPanel";
import { environmentEventStyle, mergeEnvironmentTags, orderedEnvironmentOptions, resolveEnvironmentTag } from "../utils/environmentTags";
import { getErrorMessage } from "../utils/errorMessage";
import { buildFreezeDayMap, freezesOnDay } from "../utils/freezeDays";
import { formatTz, resolveZone, useTimezoneStore } from "../store/timezoneStore";
import { useTeamStore } from "../store/teamStore";
import { useUiPreferencesStore } from "../store/uiPreferencesStore";
import { useFeature, useUiConfig } from "../hooks/useDeploymentConfig";

const DEFAULT_APP = "General";
const DEFAULT_RELEASE = "Adhoc";

export default function CalendarPage() {
  const calRef = useRef<FullCalendar | null>(null);
  const calendarContainerRef = useRef<HTMLDivElement | null>(null);
  // Only the *initial* fetch window - FullCalendar replaces it via datesSet
  // as soon as it settles on a view, so the lazy initialiser reading the
  // fallback config during the very first render is harmless.
  const uiConfig = useUiConfig();
  const [range, setRange] = useState(() => ({
    start: format(new Date(Date.now() - uiConfig.calendar_days_back * 86400000), "yyyy-MM-dd"),
    end: format(new Date(Date.now() + uiConfig.calendar_days_ahead * 86400000), "yyyy-MM-dd"),
  }));
  const [hiddenEnvs, setHiddenEnvs] = useState<Set<string>>(new Set());
  const [hideFreezes, setHideFreezes] = useState(false);
  const [selected, setSelected] = useState<CalendarEntry | null>(null);
  const [creatingDate, setCreatingDate] = useState<string | null>(null);
  const [freezeDetailDate, setFreezeDetailDate] = useState<string | null>(null);
  const { tz, zones } = useTimezoneStore();
  const calendarDefaultView = useUiPreferencesStore((s) => s.calendarDefaultView);
  const zone = resolveZone(zones, tz).zone;
  const { selectedTeamId } = useTeamStore();
  const teamsEnabled = useFeature("teams");
  const freezesEnabled = useFeature("freezes");

  // Team selection itself lives in the global TeamSwitcher (top bar, visible
  // on every page) - this page just reads whatever's currently selected.
  // In local mode there are no teams, so we pass null and the backend
  // returns all entries unfiltered.
  const { data: teams = [] } = useTeams();
  const selectedTeam = useMemo(() => teams.find((t) => t.id === selectedTeamId) ?? null, [teams, selectedTeamId]);
  const canEdit = teamsEnabled ? !!selectedTeam?.can_edit : true;

  const { data: entries = [] } = useCalendar(range.start, range.end, teamsEnabled ? selectedTeamId : undefined);
  const { data: environmentTags = [] } = useEnvironmentTags();
  const { data: freezes = [] } = useFreezes(
    fromZonedTime(`${range.start}T00:00:00`, zone).toISOString(),
    fromZonedTime(`${range.end}T00:00:00`, zone).toISOString()
  );
  const { data: scripts = [] } = useRepoScripts();
  const updateTask = useUpdateTask();
  const setOverride = useSetOverride();

  const environmentOptions = useMemo(
    () => mergeEnvironmentTags(environmentTags, entries.map((entry) => entry.environment)),
    [environmentTags, entries]
  );

  const events = useMemo(() => {
    return entries
      .filter((entry) => !hiddenEnvs.has(entry.environment))
      .map((entry) => {
        const tag = resolveEnvironmentTag(entry.environment, environmentTags);
        return {
          id: entry.ref,
          title: entry.title,
          date: entry.date,
          allDay: true,
          className: "task-event",
          editable: canEdit,
          backgroundColor: environmentEventStyle(tag.color).backgroundColor,
          borderColor: environmentEventStyle(tag.color).borderColor,
          textColor: environmentEventStyle(tag.color).color,
          extendedProps: { entry },
        };
      });
  }, [entries, hiddenEnvs, environmentTags, canEdit]);

  const freezeDayMap = useMemo(() => buildFreezeDayMap(freezes, zone), [freezes, zone]);

  function freezesOnDate(dateStr: string): FreezeWindow[] {
    return freezesOnDay(freezes, dateStr, zone);
  }

  function toggleEnv(env: string) {
    setHiddenEnvs((prev) => {
      const next = new Set(prev);
      if (next.has(env)) next.delete(env);
      else next.add(env);
      return next;
    });
  }

  function dayCellClassNames(): string[] {
    return [];
  }

  function dayCellContent(arg: DayCellContentArg) {
    const dayKey = utcDateKey(arg.date);
    const envs = hideFreezes ? undefined : freezeDayMap.get(dayKey);
    return (
      <div className="flex w-full items-center justify-between gap-1">
        <span>{arg.dayNumberText}</span>
        {envs && envs.size > 0 && (
          <span className="flex gap-0.5 pr-0.5">
            {envs.has("prod") && (
              <button
                type="button"
                className="freeze-day-btn freeze-day-prod"
                onClick={(e) => {
                  e.stopPropagation();
                  e.nativeEvent.stopImmediatePropagation();
                  setFreezeDetailDate(dayKey);
                }}
              >
                PRD
              </button>
            )}
            {envs.has("cert") && (
              <button
                type="button"
                className="freeze-day-btn freeze-day-cert"
                onClick={(e) => {
                  e.stopPropagation();
                  e.nativeEvent.stopImmediatePropagation();
                  setFreezeDetailDate(dayKey);
                }}
              >
                CRT
              </button>
            )}
          </span>
        )}
      </div>
    );
  }

  function eventDidMount(arg: EventMountArg) {
    if (arg.event.display === "background") return;
    const entry: CalendarEntry | undefined = arg.event.extendedProps.entry;
    if (!entry) return;
    const lines = [entry.title, entry.app_name && `App: ${entry.app_name}`, entry.owner && `Owner: ${entry.owner}`, entry.cr_number && `CR: ${entry.cr_number}`, entry.is_skipped && "Skipped"].filter(Boolean);
    arg.el.setAttribute("title", lines.join("\n"));
    if (entry.is_skipped) {
      arg.el.style.opacity = "0.45";
      arg.el.style.filter = "grayscale(70%)";
    }
  }

  async function onEventDrop(info: EventDropArg) {
    if (!canEdit) {
      info.revert();
      return;
    }
    const entry: CalendarEntry = info.event.extendedProps.entry;
    // Use utcDateKey (UTC getters), matching how the rest of this file reads
    // FullCalendar's Date objects under a named timeZone - a plain date-fns
    // `format()` uses local getters, which is only correct when the
    // browser's local timezone happens to match the selected app timezone,
    // and would otherwise silently reschedule to the wrong day.
    const newDate = utcDateKey(info.event.start!);
    try {
      if (entry.kind === "oneoff") {
        await updateTask.mutateAsync({ id: Number(entry.ref), payload: { due_date: newDate } });
      } else {
        const [recurringKey, slotDate] = entry.ref.split("@");
        await setOverride.mutateAsync({ key: recurringKey, payload: { occurrence_date: slotDate, override_date: newDate } });
      }
      toast.success(`Rescheduled "${entry.title}" to ${newDate}`);
    } catch {
      toast.error("Failed to reschedule");
      info.revert();
    }
  }

  function onEventClick(info: EventClickArg) {
    if (info.event.display === "background") return;
    setSelected(info.event.extendedProps.entry);
  }

  function onDateClick(info: DateClickArg) {
    if (!canEdit) return;
    const target = info.jsEvent?.target as HTMLElement | null;
    if (target?.closest(".freeze-day-btn")) return;
    setCreatingDate(info.dateStr);
  }

  const selectedEntry = useMemo(() => {
    if (!selected) return null;
    return entries.find((entry) => entry.ref === selected.ref) ?? selected;
  }, [entries, selected]);

  const sameDayTasks = useMemo(() => {
    if (!selectedEntry) return [];
    // Both kinds, because a release train can now be ordered against the
    // one-off tasks it shares a day with. Scoped to one team to match the
    // backend: `position` orders the cards inside one team's day cell, and
    // renumbering across teams would let one person's drag rewrite another
    // team's calendar. `entries` already arrives in display order, so
    // filtering preserves it.
    return entries.filter(
      (entry) => entry.date === selectedEntry.date && entry.team_id === selectedEntry.team_id
    );
  }, [entries, selectedEntry]);

  // FullCalendar computes its column widths from the container's box size at
  // mount/render time. When the app's left nav sidebar is pinned/unpinned the
  // calendar's own container resizes (its width changes), but FullCalendar has
  // no way to know that on its own - this left stale column widths behind,
  // which visually manifested as the Saturday column collapsing or an extra
  // sliver of empty space appearing after it. A ResizeObserver on the
  // calendar's wrapper explicitly tells FullCalendar to recompute its layout
  // (`updateSize()`) any time the container's actual size changes, regardless
  // of what caused it (nav pin/unpin, browser window resize, etc).
  useEffect(() => {
    const node = calendarContainerRef.current;
    if (!node) return;
    const observer = new ResizeObserver(() => {
      calRef.current?.getApi().updateSize();
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  return (
    <div className="flex min-h-full flex-col gap-4 px-6 py-4">
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="mb-3 flex flex-wrap items-center justify-end gap-3">
          <div className="flex flex-wrap items-center gap-2">
            {environmentOptions.map((tag) => (
              <button key={tag.name} onClick={() => toggleEnv(tag.name)} className={clsx("transition-opacity", hiddenEnvs.has(tag.name) && "opacity-30")}>
                <EnvChip env={tag.name} color={tag.color} />
              </button>
            ))}
            <Link to="/calendar/config" className="thanos-btn thanos-btn-sm">
              ⚙ Config
            </Link>
            {/* The day-cell freeze badges disappear on their own when the
                feature is off (useFreezes is disabled, so the map is empty),
                but this legend toggle is static markup and has to be gated
                explicitly or it would sit there controlling nothing. */}
            {freezesEnabled && (
              <>
                <span className="mx-1 h-4 w-px bg-thanos-border" />
                <button onClick={() => setHideFreezes((v) => !v)} className={clsx("flex gap-1 transition-opacity", hideFreezes && "opacity-30")}>
                  <FreezeChip env="prod" />
                  <FreezeChip env="cert" />
                </button>
              </>
            )}
          </div>
        </header>

        <div className="thanos-card p-3" ref={calendarContainerRef}>
          <FullCalendar
            ref={calRef}
            plugins={[dayGridPlugin, timeGridPlugin, listPlugin, interactionPlugin]}
            initialView={calendarDefaultView}
            timeZone={zone}
            headerToolbar={{ left: "prev,next today", center: "title", right: "dayGridMonth,timeGridWeek,listMonth" }}
            height="auto"
            events={events}
            editable={canEdit}
            eventStartEditable={canEdit}
            selectable={canEdit}
            dateClick={onDateClick}
            eventDrop={onEventDrop}
            eventClick={onEventClick}
            eventContent={renderEvent}
            eventDidMount={eventDidMount}
            dayCellContent={dayCellContent}
            dayCellClassNames={dayCellClassNames}
            eventOrder={(leftArg, rightArg) => {
              const leftEvent = leftArg as { extendedProps: { entry?: CalendarEntry }; title: string };
              const rightEvent = rightArg as { extendedProps: { entry?: CalendarEntry }; title: string };
              const left = leftEvent.extendedProps.entry?.position ?? 9999;
              const right = rightEvent.extendedProps.entry?.position ?? 9999;
              return left - right || leftEvent.title.localeCompare(rightEvent.title);
            }}
            datesSet={(arg) =>
              setRange({
                start: utcDateKey(arg.start),
                end: utcDateKey(arg.end),
              })
            }
            dayMaxEvents={false}
          />
        </div>
      </div>

      {selectedEntry && (
        <EntryModal
          entry={selectedEntry}
          scripts={scripts}
          freezes={freezes}
          zone={zone}
          environmentTags={environmentOptions}
          sameDayTasks={sameDayTasks}
          canEdit={canEdit}
          onClose={() => setSelected(null)}
        />
      )}

      {creatingDate && (teamsEnabled ? selectedTeamId != null : true) && (
        <CreateTaskModal
          dueDate={creatingDate}
          scripts={scripts}
          environmentTags={environmentOptions}
          teamId={teamsEnabled ? selectedTeamId : null}
          onClose={() => setCreatingDate(null)}
        />
      )}

      {freezeDetailDate && (
        <FreezeDetailModal dateStr={freezeDetailDate} freezes={freezesOnDate(freezeDetailDate)} zone={zone} onClose={() => setFreezeDetailDate(null)} />
      )}
    </div>
  );
}

function renderEvent(arg: EventContentArg) {
  const entry: CalendarEntry = arg.event.extendedProps.entry;
  if (!entry) return null;
  return (
    <div className={clsx("flex w-full items-center gap-1 overflow-hidden px-1 text-[13px] font-medium", entry.is_skipped && "opacity-45 line-through")}>
      {entry.is_skipped && (
        <span title="Skipped" className="shrink-0 text-[11px] opacity-80">
          ⏭
        </span>
      )}
      {entry.rescheduled && (
        <span title="Rescheduled from its original cadence date" className="shrink-0 text-[11px] opacity-80">
          ↻
        </span>
      )}
      <span className="truncate">{entry.title}</span>
    </div>
  );
}

function utcDateKey(date: Date): string {
  const y = date.getUTCFullYear();
  const m = String(date.getUTCMonth() + 1).padStart(2, "0");
  const d = String(date.getUTCDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function overlappingFreezes(dateStr: string | null, freezes: FreezeWindow[], zone: string): FreezeWindow[] {
  return freezesOnDay(freezes, dateStr, zone);
}

function FreezeDetailModal({ dateStr, freezes, zone, onClose }: { dateStr: string; freezes: FreezeWindow[]; zone: string; onClose: () => void }) {
  return (
    <ModalShell onClose={onClose} label={`Freezes on ${dateStr}`}>
      <>
        <div className="mb-4 flex items-start justify-between">
          <h2 className="text-lg font-semibold text-thanos-text">Freezes on {dateStr}</h2>
          <button onClick={onClose} className="text-thanos-text-dim hover:text-thanos-text">
            ✕
          </button>
        </div>
        {freezes.length === 0 ? (
          <p className="text-sm text-thanos-text-dim">No active freeze windows on this day.</p>
        ) : (
          <ul className="space-y-3">
            {freezes.map((freeze) => (
              <li key={freeze.id} className="rounded-lg border border-thanos-border p-3">
                <div className="mb-1 flex items-center gap-2">
                  <FreezeChip env={freeze.environment} />
                  <span className="text-sm font-medium text-thanos-text">{freeze.name}</span>
                </div>
                <div className="text-xs text-thanos-text-dim">
                  {formatTz(freeze.start_at, zone)} → {formatTz(freeze.end_at, zone)}
                </div>
                <div className="mt-1 text-[10px] uppercase tracking-wide text-thanos-text-dim">Source: {freeze.source}</div>
              </li>
            ))}
          </ul>
        )}
      </>
    </ModalShell>
  );
}

function EntryModal({
  entry,
  scripts,
  freezes,
  zone,
  environmentTags,
  sameDayTasks,
  canEdit,
  onClose,
}: {
  entry: CalendarEntry;
  scripts: RepoScriptOut[];
  freezes: FreezeWindow[];
  zone: string;
  environmentTags: EnvironmentTag[];
  sameDayTasks: CalendarEntry[];
  canEdit: boolean;
  onClose: () => void;
}) {
  const script = scripts.find((item) => String(item.id) === entry.script_ref);
  const updateTask = useUpdateTask();
  const reorderDay = useReorderCalendarDay();
  const deleteTask = useDeleteTask();
  const setOverride = useSetOverride();
  const clearOverride = useClearOverride();

  const [form, setForm] = useState({
    title: entry.title,
    due_date: entry.date,
    environment: entry.environment,
    cr_number: entry.cr_number,
    notes: entry.notes,
  });

  useEffect(() => {
    setForm({
      title: entry.title,
      due_date: entry.date,
      environment: entry.environment,
      cr_number: entry.cr_number,
      notes: entry.notes,
    });
    // Deliberately keyed on entry.ref (a stable identity), not the whole
    // `entry` object - `entries` is refetched (and rebuilt as brand-new
    // object references) by many unrelated mutations elsewhere in the app
    // while this modal may still be open. Resetting on every such refetch
    // would silently discard whatever the user is mid-typing here.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entry.ref]);

  const conflicts = overlappingFreezes(form.due_date, freezes, zone);
  const isOneoff = entry.kind === "oneoff";
  const [recurringKey, occurrenceDate] = entry.ref.split("@");
  const envOptions = orderedEnvironmentOptions(environmentTags, form.environment);
  const currentDayIndex = sameDayTasks.findIndex((task) => task.ref === entry.ref);

  async function save() {
    if (!canEdit) return;
    try {
      if (isOneoff) {
        await updateTask.mutateAsync({
          id: Number(entry.ref),
          payload: {
            title: form.title,
            due_date: form.due_date,
            environment: form.environment,
            cr_number: form.cr_number,
            notes: form.notes,
          },
        });
      } else {
        const payload: { occurrence_date: string; title?: string; notes?: string; cr_number?: string; override_date?: string } = {
          occurrence_date: occurrenceDate,
          title: form.title,
          notes: form.notes,
          cr_number: form.cr_number,
        };
        if (form.due_date !== entry.date) payload.override_date = form.due_date;
        await setOverride.mutateAsync({
          key: recurringKey,
          payload,
        });
      }
      toast.success("Saved");
      onClose();
    } catch {
      toast.error("Failed to save");
    }
  }

  async function moveWithinDay(direction: -1 | 1) {
    if (!canEdit || currentDayIndex < 0) return;
    const targetIndex = currentDayIndex + direction;
    if (targetIndex < 0 || targetIndex >= sameDayTasks.length) return;
    const reordered = [...sameDayTasks];
    const [moved] = reordered.splice(currentDayIndex, 1);
    reordered.splice(targetIndex, 0, moved);
    try {
      await reorderDay.mutateAsync({ date: entry.date, refs: reordered.map((item) => item.ref) });
      toast.success("Order updated");
    } catch {
      toast.error("Failed to reorder");
    }
  }

  async function remove() {
    if (!canEdit || !isOneoff) return;
    if (!window.confirm(`Delete "${entry.title}"?`)) return;
    try {
      await deleteTask.mutateAsync(Number(entry.ref));
      toast.success("Deleted");
      onClose();
    } catch {
      toast.error("Failed to delete");
    }
  }

  async function toggleSkip() {
    if (!canEdit || !isOneoff) return;
    try {
      await updateTask.mutateAsync({ id: Number(entry.ref), payload: { is_skipped: !entry.is_skipped } });
      toast.success(entry.is_skipped ? "Task un-skipped" : "Task skipped");
      onClose();
    } catch {
      toast.error("Failed to update skip state");
    }
  }

  async function skipOccurrence() {
    if (!canEdit) return;
    const next = !entry.is_skipped;
    try {
      await setOverride.mutateAsync({ key: recurringKey, payload: { occurrence_date: occurrenceDate, skipped: next } });
      toast.success(next ? "Occurrence skipped" : "Occurrence un-skipped");
      onClose();
    } catch {
      toast.error("Failed to update skip state");
    }
  }

  async function revertOccurrence() {
    if (!canEdit) return;
    if (!window.confirm("Revert this occurrence to the release train's defaults? Any custom title, date, notes, or CR will be cleared.")) return;
    try {
      await clearOverride.mutateAsync({ key: recurringKey, occurrenceDate });
      toast.success("Reverted to default");
      onClose();
    } catch {
      toast.error("Failed to revert");
    }
  }

  return (
    <ModalShell onClose={onClose} label="Task details" panelClassName="thanos-card w-full max-w-lg p-6">
      <>
        <div className="mb-4 flex items-start justify-between">
          <div className="min-w-0 flex-1">
            <input className="thanos-input text-lg font-semibold" value={form.title} disabled={!canEdit} onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))} />
            <div className="mt-1 flex items-center gap-2">
              <EnvChip env={form.environment} color={resolveEnvironmentTag(form.environment, environmentTags).color} />
              <span className="text-xs text-thanos-text-dim">{entry.app_name}</span>
              <span className="rounded bg-thanos-panel-light px-1.5 py-0.5 text-[10px] uppercase text-thanos-text-dim">{entry.kind}</span>
              {entry.is_skipped && (
                <span className="rounded bg-thanos-panel-light px-1.5 py-0.5 text-[10px] uppercase text-thanos-text-dim">skipped</span>
              )}
            </div>
          </div>
          <button onClick={onClose} className="ml-3 shrink-0 text-thanos-text-dim hover:text-thanos-text">
            ✕
          </button>
        </div>

        {conflicts.length > 0 && (
          <div className="mb-4 rounded-lg border border-thanos-freeze-prod/40 bg-thanos-freeze-prod/10 p-3">
            <div className="mb-1 text-xs font-semibold text-thanos-freeze-prod">⚠️ Overlaps active freeze window(s)</div>
            <ul className="space-y-1 text-[11px] text-thanos-text-dim">
              {conflicts.map((freeze) => (
                <li key={freeze.id} className="flex items-center gap-1.5">
                  <FreezeChip env={freeze.environment} />
                  <span className="truncate">{freeze.name}</span>
                </li>
              ))}
            </ul>
          </div>
        )}

        <div className="mb-4 grid grid-cols-2 gap-3 text-sm">
          {isOneoff ? (
            <>
              <label className="col-span-1 flex flex-col gap-1">
                <span className="text-xs text-thanos-text-dim">Due date</span>
                <input type="date" className="thanos-input" value={form.due_date} disabled={!canEdit} onChange={(e) => setForm((f) => ({ ...f, due_date: e.target.value }))} />
              </label>
              <label className="col-span-1 flex flex-col gap-1">
                <span className="text-xs text-thanos-text-dim">Environment</span>
                <select className="thanos-input" value={form.environment} disabled={!canEdit} onChange={(e) => setForm((f) => ({ ...f, environment: e.target.value }))}>
                  {envOptions.map((tag) => (
                    <option key={tag.name} value={tag.name}>
                      {tag.name}
                    </option>
                  ))}
                </select>
              </label>
            </>
          ) : (
            <label className="col-span-2 flex flex-col gap-1">
              <span className="text-xs text-thanos-text-dim">
                Occurrence date
                {entry.rescheduled && <span className="ml-2 text-thanos-gold">rescheduled from cadence</span>}
              </span>
              <input type="date" className="thanos-input" value={form.due_date} disabled={!canEdit} onChange={(e) => setForm((f) => ({ ...f, due_date: e.target.value }))} />
            </label>
          )}
          <label className={clsx("flex flex-col gap-1", isOneoff ? "col-span-1" : "col-span-2")}>
            <span className="text-xs text-thanos-text-dim">CR number</span>
            <input className="thanos-input" value={form.cr_number} disabled={!canEdit} onChange={(e) => setForm((f) => ({ ...f, cr_number: e.target.value }))} />
          </label>
          <label className="col-span-2 flex flex-col gap-1">
            <span className="text-xs text-thanos-text-dim">Notes</span>
            <textarea className="thanos-input" rows={2} value={form.notes} disabled={!canEdit} onChange={(e) => setForm((f) => ({ ...f, notes: e.target.value }))} />
          </label>
        </div>

        {sameDayTasks.length > 1 && (
          <div className="mb-4 rounded-lg border border-thanos-border bg-thanos-panel-light/40 p-3">
            <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">Order within {entry.date}</div>
            <div className="flex items-center justify-between gap-3 text-xs text-thanos-text-dim">
              <span>
                Position {currentDayIndex + 1} of {sameDayTasks.length}
              </span>
              <div className="flex gap-2">
                <button type="button" disabled={!canEdit || currentDayIndex <= 0 || reorderDay.isPending} onClick={() => void moveWithinDay(-1)} className="thanos-btn thanos-btn-sm">
                  ↑ Earlier
                </button>
                <button
                  type="button"
                  disabled={!canEdit || currentDayIndex < 0 || currentDayIndex >= sameDayTasks.length - 1 || reorderDay.isPending}
                  onClick={() => void moveWithinDay(1)}
                  className="thanos-btn thanos-btn-sm"
                >
                  ↓ Later
                </button>
              </div>
            </div>
          </div>
        )}

        <div className="mb-4 flex items-center gap-2">
          <button onClick={save} disabled={!canEdit} className="thanos-btn thanos-btn-primary">
            Save
          </button>
          <button onClick={onClose} className="thanos-btn">
            Cancel
          </button>
          {isOneoff ? (
            <>
              <button onClick={toggleSkip} disabled={!canEdit} className="thanos-btn ml-auto">
                {entry.is_skipped ? "Un-skip task" : "Skip task"}
              </button>
              <button onClick={remove} disabled={!canEdit} className="thanos-btn thanos-btn-danger">
                Delete
              </button>
            </>
          ) : (
            <button onClick={skipOccurrence} disabled={!canEdit} className="thanos-btn ml-auto">
              {entry.is_skipped ? "Un-skip occurrence" : "Skip this occurrence"}
            </button>
          )}
        </div>

        {!isOneoff && (
          <div className="mb-4">
            <button onClick={revertOccurrence} disabled={!canEdit} className="thanos-btn thanos-btn-sm">
              Revert to release train default
            </button>
          </div>
        )}

        {script && <ScriptRunPanel script={script} taskRef={entry.ref} />}
      </>
    </ModalShell>
  );
}

function CreateTaskModal({
  dueDate,
  scripts,
  environmentTags,
  teamId,
  onClose,
}: {
  dueDate: string;
  scripts: RepoScriptOut[];
  environmentTags: EnvironmentTag[];
  teamId: number | null;
  onClose: () => void;
}) {
  const createTask = useCreateTask();
  const [form, setForm] = useState({
    title: "",
    cr_number: "",
    due_date: dueDate,
    script_ref: "",
    environment: environmentTags[0]?.name ?? "prod",
    notes: "",
  });

  async function submit() {
    if (!form.title.trim()) {
      toast.error("Title is required");
      return;
    }
    try {
      await createTask.mutateAsync({
        team_id: teamId,
        app_name: DEFAULT_APP,
        release_name: DEFAULT_RELEASE,
        title: form.title.trim(),
        cr_number: form.cr_number,
        due_date: form.due_date,
        environment: form.environment,
        script_ref: form.script_ref,
        notes: form.notes,
      });
      toast.success("Task created");
      onClose();
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to create task"));
    }
  }

  return (
    <ModalShell onClose={onClose} label="New task">
      <>
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-lg font-semibold text-thanos-text">New task</h2>
          <button onClick={onClose} className="text-thanos-text-dim hover:text-thanos-text">
            ✕
          </button>
        </div>
        <div className="space-y-3 text-sm">
          <label className="block text-xs text-thanos-text-dim">
            Title
            <input className="thanos-input mt-1" placeholder="Title" autoFocus value={form.title} onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))} />
          </label>
          <label className="block text-xs text-thanos-text-dim">
            CR number
            <input className="thanos-input mt-1" placeholder="CR number" value={form.cr_number} onChange={(e) => setForm((f) => ({ ...f, cr_number: e.target.value }))} />
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Date
            <input type="date" className="thanos-input mt-1" value={form.due_date} onChange={(e) => setForm((f) => ({ ...f, due_date: e.target.value }))} />
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Environment tag
            <select
              className="thanos-input mt-1"
              value={form.environment}
              onChange={(e) => setForm((f) => ({ ...f, environment: e.target.value }))}
            >
              {environmentTags.map((tag) => (
                <option key={tag.name} value={tag.name}>
                  {tag.name}
                </option>
              ))}
            </select>
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Notes (optional)
            <textarea
              className="thanos-input mt-1 min-h-[70px] resize-y"
              placeholder="Notes"
              value={form.notes}
              onChange={(e) => setForm((f) => ({ ...f, notes: e.target.value }))}
            />
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Attach script (optional)
            <select className="thanos-input mt-1" value={form.script_ref} onChange={(e) => setForm((f) => ({ ...f, script_ref: e.target.value }))}>
              <option value="">— none —</option>
              {scripts.map((script) => (
                <option key={script.id} value={String(script.id)}>
                  {script.name} ({script.repo_name})
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <button onClick={onClose} className="thanos-btn">
            Cancel
          </button>
          <button onClick={submit} className="thanos-btn thanos-btn-primary">
            Create
          </button>
        </div>
      </>
    </ModalShell>
  );
}
