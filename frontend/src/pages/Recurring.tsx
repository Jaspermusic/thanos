import { useMemo, useState } from "react";
import { format } from "date-fns";
import clsx from "clsx";
import toast from "react-hot-toast";
import {
  useAddRule,
  useClearOverride,
  useCreateRecurring,
  useDeleteRecurring,
  useDeleteRule,
  useEnvironmentTags,
  useOccurrences,
  useRecurringTasks,
  useSetOverride,
  useTeams,
  useUpdateRecurring,
} from "../api/hooks";
import EnvChip from "../components/EnvChip";
import { orderedEnvironmentOptions, resolveEnvironmentTag } from "../utils/environmentTags";
import type { RecurringTask } from "../types";
import { useTeamStore } from "../store/teamStore";
import { hasRole, useAuthStore } from "../store/authStore";
import { useFeature } from "../hooks/useDeploymentConfig";

export default function Recurring() {
  // Team selection itself lives in the global TeamSwitcher (top bar,
  // visible on every page) - this page just reads whatever's selected.
  const { selectedTeamId } = useTeamStore();
  const teamsEnabled = useFeature("teams");
  const { data: teams = [] } = useTeams();
  const selectedTeam = useMemo(() => teams.find((t) => t.id === selectedTeamId) ?? null, [teams, selectedTeamId]);
  const canEdit = teamsEnabled ? !!selectedTeam?.can_edit : true;

  const { data: trains = [], isLoading } = useRecurringTasks(teamsEnabled ? selectedTeamId : undefined);
  const { data: environmentTags = [] } = useEnvironmentTags();
  const [showForm, setShowForm] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);

  return (
    <div className="mx-auto max-w-6xl px-8 py-8">
      <header className="mb-6 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-thanos-text">Release Trains</h1>
          <p className="text-sm text-thanos-text-dim">
            Recurring release cycles with server-derived keys, sequential numbering, and per-occurrence overrides from the calendar.
          </p>
        </div>
        {canEdit && (
          <button onClick={() => setShowForm((s) => !s)} className="thanos-btn thanos-btn-primary">
            {showForm ? "Cancel" : "+ New Train"}
          </button>
        )}
      </header>

      {showForm && canEdit && (teamsEnabled ? selectedTeamId != null : true) && (
        <TrainForm environmentTags={environmentTags} teamId={teamsEnabled ? selectedTeamId : null} onDone={() => setShowForm(false)} />
      )}

      {teamsEnabled && selectedTeamId == null ? (
        <p className="thanos-card p-6 text-center text-thanos-text-dim">Loading teams…</p>
      ) : isLoading ? (
        <p className="text-thanos-text-dim">Loading…</p>
      ) : (
        <div className="space-y-4">
          {trains.length === 0 && (
            <p className="thanos-card p-6 text-center text-thanos-text-dim">No release trains configured yet.</p>
          )}
          {trains.map((train) => (
            <div key={train.key} className="thanos-card p-5">
              <div className="flex items-center justify-between gap-4">
                <div className="flex items-center gap-3">
                  <EnvChip env={train.environment} color={resolveEnvironmentTag(train.environment, environmentTags).color} />
                  <div>
                    <div className="text-sm font-semibold text-thanos-text">{train.title_template}</div>
                    <div className="text-xs text-thanos-text-dim">
                      key: {train.key} · starts at #{train.start_number}
                    </div>
                  </div>
                </div>
                <div className="flex gap-2">
                  {canEdit && (
                    <button
                      onClick={() => setEditing(editing === train.key ? null : train.key)}
                      className="thanos-btn thanos-btn-sm"
                    >
                      {editing === train.key ? "Close" : "Edit"}
                    </button>
                  )}
                  <button onClick={() => setExpanded(expanded === train.key ? null : train.key)} className="thanos-btn thanos-btn-sm">
                    {expanded === train.key ? "Hide" : "Manage"}
                  </button>
                </div>
              </div>

              {editing === train.key && canEdit && (
                <TrainEditForm train={train} environmentTags={environmentTags} onDone={() => setEditing(null)} />
              )}

              <RuleChips train={train} canEdit={canEdit} />

              {expanded === train.key && <TrainDetail recurringKey={train.key} canEdit={canEdit} />}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function RuleChips({ train, canEdit }: { train: RecurringTask; canEdit: boolean }) {
  const deleteRule = useDeleteRule();
  const canDelete = canEdit && train.rules.length > 1;

  async function remove(ruleId?: number) {
    if (ruleId === undefined) return;
    if (!canDelete) return;
    if (!window.confirm("Remove this cadence rule?")) return;
    try {
      await deleteRule.mutateAsync({ key: train.key, ruleId });
      toast.success("Cadence rule removed");
    } catch {
      toast.error("Failed to remove rule — a train must keep at least one cadence rule");
    }
  }

  return (
    <div className="mt-3 flex flex-wrap gap-2">
      {train.rules.map((rule) => (
        <span key={rule.id ?? rule.effective_from} className="flex items-center gap-1.5 rounded bg-thanos-panel-light px-2 py-1 text-[11px] text-thanos-text-dim">
          from {rule.effective_from}: every {rule.interval_weeks}w
          {rule.start_number != null && <span className="text-thanos-gold">· restart at {String(rule.start_number).padStart(2, "0")}</span>}
          {canDelete && rule.id !== undefined && (
            <button
              type="button"
              onClick={() => void remove(rule.id)}
              title="Remove this cadence rule"
              className="ml-0.5 text-thanos-text-dim hover:text-thanos-red"
            >
              ✕
            </button>
          )}
        </span>
      ))}
    </div>
  );
}

function TrainEditForm({
  train,
  environmentTags,
  onDone,
}: {
  train: RecurringTask;
  environmentTags: ReturnType<typeof useEnvironmentTags>["data"];
  onDone: () => void;
}) {
  const updateTrain = useUpdateRecurring();
  const options = orderedEnvironmentOptions(environmentTags, train.environment);
  const [form, setForm] = useState({
    title_template: train.title_template,
    start_number: train.start_number,
    environment: train.environment,
    end_date: train.end_date ?? "",
  });

  function set<K extends keyof typeof form>(key: K, value: (typeof form)[K]) {
    setForm((current) => ({ ...current, [key]: value }));
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form.title_template.trim()) {
      toast.error("Title template is required");
      return;
    }
    try {
      await updateTrain.mutateAsync({
        key: train.key,
        payload: {
          title_template: form.title_template.trim(),
          start_number: Number(form.start_number),
          environment: form.environment,
          end_date: form.end_date || null,
        },
      });
      toast.success("Release train updated");
      onDone();
    } catch {
      toast.error("Failed to update release train");
    }
  }

  return (
    <form onSubmit={submit} className="mt-4 grid gap-3 border-t border-thanos-border pt-4 md:grid-cols-3">
      <Field label="Title Template">
        <input value={form.title_template} onChange={(e) => set("title_template", e.target.value)} className="thanos-input" />
      </Field>
      <Field label="Start Number">
        <input type="number" value={form.start_number} onChange={(e) => set("start_number", Number(e.target.value))} className="thanos-input" />
      </Field>
      <Field label="Environment">
        <select value={form.environment} onChange={(e) => set("environment", e.target.value)} className="thanos-input">
          {options.map((tag) => (
            <option key={tag.name} value={tag.name}>
              {tag.name}
            </option>
          ))}
        </select>
      </Field>
      <Field label="End Date (optional)">
        <input type="date" value={form.end_date} onChange={(e) => set("end_date", e.target.value)} className="thanos-input" />
      </Field>
      <div className="flex items-end justify-end md:col-span-3">
        <button type="submit" disabled={updateTrain.isPending} className="thanos-btn thanos-btn-primary">
          Save Changes
        </button>
      </div>
    </form>
  );
}

function TrainForm({
  environmentTags,
  teamId,
  onDone,
}: {
  environmentTags: ReturnType<typeof useEnvironmentTags>["data"];
  teamId: number | null;
  onDone: () => void;
}) {
  const createTrain = useCreateRecurring();
  const options = orderedEnvironmentOptions(environmentTags, "prod");
  const [form, setForm] = useState({
    title_template: "Release R{n}",
    start_number: 1,
    environment: options[0]?.name ?? "prod",
    effective_from: format(new Date(), "yyyy-MM-dd"),
    interval_weeks: 2,
  });

  function set<K extends keyof typeof form>(key: K, value: (typeof form)[K]) {
    setForm((current) => ({ ...current, [key]: value }));
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form.title_template.trim()) {
      toast.error("Title template is required");
      return;
    }
    try {
      await createTrain.mutateAsync({
        team_id: teamId,
        title_template: form.title_template.trim(),
        start_number: Number(form.start_number),
        environment: form.environment,
        first_rule: { effective_from: form.effective_from, interval_weeks: Number(form.interval_weeks) },
      });
      toast.success("Release train created");
      onDone();
    } catch {
      toast.error("Failed to create release train");
    }
  }

  return (
    <form onSubmit={submit} className="thanos-card mb-6 grid gap-3 p-5 md:grid-cols-3">
      <Field label="Title Template">
        <input
          value={form.title_template}
          onChange={(e) => set("title_template", e.target.value)}
          className="thanos-input"
          placeholder="ATSEv2 R{n}"
        />
      </Field>
      <Field label="Start Number">
        <input type="number" value={form.start_number} onChange={(e) => set("start_number", Number(e.target.value))} className="thanos-input" />
      </Field>
      <Field label="Environment">
        <select value={form.environment} onChange={(e) => set("environment", e.target.value)} className="thanos-input">
          {options.map((tag) => (
            <option key={tag.name} value={tag.name}>
              {tag.name}
            </option>
          ))}
        </select>
      </Field>
      <Field label="First Occurrence Date">
        <input type="date" value={form.effective_from} onChange={(e) => set("effective_from", e.target.value)} className="thanos-input" />
      </Field>
      <Field label="Interval (weeks)">
        <input
          type="number"
          min={1}
          value={form.interval_weeks}
          onChange={(e) => set("interval_weeks", Number(e.target.value))}
          className="thanos-input"
        />
      </Field>
      <div className="flex items-end justify-end md:col-span-3">
        <button type="submit" disabled={createTrain.isPending} className="thanos-btn thanos-btn-primary">
          Create Train
        </button>
      </div>
    </form>
  );
}

function TrainDetail({ recurringKey, canEdit }: { recurringKey: string; canEdit: boolean }) {
  const today = format(new Date(), "yyyy-MM-dd");
  const rangeEnd = format(new Date(Date.now() + 200 * 86400000), "yyyy-MM-dd");
  const { data: occurrences = [], isLoading } = useOccurrences(recurringKey, today, rangeEnd);
  const addRule = useAddRule();
  const setOverride = useSetOverride();
  const clearOverride = useClearOverride();
  const deleteTrain = useDeleteRecurring();
  const { role } = useAuthStore();
  // Deleting an entire release train (not just editing it) is deliberately
  // kept a site-admin-only action on the backend, independent of team
  // membership - team editors can manage cadence/occurrences but can't
  // permanently remove the train itself.
  const canDeleteTrain = hasRole(role, "admin");
  const [newRule, setNewRule] = useState({ effective_from: today, interval_weeks: 2, start_number: "" });
  const [editingOccurrence, setEditingOccurrence] = useState<string | null>(null);
  const [occurrenceForm, setOccurrenceForm] = useState({ title: "", occurrence_date: "" });

  async function submitRule(e: React.FormEvent) {
    e.preventDefault();
    if (!canEdit) return;
    try {
      const startNumber = newRule.start_number.trim() === "" ? null : Number(newRule.start_number);
      await addRule.mutateAsync({ key: recurringKey, ...newRule, start_number: startNumber });
      toast.success(
        startNumber === null
          ? "Cadence updated — history preserved, numbering continues sequentially"
          : `Cadence updated — numbering restarts at ${startNumber} from ${newRule.effective_from}`,
      );
    } catch {
      toast.error("Failed to add rule");
    }
  }

  async function skipOccurrence(date: string, skipped: boolean) {
    if (!canEdit) return;
    try {
      await setOverride.mutateAsync({ key: recurringKey, payload: { occurrence_date: date, skipped } });
      toast.success(skipped ? `Skipped occurrence on ${date}` : `Restored occurrence on ${date}`);
    } catch {
      toast.error("Failed to update skip state");
    }
  }

  function startEdit(occurrence: (typeof occurrences)[number]) {
    if (!canEdit) return;
    setEditingOccurrence(occurrence.slot_date);
    setOccurrenceForm({ title: occurrence.title, occurrence_date: occurrence.occurrence_date });
  }

  async function saveOccurrenceEdit(slotDate: string) {
    if (!canEdit) return;
    try {
      const payload: { occurrence_date: string; title?: string; override_date?: string } = { occurrence_date: slotDate, title: occurrenceForm.title };
      if (occurrenceForm.occurrence_date !== slotDate) payload.override_date = occurrenceForm.occurrence_date;
      await setOverride.mutateAsync({ key: recurringKey, payload });
      toast.success("Occurrence updated");
      setEditingOccurrence(null);
    } catch {
      toast.error("Failed to update occurrence");
    }
  }

  async function revertOccurrence(slotDate: string) {
    if (!canEdit) return;
    if (!window.confirm("Revert this occurrence to the release train's defaults?")) return;
    try {
      await clearOverride.mutateAsync({ key: recurringKey, occurrenceDate: slotDate });
      toast.success("Reverted to default");
    } catch {
      toast.error("Failed to revert");
    }
  }

  return (
    <div className="mt-4 border-t border-thanos-border pt-4">
      {canEdit && (
        <form onSubmit={submitRule} className="mb-4 flex flex-wrap items-end gap-3">
          <Field label="Change cadence starting from">
            <input
              type="date"
              value={newRule.effective_from}
              onChange={(e) => setNewRule((r) => ({ ...r, effective_from: e.target.value }))}
              className="thanos-input"
            />
          </Field>
          <Field label="New interval (weeks)">
            <input
              type="number"
              min={1}
              value={newRule.interval_weeks}
              onChange={(e) => setNewRule((r) => ({ ...r, interval_weeks: Number(e.target.value) }))}
              className="thanos-input w-24"
            />
          </Field>
          <Field label="Restart number at (optional)">
            <input
              type="number"
              min={0}
              placeholder="keep counting"
              value={newRule.start_number}
              onChange={(e) => setNewRule((r) => ({ ...r, start_number: e.target.value }))}
              className="thanos-input w-32"
            />
          </Field>
          <button type="submit" className="thanos-btn thanos-btn-sm">
            Apply Cadence Change
          </button>
          {canDeleteTrain && (
            <button
              type="button"
              onClick={() => {
                if (confirm("Delete this entire release train?")) {
                  deleteTrain.mutate(recurringKey, { onSuccess: () => toast.success("Deleted") });
                }
              }}
              className="thanos-btn thanos-btn-danger thanos-btn-sm ml-auto"
            >
              Delete Train
            </button>
          )}
        </form>
      )}

      <div className="mb-2 text-xs uppercase tracking-wider text-thanos-text-dim">Upcoming Occurrences</div>
      {isLoading ? (
        <p className="text-thanos-text-dim">Loading…</p>
      ) : (
        <div className="max-h-80 overflow-y-auto rounded border border-thanos-border">
          {occurrences.slice(0, 30).map((occurrence) =>
            editingOccurrence === occurrence.slot_date ? (
              <div key={occurrence.slot_date} className="flex flex-wrap items-end gap-2 border-b border-thanos-border bg-thanos-panel-light/40 px-3 py-2 last:border-b-0">
                <Field label="Title">
                  <input
                    value={occurrenceForm.title}
                    onChange={(e) => setOccurrenceForm((f) => ({ ...f, title: e.target.value }))}
                    className="thanos-input w-48"
                  />
                </Field>
                <Field label="Date">
                  <input
                    type="date"
                    value={occurrenceForm.occurrence_date}
                    onChange={(e) => setOccurrenceForm((f) => ({ ...f, occurrence_date: e.target.value }))}
                    className="thanos-input"
                  />
                </Field>
                <button onClick={() => void saveOccurrenceEdit(occurrence.slot_date)} className="thanos-btn thanos-btn-sm thanos-btn-primary">
                  Save
                </button>
                <button onClick={() => setEditingOccurrence(null)} className="thanos-btn thanos-btn-sm">
                  Cancel
                </button>
              </div>
            ) : (
              <div
                key={occurrence.slot_date}
                className="flex items-center justify-between border-b border-thanos-border px-3 py-1.5 text-sm last:border-b-0"
              >
                <span className={clsx("text-thanos-text", occurrence.skipped && "line-through opacity-45")}>
                  {occurrence.rescheduled && <span title="Rescheduled from its original cadence date" className="mr-1 text-thanos-gold">↻</span>}
                  {occurrence.title} <span className="text-thanos-text-dim">— {occurrence.occurrence_date}</span>
                </span>
                <div className="flex items-center gap-3">
                  {occurrence.cr_number && <span className="text-xs text-thanos-arc">CR {occurrence.cr_number}</span>}
                  {canEdit && (
                    <>
                      <button onClick={() => startEdit(occurrence)} className="text-xs text-thanos-text-dim hover:text-thanos-text">
                        edit
                      </button>
                      {occurrence.rescheduled && (
                        <button onClick={() => void revertOccurrence(occurrence.slot_date)} className="text-xs text-thanos-text-dim hover:text-thanos-text">
                          revert
                        </button>
                      )}
                      <button
                        onClick={() => void skipOccurrence(occurrence.slot_date, !occurrence.skipped)}
                        className="text-xs text-thanos-text-dim hover:text-thanos-red"
                      >
                        {occurrence.skipped ? "un-skip" : "skip"}
                      </button>
                    </>
                  )}
                </div>
              </div>
            )
          )}
        </div>
      )}
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="text-xs text-thanos-text-dim">
      {label}
      <div className="mt-1">{children}</div>
    </label>
  );
}
