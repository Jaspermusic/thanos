/**
 * Remembers which note / to-do list / task was open, so leaving the page
 * (e.g. to the Calendar) and coming back resumes exactly where you were
 * instead of jumping to the first item. Values are only hints: callers must
 * validate them against the data they just loaded, because the item may have
 * been deleted (or belong to a different account on a shared browser).
 */

export const LAST_NOTE_KEY = "thanos-last-note";
export const LAST_TODO_VIEW_KEY = "thanos-last-todo-view";
export const LAST_TODO_TASK_KEY = "thanos-last-todo-task";

export function readLastSelection(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function readLastSelectionId(key: string): number | null {
  const raw = readLastSelection(key);
  if (raw === null || raw.trim() === "") return null;
  const id = Number(raw);
  return Number.isInteger(id) && id > 0 ? id : null;
}

export function writeLastSelection(key: string, value: string | number | null): void {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, String(value));
  } catch {
    // Storage full/disabled - resuming is a convenience, never an error.
  }
}
