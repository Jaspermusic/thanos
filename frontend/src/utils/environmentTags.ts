import type { CSSProperties } from "react";
import { DEFAULT_ENVIRONMENT_TAGS, type EnvironmentTag } from "../types";

const FALLBACK_COLOR = "#6b8caf";
const DEFAULT_TEXT = "#f5f7fa";
const DARK_TEXT = "#1c1f24";

function normalizeHex(color: string | undefined): string {
  return color && /^#[0-9a-fA-F]{6}$/.test(color) ? color.toLowerCase() : FALLBACK_COLOR;
}

function rgba(hex: string, alpha: number): string {
  const normalized = normalizeHex(hex).slice(1);
  const r = Number.parseInt(normalized.slice(0, 2), 16);
  const g = Number.parseInt(normalized.slice(2, 4), 16);
  const b = Number.parseInt(normalized.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

export function environmentTextColor(hex: string): string {
  const normalized = normalizeHex(hex).slice(1);
  const r = Number.parseInt(normalized.slice(0, 2), 16);
  const g = Number.parseInt(normalized.slice(2, 4), 16);
  const b = Number.parseInt(normalized.slice(4, 6), 16);
  const luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
  return luminance > 0.62 ? DARK_TEXT : DEFAULT_TEXT;
}

export function resolveEnvironmentTag(name: string, tags?: EnvironmentTag[]): EnvironmentTag {
  const ordered = tags && tags.length > 0 ? tags : DEFAULT_ENVIRONMENT_TAGS;
  const exact = ordered.find((tag) => tag.name === name);
  if (exact) return exact;
  const fallback = DEFAULT_ENVIRONMENT_TAGS.find((tag) => tag.name === name);
  if (fallback) return fallback;
  return { id: 0, name, color: FALLBACK_COLOR, position: 9999, created_at: "" };
}

export function mergeEnvironmentTags(tags: EnvironmentTag[] | undefined, names: string[]): EnvironmentTag[] {
  const base = (tags && tags.length > 0 ? tags : DEFAULT_ENVIRONMENT_TAGS).slice().sort((a, b) => a.position - b.position || a.name.localeCompare(b.name));
  const seen = new Set(base.map((tag) => tag.name));
  const extras = [...new Set(names)]
    .filter((name) => name && !seen.has(name))
    .sort((a, b) => a.localeCompare(b))
    .map((name, index) => ({ ...resolveEnvironmentTag(name, tags), position: base.length + index }));
  return [...base, ...extras];
}

export function environmentChipStyle(color: string): CSSProperties {
  const normalized = normalizeHex(color);
  return {
    backgroundColor: rgba(normalized, 0.2),
    border: `1px solid ${rgba(normalized, 0.5)}`,
    color: environmentTextColor(normalized),
  };
}

export function environmentDotStyle(color: string): CSSProperties {
  return { backgroundColor: normalizeHex(color) };
}

export function environmentEventStyle(color: string): Pick<CSSProperties, "backgroundColor" | "borderColor" | "color"> {
  const normalized = normalizeHex(color);
  return {
    backgroundColor: normalized,
    borderColor: normalized,
    color: environmentTextColor(normalized),
  };
}

export function orderedEnvironmentOptions(tags: EnvironmentTag[] | undefined, current?: string): EnvironmentTag[] {
  return mergeEnvironmentTags(tags, current ? [current] : []);
}
