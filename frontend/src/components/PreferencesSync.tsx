import { useEffect, useRef } from "react";
import { useAuthStore } from "../store/authStore";
import { applyTheme, useThemeStore } from "../store/themeStore";
import { DEFAULT_ZONES, type TimezoneEntry, useTimezoneStore } from "../store/timezoneStore";
import {
  CALENDAR_VIEW_OPTIONS,
  LANDING_PAGE_OPTIONS,
  type CalendarDefaultView,
  type ClockFormat,
  type Density,
  type LandingPage,
  applyDensity,
  useUiPreferencesStore,
} from "../store/uiPreferencesStore";
import { type ServerPreferences, useSavePreferences, useServerPreferences } from "../api/preferencesHooks";

/**
 * Keeps a user's personal settings on their *account* rather than on
 * whichever browser they happened to configure them in.
 *
 * Everything the Settings page controls used to live only in
 * localStorage. Open Thanos on a second machine, in a different browser,
 * in a private window, or after clearing site data, and you were back to
 * the factory defaults with no hint that your settings still existed
 * somewhere - so people simply set them up again, and again.
 *
 * The local stores stay exactly as they were, for one reason: they paint
 * the correct theme on the very first frame, before any network call could
 * possibly have answered. This component treats them as a cache in front
 * of the server:
 *
 *   1. on sign-in, pull the account's settings and apply them (the cache
 *      is only trusted until the real answer arrives);
 *   2. from then on, mirror every local change back to the server,
 *      debounced so dragging through the theme list is one write, not ten.
 *
 * Renders nothing - it is mounted once inside the authenticated layout.
 */

const SAVE_DEBOUNCE_MS = 700;
/** Which account the cached local settings belong to. Without this, the
 * next person to sign in on a shared machine inherits the previous user's
 * theme and default application until the server answers. */
const OWNER_KEY = "thanos-preferences-owner";

/** Storage can throw (private browsing with storage blocked, a full quota)
 * - reads/writes here degrade to "no cached owner" rather than crashing the
 * effect that runs on every login. */
function readOwner(): string | null {
  try {
    return localStorage.getItem(OWNER_KEY);
  } catch {
    return null;
  }
}

function writeOwner(username: string): void {
  try {
    localStorage.setItem(OWNER_KEY, username);
  } catch {
    // Ignore storage failures - worst case the next hydration re-applies.
  }
}

const DEFAULTS = {
  theme_id: "jetbrains-dark",
  timezone: "IST",
  density: "comfortable" as Density,
  clock_format: "24h" as ClockFormat,
  calendar_default_view: "dayGridMonth" as CalendarDefaultView,
  landing_page: "/" as LandingPage,
  default_team_id: null as number | null,
};

// Derived from the single source of truth rather than re-listed, because
// these are used to validate what the server sends back: a hand-maintained
// copy silently drifts (it still offered the decommissioned /scripts and
// was missing /freezes and /recurring), and the symptom is a valid saved
// preference being rejected and reset to the default.
const LANDING_PAGES: LandingPage[] = LANDING_PAGE_OPTIONS.map((option) => option.value);
const CALENDAR_VIEWS: CalendarDefaultView[] = CALENDAR_VIEW_OPTIONS.map((option) => option.value);

/** Snapshot of every synced setting, in the shape the API speaks. */
function readLocalPreferences(): Required<ServerPreferences> {
  return {
    theme_id: useThemeStore.getState().themeId,
    timezone: useTimezoneStore.getState().tz,
    timezones: useTimezoneStore.getState().zones,
    density: useUiPreferencesStore.getState().density,
    clock_format: useUiPreferencesStore.getState().clockFormat,
    calendar_default_view: useUiPreferencesStore.getState().calendarDefaultView,
    landing_page: useUiPreferencesStore.getState().landingPage,
    default_team_id: useUiPreferencesStore.getState().defaultTeamId,
  };
}

/** A server-sent zone list is only trusted if every entry has the shape we
 * expect - otherwise a hand-edited row or a future format keeps today's
 * zones rather than handing the UI something it can't render. */
function isValidZoneList(value: unknown): value is TimezoneEntry[] {
  return (
    Array.isArray(value) &&
    value.length > 0 &&
    value.every(
      (z) =>
        z &&
        typeof z === "object" &&
        typeof (z as TimezoneEntry).code === "string" &&
        typeof (z as TimezoneEntry).label === "string" &&
        typeof (z as TimezoneEntry).zone === "string"
    )
  );
}

/** Apply a server value to the local stores, ignoring anything this build
 * doesn't recognise. A preference written by a newer version of Thanos (a
 * theme that has since been renamed, a page that no longer exists) must
 * degrade to the default rather than leave the UI in an impossible state. */
