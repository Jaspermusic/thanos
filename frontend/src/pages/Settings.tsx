import { useState } from "react";
import clsx from "clsx";
import { formatDistanceToNow } from "date-fns";
import toast from "react-hot-toast";
import { useChangeOwnPassword, useTeams } from "../api/hooks";
import { useGitCredentials, useUpsertGitCredential, useDeleteGitCredential } from "../api/gitHooks";
import MyDataPanel from "../components/MyDataPanel";
import AppSettingsPanel from "../components/AppSettingsPanel";
import { useAuthStore } from "../store/authStore";
import { getErrorMessage } from "../utils/errorMessage";
import { parseServerDate } from "../utils/serverDate";
import { THEMES, useThemeStore } from "../store/themeStore";
import { useBranding, useFeature, useIsLocalMode } from "../hooks/useDeploymentConfig";
import { useTimezoneStore } from "../store/timezoneStore";
import InfoBubble, { InfoLine } from "../components/InfoBubble";
import {
  CALENDAR_VIEW_OPTIONS,
  LANDING_PAGE_OPTIONS,
  applyDensity,
  useUiPreferencesStore,
} from "../store/uiPreferencesStore";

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

function ThemePicker() {
  const { themeId, setTheme } = useThemeStore();

  return (
    <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
      {THEMES.map((theme) => {
        const active = theme.id === themeId;
        return (
          <button
            key={theme.id}
            onClick={() => {
              setTheme(theme.id);
              toast.success(`Theme set to ${theme.name}`);
            }}
            className={clsx(
              "flex flex-col gap-2 rounded-lg border p-3 text-left transition-colors",
              active ? "border-thanos-arc bg-thanos-arc/10" : "border-thanos-border hover:border-thanos-arc/50"
            )}
          >
            <div className="flex overflow-hidden rounded" style={{ height: 28 }}>
              <span className="flex-1" style={{ background: theme.colors.background }} />
              <span className="flex-1" style={{ background: theme.colors.panel }} />
              <span className="flex-1" style={{ background: theme.colors.accent }} />
              <span className="flex-1" style={{ background: theme.colors.gold }} />
            </div>
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-thanos-text">{theme.name}</span>
              {active && <span className="text-[10px] uppercase text-thanos-arc">active</span>}
            </div>
            <span className="text-[10px] uppercase tracking-wide text-thanos-text-dim">
              {theme.mode === "dark" ? "🌙 Dark" : "☀ Light"}
              {theme.id === "jetbrains-dark" && " · Default"}
            </span>
          </button>
        );
      })}
    </div>
  );
}

function DensityToggle() {
  const density = useUiPreferencesStore((s) => s.density);
  const setDensity = useUiPreferencesStore((s) => s.setDensity);

  return (
    <div className="flex gap-2">
      {(["comfortable", "compact"] as const).map((option) => (
        <button
          key={option}
          onClick={() => {
            setDensity(option);
            applyDensity(option);
          }}
          className={clsx("thanos-btn thanos-btn-sm capitalize", density === option && "thanos-btn-primary")}
        >
          {option}
        </button>
      ))}
    </div>
  );
}

/** All zone names the browser knows about, for the "add timezone" picker.
 * Falls back to an empty list (free-typed zone name) on very old browsers
 * that don't implement `Intl.supportedValuesOf`. */
const IANA_ZONES: string[] =
  typeof Intl !== "undefined" && typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : [];

/** Turns a label like "Tokyo Office" into a short unique code like "TOKYOO",
 * bumping a numeric suffix if that collides with an existing one. */
function slugifyTzCode(label: string, existing: string[]): string {
  const base = label.trim().toUpperCase().replace(/[^A-Z0-9]+/g, "").slice(0, 8) || "TZ";
  let code = base;
  let suffix = 2;
  while (existing.includes(code)) {
    code = `${base}${suffix}`;
    suffix += 1;
  }
  return code;
}

