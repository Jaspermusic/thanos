/**
 * Runtime UI configuration loader.
 *
 * Thanos's entire visual theme (colors, key font sizes) is designed to be
 * tweakable by editing `public/ui-config.json` and refreshing the browser -
 * no rebuild required, since it's served as a static asset and fetched once
 * at startup, then applied as CSS custom properties on the document root.
 *
 * Why this works: every Tailwind color utility in this app (bg-thanos-arc,
 * text-thanos-text-dim, border-thanos-border, ...) is generated from the
 * `@theme` block in index.css, which itself just declares CSS variables
 * (--color-thanos-arc, etc.). Setting the *same* variable name here, as an
 * inline style on <html>, overrides the stylesheet-declared value because
 * inline styles win the CSS specificity/cascade - so every utility class
 * that already exists anywhere in the app picks up the new color for free.
 *
 * Font sizes work the same way via a small set of dedicated --cfg-font-*
 * variables consumed directly in index.css (see the "root font-size knob"
 * comment there) plus a couple of targeted overrides (calendar event title,
 * freeze badge, nav item, page heading).
 *
 * Adding a new configurable knob later: pick (or invent) a CSS variable
 * name, reference it with a fallback in index.css (e.g.
 * `font-size: var(--cfg-font-my-thing, 1rem);`), add the matching key to
 * ui-config.json, and map it below in `applyUiConfig()`. That's the whole
 * pattern - see PROJECT_CONTEXT.md for a worked example.
 */

export interface ThemeColors {
  background: string;
  panel: string;
  panelLight: string;
  border: string;
  accent: string;
  accentDim: string;
  gold: string;
  red: string;
  green: string;
  text: string;
  textDim: string;
  freezeProd: string;
  freezeCert: string;
}

interface UiConfig {
  colors?: Partial<ThemeColors>;
  fontSizes?: Partial<{
    root: string;
    pageHeading: string;
    navItem: string;
    calendarEventTitle: string;
    freezeBadge: string;
  }>;
}

export const COLOR_VAR_MAP: Record<string, string> = {
  background: "--color-thanos-bg",
  panel: "--color-thanos-panel",
  panelLight: "--color-thanos-panel-light",
  border: "--color-thanos-border",
  accent: "--color-thanos-arc",
  accentDim: "--color-thanos-arc-dim",
  gold: "--color-thanos-gold",
  red: "--color-thanos-red",
  green: "--color-thanos-green",
  text: "--color-thanos-text",
  textDim: "--color-thanos-text-dim",
  freezeProd: "--color-thanos-freeze-prod",
  freezeCert: "--color-thanos-freeze-cert",
};

const FONT_VAR_MAP: Record<string, string> = {
  root: "--cfg-font-root",
  pageHeading: "--cfg-font-heading",
  navItem: "--cfg-font-nav",
  calendarEventTitle: "--cfg-font-calendar-event",
  freezeBadge: "--cfg-font-freeze-badge",
};

const HEX_OR_LENGTH_RE = /^[#a-zA-Z0-9().,%\s-]+$/;

/** Fetches /ui-config.json (best-effort) and applies it as CSS variables on
 * <html>. Never throws - any failure (missing file, bad JSON, bad value)
 * just leaves the built-in index.css defaults in place. Safe to call once
 * at app startup before the first render. */
export async function applyUiConfig(): Promise<void> {
  try {
    const res = await fetch("/ui-config.json", { cache: "no-store" });
    if (!res.ok) return;
    const config = (await res.json()) as UiConfig;
    const root = document.documentElement.style;

    for (const [key, cssVar] of Object.entries(COLOR_VAR_MAP)) {
      const value = config.colors?.[key as keyof UiConfig["colors"]];
      if (typeof value === "string" && HEX_OR_LENGTH_RE.test(value)) {
        root.setProperty(cssVar, value);
      }
    }
    for (const [key, cssVar] of Object.entries(FONT_VAR_MAP)) {
      const value = config.fontSizes?.[key as keyof UiConfig["fontSizes"]];
      if (typeof value === "string" && HEX_OR_LENGTH_RE.test(value)) {
        root.setProperty(cssVar, value);
      }
    }
  } catch {
    // Deliberately swallowed - see docstring above.
  }
}
