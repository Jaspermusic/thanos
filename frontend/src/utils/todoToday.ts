/**
 * Shared "is this to-do due today?" logic.
 *
 * Extracted so the To-Do page's My Day list and the sidebar badge can
 * never disagree: a badge showing "3" next to a My Day list holding two
 * items is worse than no badge at all, and that is exactly what happens
 * when two copies of this rule drift apart.
 */
import { format, isValid, parseISO } from "date-fns";

import type { TodoItem } from "../types/todo";

/** The calendar day a deadline falls on, as `yyyy-MM-dd`, or null. */
export function deadlineDateKey(deadline: string | null): string | null {
  if (!deadline) {
    return null;
  }

  const parsed = parseISO(deadline);
  if (isValid(parsed)) {
    return format(parsed, "yyyy-MM-dd");
  }

  // Fall back to the leading date portion for any value date-fns can't
  // parse, so a malformed row degrades to "wrong bucket" rather than
  // throwing and blanking the whole list.
  return deadline.slice(0, 10) || null;
}

export function todayDateKey(): string {
  return format(new Date(), "yyyy-MM-dd");
}

/** To-dos due today that are still open. */
export function openTodayTodos(items: TodoItem[], today = todayDateKey()): TodoItem[] {
  return items.filter((item) => !item.done && deadlineDateKey(item.deadline) === today);
}
