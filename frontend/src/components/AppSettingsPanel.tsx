/**
 * Admin editor for the global runtime settings.
 *
 * Deliberately generic. The backend sends a spec describing every field
 * (name, type, default, bounds, help text) and this renders a control per
 * spec entry, so a knob added to `AppSettings` on the backend becomes
 * editable here with no change to this file. The raw JSON escape hatch at
 * the bottom covers anything the generic controls handle badly.
 *
 * Editing is local-first: changes accumulate in a draft and are sent as
 * one PATCH, so a half-finished number ("1" on the way to "180") never
 * hits the server and never briefly reconfigures the scheduler.
 */
import { useMemo, useState } from "react";
import clsx from "clsx";
import toast from "react-hot-toast";
import {
  useAppSettings,
  useResetAppSettings,
  useUpdateAppSettings,
  type AppSettingsPayload,
  type SettingFieldSpec,
} from "../api/settingsHooks";
import { getErrorMessage } from "../utils/errorMessage";

/** Human labels for the field-name prefixes we group by. */
const GROUPS: { label: string; description: string; match: (name: string) => boolean }[] = [
  {
    label: "Branding",
    description: "Name and contact details shown in the sidebar and on this page.",
    match: (n) => n === "app_name" || n === "app_tagline" || n === "support_email",
  },
  {
    label: "ServiceNow & freezes",
    description: "Freeze-window sync: schedule, timeouts, and how environments are classified.",
    match: (n) => n.startsWith("snow_") || n.startsWith("freeze_"),
  },
  {
    label: "Retention",
    description: "How long log and audit history is kept before it is purged.",
    match: (n) => n.endsWith("_retention_days"),
  },
  {
    label: "Scheduled jobs",
    description: "When background jobs run. Changes are applied to the live scheduler on save.",
    match: (n) =>
      n.startsWith("daily_digest_") ||
      n.startsWith("maintenance_") ||
      n.startsWith("db_backup_") ||
      n.startsWith("sandbox_cleanup_") ||
      n.startsWith("user_sync_"),
  },
  {
    label: "Execution limits",
    description: "Ceilings applied to Runner jobs.",
    match: (n) => n.startsWith("max_") || n.startsWith("run_") || n.startsWith("sandbox_"),
  },
  {
    label: "Interface",
    description: "Poll intervals, page sizes and default date windows used by the frontend.",
    match: (n) => n.startsWith("ui_") || n.startsWith("system_poll") || n.startsWith("calendar_"),
  },
];

/** Anything not matched by a group above lands here. */
const OTHER_GROUP = "Other";

function groupFor(name: string): string {
  return GROUPS.find((g) => g.match(name))?.label ?? OTHER_GROUP;
}

function FieldLabel({ spec, customised }: { spec: SettingFieldSpec; customised: boolean }) {
  return (
    <div className="min-w-0 flex-1">
      <div className="flex items-center gap-2">
        <code className="text-xs text-thanos-text">{spec.name}</code>
        {customised && (
          <span
            className="rounded-sm bg-thanos-arc/15 px-1.5 py-0.5 text-[10px] uppercase tracking-wide text-thanos-arc"
            title="Overridden - differs from the built-in default"
          >
            set
          </span>
        )}
      </div>
      {spec.description && <p className="mt-0.5 text-xs text-thanos-text-dim">{spec.description}</p>}
    </div>
  );
}

interface FieldProps {
  spec: SettingFieldSpec;
  value: unknown;
  customised: boolean;
  onChange: (value: unknown) => void;
}

function SettingField({ spec, value, customised, onChange }: FieldProps) {
  const bounds =
    spec.minimum !== null || spec.maximum !== null
      ? `${spec.minimum ?? "…"} – ${spec.maximum ?? "…"}`
      : null;

  return (
    <div className="flex items-start gap-4 border-b border-thanos-border/50 py-3 last:border-b-0">
      <FieldLabel spec={spec} customised={customised} />
      <div className="w-56 shrink-0">
        {spec.kind === "boolean" ? (
          <button
            type="button"
            onClick={() => onChange(!value)}
            className={clsx(
              "thanos-btn thanos-btn-sm w-full",
              value ? "text-thanos-arc" : "text-thanos-text-dim"
            )}
          >
            {value ? "On" : "Off"}
          </button>
        ) : spec.kind === "integer" || spec.kind === "number" ? (
          <input
            type="number"
            className="thanos-input w-full"
            value={value === null || value === undefined ? "" : String(value)}
            min={spec.minimum ?? undefined}
            max={spec.maximum ?? undefined}
            step={spec.kind === "integer" ? 1 : "any"}
            onChange={(e) => {
              const raw = e.target.value;
              // An empty box means "no value yet", not 0 - coercing it to a
              // number here would silently rewrite the field to 0 the moment
              // the user cleared it to type a new value.
              if (raw === "") {
                onChange("");
                return;
              }
              const parsed = spec.kind === "integer" ? parseInt(raw, 10) : parseFloat(raw);
              onChange(Number.isNaN(parsed) ? raw : parsed);
            }}
          />
        ) : spec.kind === "string_list" ? (
          <input
            type="text"
            className="thanos-input w-full"
            placeholder="comma,separated"
            value={Array.isArray(value) ? value.join(", ") : String(value ?? "")}
            onChange={(e) =>
              onChange(
                e.target.value
                  .split(",")
                  .map((s) => s.trim())
                  .filter(Boolean)
              )
            }
          />
        ) : spec.kind === "map" ? (
          <span className="text-xs text-thanos-text-dim">Edit via raw JSON below</span>
        ) : (
          <input
            type="text"
            className="thanos-input w-full"
            value={String(value ?? "")}
            onChange={(e) => onChange(e.target.value)}
          />
        )}
        {bounds && <div className="mt-1 text-right text-[10px] text-thanos-text-dim">{bounds}</div>}
      </div>
    </div>
  );
}