function TimezoneSettings() {
  const { tz, zones, setTz, setZones } = useTimezoneStore();
  const clockFormat = useUiPreferencesStore((s) => s.clockFormat);
  const setClockFormat = useUiPreferencesStore((s) => s.setClockFormat);
  const [newLabel, setNewLabel] = useState("");
  const [newZone, setNewZone] = useState("");

  function addZone() {
    const label = newLabel.trim();
    const zoneName = newZone.trim();
    if (!label || !zoneName) {
      toast.error("Give the timezone a label and pick a zone.");
      return;
    }
    if (IANA_ZONES.length > 0 && !IANA_ZONES.includes(zoneName)) {
      toast.error("That's not a recognised IANA timezone name.");
      return;
    }
    const code = slugifyTzCode(label, zones.map((z) => z.code));
    setZones([...zones, { code, label, zone: zoneName }]);
    setNewLabel("");
    setNewZone("");
  }

  function removeZone(code: string) {
    if (zones.length <= 1) {
      toast.error("Keep at least one timezone.");
      return;
    }
    const next = zones.filter((z) => z.code !== code);
    setZones(next);
    if (tz === code) setTz(next[0].code);
  }

  return (
    <div className="space-y-4">
      <div>
        <div className="mb-2 flex items-center gap-1.5 text-xs text-thanos-text-dim">
          My timezones
          <InfoBubble label="How timezones work" title="Your own list, your own default">
            <InfoLine term="Add">Give it a short label and pick any IANA zone, e.g. Asia/Tokyo.</InfoLine>
            <InfoLine term="Default">Click a zone to make it active - that's what the calendar and timestamps use.</InfoLine>
            <InfoLine term="Remove">Delete any zone except your last one.</InfoLine>
          </InfoBubble>
        </div>
        <div className="flex flex-wrap gap-2">
          {zones.map((z) => (
            <div key={z.code} className="flex items-center gap-1">
              <button
                onClick={() => setTz(z.code)}
                title={z.zone}
                className={clsx("thanos-btn thanos-btn-sm", tz === z.code && "thanos-btn-primary")}
              >
                {z.label}
              </button>
              <button
                onClick={() => removeZone(z.code)}
                disabled={zones.length <= 1}
                aria-label={`Remove ${z.label}`}
                className="text-thanos-text-dim hover:text-red-400 disabled:cursor-not-allowed disabled:opacity-30"
              >
                ✕
              </button>
            </div>
          ))}
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <input
            value={newLabel}
            onChange={(e) => setNewLabel(e.target.value)}
            placeholder="Label, e.g. Tokyo"
            className="thanos-input w-36"
          />
          <input
            value={newZone}
            onChange={(e) => setNewZone(e.target.value)}
            placeholder="IANA zone, e.g. Asia/Tokyo"
            list="thanos-iana-zones"
            className="thanos-input w-56"
          />
          {IANA_ZONES.length > 0 && (
            <datalist id="thanos-iana-zones">
              {IANA_ZONES.map((z) => (
                <option key={z} value={z} />
              ))}
            </datalist>
          )}
          <button onClick={addZone} className="thanos-btn thanos-btn-sm">
            + Add timezone
          </button>
        </div>
      </div>
      <div>
        <div className="mb-2 text-xs text-thanos-text-dim">Clock format</div>
        <div className="flex gap-2">
          {(["24h", "12h"] as const).map((option) => (
            <button
              key={option}
              onClick={() => setClockFormat(option)}
              className={clsx("thanos-btn thanos-btn-sm", clockFormat === option && "thanos-btn-primary")}
            >
              {option === "24h" ? "24-hour" : "12-hour (AM/PM)"}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

function CalendarPreferences() {
  const calendarDefaultView = useUiPreferencesStore((s) => s.calendarDefaultView);
  const setCalendarDefaultView = useUiPreferencesStore((s) => s.setCalendarDefaultView);
  const landingPage = useUiPreferencesStore((s) => s.landingPage);
  const setLandingPage = useUiPreferencesStore((s) => s.setLandingPage);
  const defaultTeamId = useUiPreferencesStore((s) => s.defaultTeamId);
  const setDefaultTeamId = useUiPreferencesStore((s) => s.setDefaultTeamId);
  const teamsEnabled = useFeature("teams");
  const { data: teams = [] } = useTeams();

  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
      <label className="flex flex-col gap-1">
        <span className="text-xs text-thanos-text-dim">Default calendar view</span>
        <select
          value={calendarDefaultView}
          onChange={(e) => setCalendarDefaultView(e.target.value as typeof calendarDefaultView)}
          className="thanos-input"
        >
          {CALENDAR_VIEW_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-xs text-thanos-text-dim">Page to open after login</span>
        <select
          value={landingPage}
          onChange={(e) => setLandingPage(e.target.value as typeof landingPage)}
          className="thanos-input"
        >
          {LANDING_PAGE_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      </label>
      {teamsEnabled && (
        <label className="flex flex-col gap-1 sm:col-span-2">
          <span className="text-xs text-thanos-text-dim">Default application</span>
          <select
            value={defaultTeamId ?? ""}
            onChange={(e) => setDefaultTeamId(e.target.value ? Number(e.target.value) : null)}
            className="thanos-input"
          >
            <option value="">No preference (first team alphabetically)</option>
            {teams.map((team) => (
              <option key={team.id} value={team.id}>
                {team.name}
              </option>
            ))}
          </select>
          <span className="text-[11px] text-thanos-text-dim">
            Which application's Calendar and Release Trains open by default - used on first login and whenever the
            last-viewed application is no longer available. You can still switch applications anytime from the
            selector at the top of every page.
          </span>
        </label>
      )}
    </div>
  );
}

function ChangePassword() {
  const username = useAuthStore((s) => s.username);
  const changePassword = useChangeOwnPassword();
  const [form, setForm] = useState({ current: "", next: "", confirm: "" });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form.current || !form.next) {
      toast.error("Fill in both password fields");
      return;
    }
    if (form.next !== form.confirm) {
      toast.error("New passwords don't match");
      return;
    }
    try {
      await changePassword.mutateAsync({ current_password: form.current, new_password: form.next });
      toast.success("Password updated");
      setForm({ current: "", next: "", confirm: "" });
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to update password"));
    }
  }

  return (
    <form onSubmit={submit} className="space-y-3">
      <p className="text-xs text-thanos-text-dim">
        Signed in as <span className="text-thanos-text">{username}</span>
      </p>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <input
          type="password"
          placeholder="current password"
          value={form.current}
          onChange={(e) => setForm((f) => ({ ...f, current: e.target.value }))}
          className="thanos-input"
        />
        <input
          type="password"
          placeholder="new password"
          value={form.next}
          onChange={(e) => setForm((f) => ({ ...f, next: e.target.value }))}
          className="thanos-input"
        />
        <input
          type="password"
          placeholder="confirm new password"
          value={form.confirm}
          onChange={(e) => setForm((f) => ({ ...f, confirm: e.target.value }))}
          className="thanos-input"
        />
      </div>
      <button type="submit" disabled={changePassword.isPending} className="thanos-btn thanos-btn-primary thanos-btn-sm">
        Update password
      </button>
    </form>
  );
}

function GitCredentials() {
  const { data: credentials = [], isLoading } = useGitCredentials();
  const upsert = useUpsertGitCredential();
  const remove = useDeleteGitCredential();

  const [adding, setAdding] = useState(false);
  const [replacingHost, setReplacingHost] = useState<string | null>(null);
  const [form, setForm] = useState({ token: "", host: "github.com", label: "" });

  function resetForm() {
    setForm({ token: "", host: "github.com", label: "" });
    setAdding(false);
    setReplacingHost(null);
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form.token.trim()) {
      toast.error("Token is required");
      return;
    }
    try {
      const host = replacingHost ?? (form.host.trim() || "github.com");
      await upsert.mutateAsync({
        token: form.token,
        host,
        label: form.label.trim() || undefined,
      });
      toast.success(replacingHost ? "Token replaced" : "Token saved");
      resetForm();
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to save token"));
    }
  }

  async function handleDelete(host: string) {
    if (!window.confirm(`Remove the token for ${host}? Runner scripts that need it will stop working.`)) return;
    try {
      await remove.mutateAsync(host);
      toast.success("Token removed");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to remove token"));
    }
  }

  function fmtTs(value: string | null, fallback: string) {
    if (!value) return fallback;
    return formatDistanceToNow(parseServerDate(value), { addSuffix: true });
  }

  return (
    <div className="space-y-3">
      <p className="text-xs text-thanos-text-dim">
        Personal access tokens let Runner scripts clone private repositories on your behalf. Your token is stored
        encrypted on the server and is <strong className="text-thanos-text">never shown again</strong> to anyone,
        including admins.
      </p>

      {isLoading && <p className="text-xs text-thanos-text-dim">Loading…</p>}

      {credentials.map((cred) => (
        <div key={cred.host} className="flex items-center justify-between gap-3 rounded-lg border border-thanos-border bg-thanos-panel-light px-4 py-3">
          <div className="min-w-0 flex-1 space-y-0.5">
            <div className="flex items-center gap-2 text-sm text-thanos-text">
              <span className="font-medium">{cred.host}</span>
              {cred.label && <span className="text-thanos-text-dim">({cred.label})</span>}
              {cred.configured && (
                <span className="rounded bg-thanos-green/15 px-1.5 py-0.5 text-[10px] text-thanos-green">
                  Configured ✓ ····{cred.hint}
                </span>
              )}
            </div>
            <div className="text-[11px] text-thanos-text-dim">
              Added {fmtTs(cred.created_at, "—")}
              {" · "}Last used {fmtTs(cred.last_used_at, "never")}
            </div>
          </div>
          <div className="flex gap-2">
            <button
              onClick={() => { setReplacingHost(cred.host); setAdding(true); setForm({ token: "", host: cred.host, label: cred.label }); }}
              className="thanos-btn thanos-btn-sm"
            >
              Replace
            </button>
            <button
              onClick={() => void handleDelete(cred.host)}
              disabled={remove.isPending}
              className="thanos-btn thanos-btn-sm thanos-btn-danger"
            >
              Delete
            </button>
          </div>
        </div>
      ))}

      {!adding && (
        <button onClick={() => { resetForm(); setAdding(true); }} className="thanos-btn thanos-btn-sm thanos-btn-primary">
          + Add token
        </button>
      )}

      {adding && (
        <form onSubmit={submit} className="space-y-3 rounded-lg border border-thanos-border bg-thanos-panel-light p-4">
          <div className="text-xs font-medium text-thanos-text">
            {replacingHost ? `Replace token for ${replacingHost}` : "Add a new GitHub Personal Access Token"}
          </div>
          {!replacingHost && (
            <div className="grid grid-cols-2 gap-3">
              <label className="text-xs text-thanos-text-dim">
                Host
                <input
                  value={form.host}
                  onChange={(e) => setForm((f) => ({ ...f, host: e.target.value }))}
                  placeholder="github.com"
                  className="thanos-input mt-1"
                />
              </label>
              <label className="text-xs text-thanos-text-dim">
                Label (optional)
                <input
                  value={form.label}
                  onChange={(e) => setForm((f) => ({ ...f, label: e.target.value }))}
                  placeholder="e.g. work PAT"
                  className="thanos-input mt-1"
                />
              </label>
            </div>
          )}
          <label className="block text-xs text-thanos-text-dim">
            Token
            <input
              type="password"
              value={form.token}
              onChange={(e) => setForm((f) => ({ ...f, token: e.target.value }))}
              placeholder="ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
              className="thanos-input mt-1"
              autoComplete="off"
            />
          </label>
          <div className="flex gap-2">
            <button type="submit" disabled={upsert.isPending} className="thanos-btn thanos-btn-sm thanos-btn-primary">
              {upsert.isPending ? "Saving…" : "Save"}
            </button>
            <button type="button" onClick={resetForm} className="thanos-btn thanos-btn-sm">
              Cancel
            </button>
          </div>
        </form>
      )}
    </div>
  );
}

export default function Settings() {
  const isLocal = useIsLocalMode();
  const branding = useBranding();
  const isAdmin = useAuthStore((s) => s.role) === "admin";

  return (
    <div className="mx-auto max-w-3xl space-y-6 px-8 py-8">
      <header>
        <h1 className="text-2xl font-semibold text-thanos-text">Settings</h1>
        <p className="text-sm text-thanos-text-dim">
          Personal preferences - saved to your account, so they follow you to any browser or machine you sign in
          from. They don't affect anyone else's view.
        </p>
      </header>

      <SectionCard title="Appearance" description="Pick a theme and density. JetBrains Dark is the built-in default.">
        <div className="space-y-4">
          <ThemePicker />
          <div>
            <div className="mb-2 text-xs text-thanos-text-dim">Density</div>
            <DensityToggle />
          </div>
        </div>
      </SectionCard>

      <SectionCard title="Regional" description="Timezone and clock format used across the whole app.">
        <TimezoneSettings />
      </SectionCard>

      <SectionCard title="Calendar & navigation" description="What you see first and how the calendar opens by default.">
        <CalendarPreferences />
      </SectionCard>

      <SectionCard title="Account" description="Change your own password.">
        <ChangePassword />
      </SectionCard>

      {!isLocal && (
        <SectionCard
          title="My data"
          description="Keep your own copy of your Thanos data in a bucket — so it follows you between your laptop and the server."
        >
          <MyDataPanel />
        </SectionCard>
      )}

      <SectionCard
        title="GitHub tokens"
        description="Personal access tokens for Runner — used to clone private repositories."
      >
        <GitCredentials />
      </SectionCard>

      <SectionCard
        title="Runner secrets"
        description="Environment-variable secrets for Runner scripts — manage them on the Runner page."
      >
        <p className="text-xs text-thanos-text-dim">
          Runner secrets (API keys, deploy tokens, etc.) live alongside your scripts.{" "}
          <a href="/runner" className="text-thanos-arc hover:underline">Open Runner → Secrets tab</a> to add or
          manage them.
        </p>
        <p className="mt-2 text-xs text-thanos-text-dim">
          The name you give a secret is the environment variable name: <code className="text-thanos-arc">API_TOKEN</code>{" "}
          becomes <code className="text-thanos-arc">$API_TOKEN</code> inside your shell script and in anything it
          runs. Values are encrypted, redacted from every run log, and visible only to you — admins included.
        </p>
      </SectionCard>

      {isAdmin && (
        <SectionCard
          title="Application settings"
          description="Global, admin-only, and applied without a restart — these affect everyone using this install."
        >
          <AppSettingsPanel />
        </SectionCard>
      )}

      <SectionCard
        title={`About ${branding.name}`}
        description="What this is, and who to ask when something looks wrong."
      >
        <div className="space-y-2 text-xs text-thanos-text-dim">
          <p>
            {branding.name} is the {branding.tagline ? branding.tagline.toLowerCase() : "release operations"}{" "}
            console for our applications - calendar, release trains, freeze windows, runner, notes and to-dos in
            one place.
          </p>
          {branding.supportEmail && (
            <p>
              Built and maintained by{" "}
              <a
                className="text-thanos-arc hover:underline"
                href={`mailto:${branding.supportEmail}?subject=${encodeURIComponent(branding.name)}`}
              >
                {branding.supportEmail}
              </a>
              . Found a bug, need access, or want something added? Send it over - it's the fastest way to get it
              fixed.
            </p>
          )}
        </div>
      </SectionCard>
    </div>
  );
}
