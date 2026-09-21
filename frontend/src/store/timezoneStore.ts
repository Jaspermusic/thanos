import { create } from "zustand";
import { persist } from "zustand/middleware";
import { formatInTimeZone } from "date-fns-tz";
import { parseServerDate } from "../utils/serverDate";

export interface TimezoneEntry {
  /** Short slug shown in the bar and stored as the "active" pointer -
   * user-chosen, not from any fixed list, so anyone anywhere can add
   * whichever zone matters to them. */
  code: string;
  label: string;
  /** IANA zone name, e.g. "Asia/Kolkata". */
  zone: string;
}

/** Starting point for a brand-new account (or one from before this was
 * customisable) - not a hard limit. Every one of these can be renamed or
 * removed once the user has at least one zone left. */
export const DEFAULT_ZONES: TimezoneEntry[] = [
  { code: "IST", label: "India (IST)", zone: "Asia/Kolkata" },
  { code: "CT", label: "US Central (CT)", zone: "America/Chicago" },
  { code: "UTC", label: "UTC", zone: "UTC" },
  { code: "KRK", label: "Krakow (CET)", zone: "Europe/Warsaw" },
];

interface TimezoneState {
  zones: TimezoneEntry[];
  /** The code of whichever zone is currently active/default. */
  tz: string;
  setTz: (tz: string) => void;
  setZones: (zones: TimezoneEntry[]) => void;
}

export const useTimezoneStore = create<TimezoneState>()(
  persist(
    (set) => ({
      zones: DEFAULT_ZONES,
      tz: "IST",
      setTz: (tz) => set({ tz }),
      setZones: (zones) => set({ zones }),
    }),
    { name: "thanos-timezone" }
  )
);

/** Look up a zone by code, falling back to the first configured zone (and
 * finally the built-in default) so a stale/deleted code never crashes a
 * render - it just quietly shows a different, still-valid zone. */
export function resolveZone(zones: TimezoneEntry[], code: string): TimezoneEntry {
  return zones.find((z) => z.code === code) ?? zones[0] ?? DEFAULT_ZONES[0];
}

/** The zone entry currently selected as active/default, resolved against
 * this user's own configured list. */
export function useActiveTimezone(): TimezoneEntry {
  const zones = useTimezoneStore((s) => s.zones);
  const tz = useTimezoneStore((s) => s.tz);
  return resolveZone(zones, tz);
}

/** Format an ISO/Date value in the given IANA zone. Falls back to the
 * browser locale format if parsing fails. */
export function formatTz(value: string | Date, zone: string, fmt = "MMM d, yyyy HH:mm"): string {
  // String inputs come from the API, where SQLite DateTime columns
  // serialise as *naive* UTC ("...T14:05:19" with no Z). `new Date()` reads
  // those as local time, so every timestamp was double-shifted before being
  // rendered in the selected zone. parseServerDate adds the missing Z and
  // leaves already-zoned values (e.g. APScheduler's next_run_at) alone.
  const date = typeof value === "string" ? parseServerDate(value) : value;
  if (Number.isNaN(date.getTime())) return String(value);
  return formatInTimeZone(date, zone, fmt);
}