function FeatureToggles({
  data,
  draft,
  onChange,
}: {
  data: AppSettingsPayload;
  draft: Record<string, boolean>;
  onChange: (next: Record<string, boolean>) => void;
}) {
  const overridable = new Set(data.features.overridable);
  const enabled = new Set(data.features.enabled);

  return (
    <div>
      {data.features.all.map((name) => {
        const fixed = !overridable.has(name);
        // The draft wins if the admin has touched this toggle in this
        // session; otherwise show what the server currently reports.
        const on = name in draft ? draft[name] : enabled.has(name);
        return (
          <div
            key={name}
            className="flex items-center justify-between gap-4 border-b border-thanos-border/50 py-2.5 last:border-b-0"
          >
            <div className="min-w-0">
              <code className="text-xs text-thanos-text">{name}</code>
              {fixed && (
                <p className="mt-0.5 text-xs text-thanos-text-dim">
                  Fixed by {data.mode} mode — needs more than one account.
                </p>
              )}
            </div>
            <button
              type="button"
              disabled={fixed}
              onClick={() => onChange({ ...draft, [name]: !on })}
              className={clsx(
                "thanos-btn thanos-btn-sm w-24",
                fixed && "cursor-not-allowed opacity-40",
                !fixed && on && "text-thanos-arc",
                !fixed && !on && "text-thanos-text-dim"
              )}
            >
              {on ? "On" : "Off"}
            </button>
          </div>
        );
      })}
    </div>
  );
}

