import { create } from "zustand";
import { persist } from "zustand/middleware";
import { COLOR_VAR_MAP, type ThemeColors } from "../config/uiConfig";

export type ThemeMode = "dark" | "light";

export interface ThemePreset {
  id: string;
  name: string;
  mode: ThemeMode;
  colors: ThemeColors;
}

/** Every preset a user can pick from Settings > Appearance. "jetbrains-dark" is the
 * built-in default and deliberately left unapplied at runtime (see
 * `applyTheme` below) so it never fights with a hand-edited
 * `public/ui-config.json` - it just falls back to whatever index.css /
 * ui-config.json already resolved to. Every other preset fully overrides
 * all thirteen color variables so switching themes always gives a
 * consistent, fully-themed result regardless of what's in ui-config.json. */
export const THEMES: ThemePreset[] = [
  {
    id: "jetbrains-dark",
    name: "JetBrains Dark",
    mode: "dark",
    colors: {
      background: "#1c1c20",
      panel: "#222326",
      panelLight: "#2a2b2f",
      border: "#37383c",
      accent: "#6b8caf",
      accentDim: "#435264",
      gold: "#c9973f",
      red: "#c1565f",
      green: "#4f9e7a",
      text: "#d3d4d8",
      textDim: "#8c8d92",
      freezeProd: "#b25560",
      freezeCert: "#8f6bb0",
    },
  },
  {
    id: "jetbrains-light",
    name: "JetBrains Light",
    mode: "light",
    colors: {
      background: "#f4f5f7",
      panel: "#ffffff",
      panelLight: "#eceef1",
      border: "#d7d9dd",
      accent: "#5f83a8",
      accentDim: "#c3d3e0",
      gold: "#a9761f",
      red: "#b03040",
      green: "#2f7d55",
      text: "#1f2023",
      textDim: "#6b6c70",
      freezeProd: "#b25560",
      freezeCert: "#8f6bb0",
    },
  },
  {
    id: "dracula",
    name: "Dracula",
    mode: "dark",
    colors: {
      background: "#282a36",
      panel: "#2f3242",
      panelLight: "#383a4a",
      border: "#44475a",
      accent: "#bd93f9",
      accentDim: "#6272a4",
      gold: "#f1fa8c",
      red: "#ff5555",
      green: "#50fa7b",
      text: "#f8f8f2",
      textDim: "#a4a6c4",
      freezeProd: "#ff5555",
      freezeCert: "#8be9fd",
    },
  },
  {
    id: "nord",
    name: "Nord",
    mode: "dark",
    colors: {
      background: "#2e3440",
      panel: "#3b4252",
      panelLight: "#434c5e",
      border: "#4c566a",
      accent: "#88c0d0",
      accentDim: "#5e81ac",
      gold: "#ebcb8b",
      red: "#bf616a",
      green: "#a3be8c",
      text: "#eceff4",
      textDim: "#9aa5b1",
      freezeProd: "#bf616a",
      freezeCert: "#b48ead",
    },
  },
  {
    id: "solarized-light",
    name: "Solarized Light",
    mode: "light",
    colors: {
      background: "#fdf6e3",
      panel: "#eee8d5",
      panelLight: "#fdf6e3",
      border: "#d3cbb7",
      accent: "#268bd2",
      accentDim: "#c9dbe8",
      gold: "#b58900",
      red: "#dc322f",
      green: "#859900",
      text: "#073642",
      textDim: "#657b83",
      freezeProd: "#dc322f",
      freezeCert: "#6c71c4",
    },
  },
  {
    id: "gruvbox-dark",
    name: "Gruvbox Dark",
    mode: "dark",
    colors: {
      background: "#282828",
      panel: "#32302f",
      panelLight: "#3c3836",
      border: "#504945",
      accent: "#d79921",
      accentDim: "#7c6f64",
      gold: "#fabd2f",
      red: "#fb4934",
      green: "#b8bb26",
      text: "#ebdbb2",
      textDim: "#a89984",
      freezeProd: "#fb4934",
      freezeCert: "#d3869b",
    },
  },
  {
    id: "one-dark",
    name: "One Dark",
    mode: "dark",
    colors: {
      background: "#282c34",
      panel: "#2f333c",
      panelLight: "#3b3f4b",
      border: "#4b515d",
      accent: "#61afef",
      accentDim: "#3b5773",
      gold: "#e5c07b",
      red: "#e06c75",
      green: "#98c379",
      text: "#dcdfe4",
      textDim: "#7f848e",
      freezeProd: "#e06c75",
      freezeCert: "#c678dd",
    },
  },
  {
    id: "thanos",
    name: "Thanos",
    mode: "dark",
    // Infinity-Gauntlet inspired: deep purple/violet surfaces with a warm
    // Infinity Stone gold accent - a distinct, deliberately dramatic option
    // alongside the more neutral JetBrains-derived presets above.
    colors: {
      background: "#1a1025",
      panel: "#241531",
      panelLight: "#2e1c3e",
      border: "#4a2d63",
      accent: "#9b59e0",
      accentDim: "#5c3a7a",
      gold: "#e0a94a",
      red: "#c1465f",
      green: "#4f9e7a",
      text: "#e8e0f0",
      textDim: "#a691bd",
      freezeProd: "#c1465f",
      freezeCert: "#9b59e0",
    },
  },
];

export function getTheme(id: string): ThemePreset {
  return THEMES.find((t) => t.id === id) ?? THEMES[0];
}

/** Applies a theme's colors as inline CSS variables on <html>, the same
 * mechanism `applyUiConfig` uses (see config/uiConfig.ts) - so it wins over
 * the stylesheet defaults for every utility class app-wide. Picking the
 * built-in default ("jetbrains-dark") clears any inline overrides a
 * previously-selected theme left behind, falling back to whatever
 * ui-config.json/index.css already resolved to - it must actively remove
 * those properties (not just skip setting new ones), otherwise switching
 * *back* to JetBrains Dark from another theme in the same session leaves
 * the old theme's colors showing until a full page reload wipes the
 * inline style attribute clean. */
export function applyTheme(id: string): void {
  document.documentElement.dataset.themeMode = getTheme(id).mode;
  const root = document.documentElement.style;
  if (id === "jetbrains-dark") {
    for (const cssVar of Object.values(COLOR_VAR_MAP)) {
      root.removeProperty(cssVar);
    }
    return;
  }
  const theme = getTheme(id);
  for (const [key, cssVar] of Object.entries(COLOR_VAR_MAP)) {
    const value = theme.colors[key as keyof ThemeColors];
    if (value) root.setProperty(cssVar, value);
  }
}

interface ThemeState {
  themeId: string;
  setTheme: (id: string) => void;
}

export const useThemeStore = create<ThemeState>()(
  persist(
    (set) => ({
      themeId: "jetbrains-dark",
      setTheme: (id) => {
        applyTheme(id);
        set({ themeId: id });
      },
    }),
    { name: "thanos-theme" }
  )
);

/** Re-applies whatever theme was last persisted, before React's first
 * render (mirrors `applyUiConfig`'s "no flash of the wrong theme" timing in
 * main.tsx). Reads localStorage directly rather than going through the
 * store/hook, since this must run synchronously pre-render. */
export function initTheme(): void {
  try {
    const raw = localStorage.getItem("thanos-theme");
    if (!raw) return;
    const parsed = JSON.parse(raw) as { state?: { themeId?: string } };
    const id = parsed.state?.themeId;
    if (id) applyTheme(id);
  } catch {
    // Corrupt/missing localStorage entry - just keep the built-in default.
  }
}
