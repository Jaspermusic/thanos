/**
 * Mapping freeze windows onto calendar days.
 *
 * Two things make this subtler than it looks, and both used to be wrong:
 *
 * 1. Freeze timestamps arrive as *naive UTC* strings ("2026-09-08T23:59:00",
 *    no `Z`). Passing those straight to `new Date()` makes the browser read
 *    them as local time, so every window silently shifted by the viewer's UTC
 *    offset. In IST that made a freeze ending 2026-09-08T23:59Z - which is
 *    05:29 on the 9th locally - stop showing at the 8th. Always go through
 *    `parseServerDate`.
 *
 * 2. A calendar day is not reliably 86_400_000 ms long. On DST transition
 *    days it is 23 or 25 hours, so stepping "+1 day" by adding 24h either
 *    skips a day or lands back on the same one (which previously stalled the
 *    day-walk and truncated the window). Day boundaries are therefore always
 *    derived from the *calendar* date in the target zone.
 *
 * Every surface - the day-cell badges, the day detail modal and the entry
 * modal - now shares `freezeCoversDay`, so a day that shows a badge is
 * guaranteed to list at least one window when opened. They used to disagree
 * on windows ending exactly at midnight, producing badges that opened an
 * empty "No active freeze windows on this day" modal.
 */

import { addDays, format, parseISO } from "date-fns";
import { formatInTimeZone, fromZonedTime } from "date-fns-tz";
import { parseServerDate } from "./serverDate";

/** The shape this module needs; the full FreezeWindow type is a superset. */
export interface FreezeLike {
  start_at: string;
  end_at: string;
  environment: string;
}

/**
 * Upper bound on how many days one window may span while building the badge
 * map. Generous enough for any real freeze (the longest are multi-week
 * holiday freezes) while guaranteeing the walk terminates.
 */
const MAX_FREEZE_DAYS = 400;

/** The next calendar date, as a `yyyy-MM-dd` key. DST-safe: this is calendar
 * arithmetic on the date itself, never an addition of 24 hours. */
export function nextDayKey(dateStr: string): string {
  return format(addDays(parseISO(dateStr), 1), "yyyy-MM-dd");
}

/**
 * Half-open `[start, end)` instants of a calendar day in `zone`.
 *
 * The end is the *next* calendar day's midnight rather than start + 24h, so
 * 23- and 25-hour DST days measure correctly.
 */
export function zonedDayBounds(dateStr: string, zone: string): { start: number; end: number } {
  return {
    start: fromZonedTime(`${dateStr}T00:00:00`, zone).getTime(),
    end: fromZonedTime(`${nextDayKey(dateStr)}T00:00:00`, zone).getTime(),
  };
}

/**
 * Does `freeze` overlap the calendar day `dateStr` as seen from `zone`?
 *
 * The window is treated as half-open `[start, end)`: one ending exactly at
 * midnight belongs to the day that just finished, not the one starting. A
 * zero-length window is still shown on the day that contains it.
 */
export function freezeCoversDay(freeze: FreezeLike, dateStr: string, zone: string): boolean {
  const start = parseServerDate(freeze.start_at).getTime();
  const end = parseServerDate(freeze.end_at).getTime();
  // A malformed or inverted window would otherwise paint the whole grid.
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return false;

  const day = zonedDayBounds(dateStr, zone);
  if (start === end) return start >= day.start && start < day.end;
  return start < day.end && end > day.start;
}

/** Every window overlapping `dateStr`, in start order. */
export function freezesOnDay<T extends FreezeLike>(freezes: T[], dateStr: string | null, zone: string): T[] {
  if (!dateStr) return [];
  return freezes
    .filter((freeze) => freezeCoversDay(freeze, dateStr, zone))
    .sort((a, b) => parseServerDate(a.start_at).getTime() - parseServerDate(b.start_at).getTime());
}

/**
 * `yyyy-MM-dd` -> the set of environments frozen that day, for the day-cell
 * badges. Walks each window day by day from the day it starts in `zone`.
 */
export function buildFreezeDayMap(freezes: FreezeLike[], zone: string): Map<string, Set<string>> {
  const map = new Map<string, Set<string>>();

  for (const freeze of freezes) {
    const start = parseServerDate(freeze.start_at).getTime();
    const end = parseServerDate(freeze.end_at).getTime();
    if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) continue;

    let dayKey = formatInTimeZone(new Date(start), zone, "yyyy-MM-dd");
    for (let guard = 0; guard < MAX_FREEZE_DAYS; guard++) {
      if (!freezeCoversDay(freeze, dayKey, zone)) break;
      let envs = map.get(dayKey);
      if (!envs) {
        envs = new Set<string>();
        map.set(dayKey, envs);
      }
      envs.add(freeze.environment);
      dayKey = nextDayKey(dayKey);
    }
  }

  return map;
}
