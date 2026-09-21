/**
 * Global runtime settings (admin only).
 *
 * The backend hands back a machine-readable description of every field
 * alongside the values, so the Settings page renders its editor from the
 * spec rather than from a hardcoded list of controls. Adding a knob to
 * `AppSettings` on the backend makes it editable here with no change to
 * this file or the page.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";

export type SettingKind = "boolean" | "integer" | "number" | "string" | "string_list" | "map";

export interface SettingFieldSpec {
  name: string;
  kind: SettingKind;
  default: unknown;
  description: string;
  minimum: number | null;
  maximum: number | null;
}

export interface AppSettingsPayload {
  settings: Record<string, unknown>;
  /** Only the keys explicitly set - lets the UI mark customised values. */
  overrides: Record<string, unknown>;
  fields: SettingFieldSpec[];
  features: {
    all: string[];
    enabled: string[];
    /** Anything absent here is fixed by deployment mode; render read-only. */
    overridable: string[];
    defaults: string[];
  };
  mode: "server" | "local";
}

const SETTINGS_KEY = ["app-settings"];

export function useAppSettings(enabled = true) {
  return useQuery({
    queryKey: SETTINGS_KEY,
    queryFn: async () => (await api.get<AppSettingsPayload>("/settings")).data,
    enabled,
  });
}

/**
 * Invalidate everything a settings change can affect.
 *
 * `["system", "config"]` is the critical one: `useDeploymentConfig` is
 * cached with `staleTime: Infinity` (the deployment mode genuinely never
 * changes), so without an explicit invalidation a feature toggle would
 * not take effect until the tab was reloaded. The broad invalidations
 * cover the knobs that feed poll intervals and page sizes.
 */
function useSettingsInvalidation() {
  const qc = useQueryClient();
  return (payload: AppSettingsPayload) => {
    qc.setQueryData(SETTINGS_KEY, payload);
    qc.invalidateQueries({ queryKey: ["system", "config"] });
    qc.invalidateQueries({ queryKey: ["freezes"] });
    qc.invalidateQueries({ queryKey: ["audit"] });
  };
}

export function useUpdateAppSettings() {
  const onDone = useSettingsInvalidation();
  return useMutation({
    // `null` clears a key's override and restores its default.
    mutationFn: async (patch: Record<string, unknown>) =>
      (await api.patch<AppSettingsPayload>("/settings", patch)).data,
    onSuccess: onDone,
  });
}

export function useResetAppSettings() {
  const onDone = useSettingsInvalidation();
  return useMutation({
    mutationFn: async () => (await api.post<AppSettingsPayload>("/settings/reset")).data,
    onSuccess: onDone,
  });
}