export default function AppSettingsPanel() {
  const { data, isLoading, error } = useAppSettings();
  const update = useUpdateAppSettings();
  const reset = useResetAppSettings();

  const [draft, setDraft] = useState<Record<string, unknown>>({});
  const [featureDraft, setFeatureDraft] = useState<Record<string, boolean>>({});
  const [openGroup, setOpenGroup] = useState<string | null>(null);
  const [rawOpen, setRawOpen] = useState(false);
  const [rawText, setRawText] = useState("");

  const grouped = useMemo(() => {
    const byGroup = new Map<string, SettingFieldSpec[]>();
    for (const spec of data?.fields ?? []) {
      // `features` is rendered by its own toggle list, not as a raw map.
      if (spec.name === "features") continue;
      const key = groupFor(spec.name);
      const list = byGroup.get(key);
      if (list) list.push(spec);
      else byGroup.set(key, [spec]);
    }
    return byGroup;
  }, [data?.fields]);

  const dirty = Object.keys(draft).length > 0 || Object.keys(featureDraft).length > 0;

  function discard() {
    setDraft({});
    setFeatureDraft({});
  }

  async function save() {
    if (!data) return;
    const patch: Record<string, unknown> = { ...draft };

    // Reject half-typed numbers before they reach the API so the admin gets
    // a pointed message instead of a generic 422 from Pydantic.
    const specByName = new Map(data.fields.map((f) => [f.name, f]));
    for (const [name, value] of Object.entries(patch)) {
      const spec = specByName.get(name);
      if (!spec) continue;
      if ((spec.kind === "integer" || spec.kind === "number") && typeof value !== "number") {
        toast.error(`${name} needs a number`);
        return;
      }
    }

    if (Object.keys(featureDraft).length > 0) {
      // Features are sent as a full map: merge the drafted toggles onto the
      // server's current view so a toggle we did not touch is preserved.
      const merged: Record<string, boolean> = {};
      for (const name of data.features.all) {
        merged[name] = name in featureDraft ? featureDraft[name] : data.features.enabled.includes(name);
      }
      patch.features = merged;
    }

    try {
      await update.mutateAsync(patch);
      discard();
      toast.success("Settings saved");
    } catch (e) {
      toast.error(getErrorMessage(e, "Could not save settings"));
    }
  }

  async function saveRaw() {
    let parsed: unknown;
    try {
      parsed = JSON.parse(rawText);
    } catch {
      toast.error("That isn't valid JSON");
      return;
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      toast.error("Expected a JSON object of setting keys");
      return;
    }
    try {
      await update.mutateAsync(parsed as Record<string, unknown>);
      discard();
      toast.success("Settings saved");
    } catch (e) {
      toast.error(getErrorMessage(e, "Could not apply that JSON"));
    }
  }

  async function doReset() {
    if (!window.confirm("Drop every override and return all settings to their defaults?")) return;
    try {
      await reset.mutateAsync();
      discard();
      toast.success("Settings reset to defaults");
    } catch (e) {
      toast.error(getErrorMessage(e, "Could not reset settings"));
    }
  }

  if (isLoading) return <p className="text-xs text-thanos-text-dim">Loading settings…</p>;
  if (error || !data) return <p className="text-xs text-thanos-red">{getErrorMessage(error, "Could not load settings")}</p>;

  const busy = update.isPending || reset.isPending;

  return (
    <div className="space-y-4">
      <div>
        <button
          type="button"
          onClick={() => setOpenGroup((g) => (g === "features" ? null : "features"))}
          className="flex w-full items-center justify-between rounded-sm px-2 py-2 text-left hover:bg-thanos-panel-light"
        >
          <span className="text-xs font-semibold uppercase tracking-wide text-thanos-text">Sections</span>
          <span className="text-xs text-thanos-text-dim">
            {data.features.enabled.length}/{data.features.all.length} on {openGroup === "features" ? "▾" : "▸"}
          </span>
        </button>
        {openGroup === "features" && (
          <div className="px-2 pb-2">
            <p className="mb-2 text-xs text-thanos-text-dim">
              Turning a section off hides its navigation entry, blocks its API, and unregisters any background job
              it owns. Nothing is deleted — turning it back on restores it.
            </p>
            <FeatureToggles data={data} draft={featureDraft} onChange={setFeatureDraft} />
          </div>
        )}
      </div>

      {[...GROUPS.map((g) => g.label), OTHER_GROUP]
        .filter((label) => grouped.has(label))
        .map((label) => {
          const specs = grouped.get(label) ?? [];
          const description = GROUPS.find((g) => g.label === label)?.description;
          const open = openGroup === label;
          return (
            <div key={label}>
              <button
                type="button"
                onClick={() => setOpenGroup((g) => (g === label ? null : label))}
                className="flex w-full items-center justify-between rounded-sm px-2 py-2 text-left hover:bg-thanos-panel-light"
              >
                <span className="text-xs font-semibold uppercase tracking-wide text-thanos-text">{label}</span>
                <span className="text-xs text-thanos-text-dim">
                  {specs.length} {open ? "▾" : "▸"}
                </span>
              </button>
              {open && (
                <div className="px-2 pb-2">
                  {description && <p className="mb-2 text-xs text-thanos-text-dim">{description}</p>}
                  {specs.map((spec) => (
                    <SettingField
                      key={spec.name}
                      spec={spec}
                      value={spec.name in draft ? draft[spec.name] : data.settings[spec.name]}
                      customised={spec.name in data.overrides}
                      onChange={(value) => setDraft((d) => ({ ...d, [spec.name]: value }))}
                    />
                  ))}
                </div>
              )}
            </div>
          );
        })}

      <div className="flex items-center gap-2 border-t border-thanos-border pt-4">
        <button type="button" disabled={!dirty || busy} onClick={save} className="thanos-btn thanos-btn-sm">
          {update.isPending ? "Saving…" : "Save changes"}
        </button>
        <button type="button" disabled={!dirty || busy} onClick={discard} className="thanos-btn thanos-btn-sm">
          Discard
        </button>
        <span className="flex-1" />
        <button type="button" disabled={busy} onClick={doReset} className="thanos-btn thanos-btn-sm text-thanos-red">
          Reset all to defaults
        </button>
      </div>

      <div className="border-t border-thanos-border pt-3">
        <button
          type="button"
          onClick={() => {
            // Seed the editor with the overrides actually stored, not a full
            // snapshot - pasting back a full dump would pin every setting to
            // today's default and stop it tracking future changes.
            if (!rawOpen) setRawText(JSON.stringify(data.overrides, null, 2));
            setRawOpen((v) => !v);
          }}
          className="text-xs text-thanos-text-dim hover:text-thanos-text"
        >
          {rawOpen ? "▾" : "▸"} Raw JSON overrides
        </button>
        {rawOpen && (
          <div className="mt-2 space-y-2">
            <p className="text-xs text-thanos-text-dim">
              Only the keys set explicitly. Send <code className="text-thanos-arc">null</code> for a key to clear
              its override. Unknown keys are rejected.
            </p>
            <textarea
              className="thanos-input h-64 w-full font-mono text-xs"
              spellCheck={false}
              value={rawText}
              onChange={(e) => setRawText(e.target.value)}
            />
            <button type="button" disabled={busy} onClick={saveRaw} className="thanos-btn thanos-btn-sm">
              Apply JSON
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