function applyServerPreferences(prefs: ServerPreferences): void {
  const ui = useUiPreferencesStore.getState();

  const themeId = prefs.theme_id ?? DEFAULTS.theme_id;
  useThemeStore.getState().setTheme(themeId);

  const zones = isValidZoneList(prefs.timezones) ? prefs.timezones : DEFAULT_ZONES;
  useTimezoneStore.getState().setZones(zones);
  const tz = prefs.timezone;
  useTimezoneStore.getState().setTz(tz && zones.some((z) => z.code === tz) ? tz : zones[0].code);

  const density = prefs.density === "compact" ? "compact" : DEFAULTS.density;
  ui.setDensity(density);
  applyDensity(density);

  ui.setClockFormat(prefs.clock_format === "12h" ? "12h" : DEFAULTS.clock_format);

  const view = prefs.calendar_default_view as CalendarDefaultView | null | undefined;
  ui.setCalendarDefaultView(view && CALENDAR_VIEWS.includes(view) ? view : DEFAULTS.calendar_default_view);

  const landing = prefs.landing_page as LandingPage | null | undefined;
  // Migrate stored values that point at pages which no longer exist: the
  // page was renamed /repo-scripts -> /runner, and the separate Scripts
  // page was decommissioned in favour of Runner.
  const DEAD_LANDING_PAGES: Record<string, LandingPage> = {
    "/repo-scripts": "/runner",
    "/scripts": "/runner",
  };
  const resolvedLanding = (landing && DEAD_LANDING_PAGES[landing]) ?? landing;
  ui.setLandingPage(resolvedLanding && LANDING_PAGES.includes(resolvedLanding) ? resolvedLanding : DEFAULTS.landing_page);

  ui.setDefaultTeamId(prefs.default_team_id ?? DEFAULTS.default_team_id);
}

function sameZoneLists(a: ServerPreferences["timezones"], b: ServerPreferences["timezones"]): boolean {
  const za = a ?? [];
  const zb = b ?? [];
  if (za.length !== zb.length) return false;
  return za.every((z, i) => z.code === zb[i]?.code && z.label === zb[i]?.label && z.zone === zb[i]?.zone);
}

function sameSettings(a: ServerPreferences, b: ServerPreferences): boolean {
  const keys: (keyof ServerPreferences)[] = [
    "theme_id",
    "timezone",
    "density",
    "clock_format",
    "calendar_default_view",
    "landing_page",
    "default_team_id",
  ];
  return keys.every((key) => (a[key] ?? null) === (b[key] ?? null)) && sameZoneLists(a.timezones, b.timezones);
}

export default function PreferencesSync() {
  const username = useAuthStore((s) => s.username);
  const token = useAuthStore((s) => s.token);
  const { data: serverPrefs } = useServerPreferences(Boolean(token));
  const savePreferences = useSavePreferences();

  /** Set once the account's settings have been applied. Until then, local
   * changes are NOT pushed - otherwise the cached defaults of a fresh
   * browser would race the fetch and overwrite the real settings with
   * factory ones, which is the exact bug this component exists to fix. */
  const hydratedFor = useRef<string | null>(null);
  const lastSaved = useRef<ServerPreferences | null>(null);

  // A different account on this browser: clear the previous user's cached
  // settings before their theme has a chance to be attributed to (and
  // saved for) the new one.
  useEffect(() => {
    if (!username) return;
    if (readOwner() === username) return;
    writeOwner(username);
    if (hydratedFor.current !== username) applyServerPreferences({});
  }, [username]);

  useEffect(() => {
    if (!username || !serverPrefs || hydratedFor.current === username) return;
    applyServerPreferences(serverPrefs);
    lastSaved.current = readLocalPreferences();
    hydratedFor.current = username;
  }, [username, serverPrefs]);

  // Signing out has to clear the marker, otherwise signing back in skips
  // hydration and the browser cache silently becomes the source of truth.
  useEffect(() => {
    if (!token) {
      hydratedFor.current = null;
      lastSaved.current = null;
    }
  }, [token]);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | null = null;

    function scheduleSave() {
      if (!hydratedFor.current) return;
      const current = readLocalPreferences();
      if (lastSaved.current && sameSettings(current, lastSaved.current)) return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => {
        lastSaved.current = current;
        savePreferences.mutate(current, {
          onError: () => {
            // Let the next change try again rather than pretending this
            // one is safely stored on the server.
            lastSaved.current = null;
          },
        });
      }, SAVE_DEBOUNCE_MS);
    }

    const unsubscribers = [
      useThemeStore.subscribe(scheduleSave),
      useTimezoneStore.subscribe(scheduleSave),
      useUiPreferencesStore.subscribe(scheduleSave),
    ];
    return () => {
      if (timer) clearTimeout(timer);
      unsubscribers.forEach((unsubscribe) => unsubscribe());
    };
    // `savePreferences` is a stable mutation object from React Query.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Re-apply the theme after hydration in case the cached one differed -
  // `setTheme` already does this, but a preference that resolved to the
  // built-in default needs the inline overrides actively cleared.
  useEffect(() => {
    if (hydratedFor.current) applyTheme(useThemeStore.getState().themeId);
  }, [serverPrefs]);

  return null;
}
