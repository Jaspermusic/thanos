/**
 * The API serialises timestamps from SQLite DateTime columns, which round-trip
 * as *naive* datetimes - the value is UTC, but the JSON carries no `Z` and no
 * offset (e.g. "2026-07-30T14:05:19.576224").
 *
 * `new Date()` interprets a bare ISO date-time like that as **local** time, so
 * every rendered timestamp silently drifts by the viewer's UTC offset - a note
 * saved a second ago reads "about 6 hours ago" in IST. Appending the missing
 * `Z` restores the intended meaning.
 */
export function parseServerDate(value: string): Date {
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/.test(value);
  return new Date(hasZone ? value : `${value}Z`);
}
