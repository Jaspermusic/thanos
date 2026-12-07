import { create } from "zustand";
import { persist } from "zustand/middleware";

export type Density = "comfortable" | "compact";
export type ClockFormat = "24h" | "12h";
export type CalendarDefaultView = "dayGridMonth" | "timeGridWeek" | "listMonth";
export type LandingPage = "/" | "/calendar" | "/freezes" | "/recurring" | "/todo" | "/notes";
export const LANDING_PAGE_OPTIONS: { value: LandingPage; label: string }[] = [
  { value: "/", label: "Dashboard" },
  { value: "/calendar", label: "Calendar" },
  { value: "/freezes", label: "Freezes" },
  { value: "/recurring", label: "Release Trains" },
  { value: "/todo", label: "To-Do" },
  { value: "/notes", label: "Notes" },
];

/** Whether `value` is a landing page that still exists. Pages that were
 * removed (Scripts, Repo Scripts, Runner) can linger in localStorage or in
 * server-synced preferences from before their removal; those fall back to
 * the Dashboard rather than bouncing through a redirect. */
export function isLandingPage(value: unknown): value is LandingPage {
  return LANDING_PAGE_OPTIONS.some((option) => option.value === value);
}

export const CALENDAR_VIEW_OPTIONS: { value: CalendarDefaultView; label: string }[] = [
  { value: "dayGridMonth", label: "Month" },
  { value: "timeGridWeek", label: "Week" },
  { value: "listMonth", label: "List" },
];

interface UiPreferencesState {
  density: Density;
  clockFormat: ClockFormat;
  calendarDefaultView: CalendarDefaultView;
  landingPage: LandingPage;
  /** The team/application whose Calendar should load first - both right
   * after login (when the persisted last-viewed team from teamStore is
   * still unset) and any time the previously-selected team becomes invalid
   * (e.g. it was deleted, or this is a brand new browser). `null` means
   * "no preference" - fall back to the first team in the list, same as
   * before this setting existed. */
  defaultTeamId: number | null;
  setDensity: (d: Density) => void;
  setClockFormat: (f: ClockFormat) => void;
  setCalendarDefaultView: (v: CalendarDefaultView) => void;
  setLandingPage: (p: LandingPage) => void;
  setDefaultTeamId: (id: number | null) => void;
}

export const useUiPreferencesStore = create<UiPreferencesState>()(
  persist(
    (set) => ({
      density: "comfortable",
      clockFormat: "24h",
      calendarDefaultView: "dayGridMonth",
      landingPage: "/",
      defaultTeamId: null,
      setDensity: (density) => set({ density }),
      setClockFormat: (clockFormat) => set({ clockFormat }),
      setCalendarDefaultView: (calendarDefaultView) => set({ calendarDefaultView }),
      setLandingPage: (landingPage) => set({ landingPage }),
      setDefaultTeamId: (defaultTeamId) => set({ defaultTeamId }),
    }),
    {
      name: "thanos-ui-preferences",
      merge: (persisted, current) => {
        const stored = (persisted ?? {}) as Partial<UiPreferencesState>;
        return {
          ...current,
          ...stored,
          landingPage: isLandingPage(stored.landingPage) ? stored.landingPage : current.landingPage,
        };
      },
    }
  )
);

/** Applies the persisted density as a data-attribute on <html> so index.css
 * can scale spacing/typography app-wide via a single rem-based font-size
 * knob (see the `[data-density="compact"]` rule in index.css). Called both
 * at boot (pre-render, mirrors initTheme) and whenever the setting changes. */
export function applyDensity(density: Density): void {
  document.documentElement.dataset.density = density;
}

export function initDensity(): void {
  try {
    const raw = localStorage.getItem("thanos-ui-preferences");
    if (!raw) return;
    const parsed = JSON.parse(raw) as { state?: { density?: Density } };
    if (parsed.state?.density) applyDensity(parsed.state.density);
  } catch {
    // Corrupt/missing localStorage entry - keep default comfortable density.
  }
}
