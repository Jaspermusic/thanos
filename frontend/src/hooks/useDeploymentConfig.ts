import { useQuery } from "@tanstack/react-query";
import axios from "axios";

/**
 * The shape returned by `GET /api/system/config`. This is the frontend's
 * single source of truth for which deployment mode is active and which
 * features are enabled. The frontend never maintains its own copy of the
 * feature matrix — it always defers to what the backend says here.
 */
export interface UiConfig {
  system_poll_seconds: number;
  freeze_poll_seconds: number;
  query_stale_seconds: number;
  audit_page_size: number;
  calendar_days_back: number;
  calendar_days_ahead: number;
  freezes_days_back: number;
  freezes_days_ahead: number;
  runner_history_limit: number;
}

export interface DeploymentConfig {
  mode: "server" | "local";
  features: string[];
  app_name: string;
  app_tagline: string;
  support_email: string;
  environment: string;
  ui: UiConfig;
}

/** Mirrors the backend defaults in app/schemas/app_settings.py, used only
 * while the config request is in flight so callers always get a usable
 * number instead of `undefined`. */
export const UI_CONFIG_FALLBACK: UiConfig = {
  system_poll_seconds: 60,
  freeze_poll_seconds: 300,
  query_stale_seconds: 15,
  audit_page_size: 200,
  calendar_days_back: 60,
  calendar_days_ahead: 120,
  freezes_days_back: 365,
  freezes_days_ahead: 365,
  runner_history_limit: 20,
};

/**
 * The feature flags the backend can report. Using a plain string union
 * (not an enum) keeps the type lightweight and avoids importing an enum
 * just to pass a string literal.
 *
 * The first four are structural - local mode cannot support them because
 * there is only one account. The rest are optional sections that an admin
 * can switch on and off at runtime from the Settings page.
 */
export type Feature =
  | "user_management"
  | "teams"
  | "audit_log"
  | "sharing"
  | "freezes"
  | "runner"
  | "notes"
  | "todo"
  | "release_trains";

/**
 * Fetches and caches the deployment config from `GET /api/system/config`.
 *
 * This endpoint is **unauthenticated** — it returns the same static
 * payload regardless of who (or whether anyone) is logged in, so it is
 * safe to call from the login page and from any component that renders
 * before a token exists.
 *
 * `staleTime: Infinity` because the config changes only when an admin
 * saves the Settings page, which is rare and happens in this same tab.
 * The settings mutation invalidates this query directly, so a change is
 * picked up immediately without polling for it on every page. A reload
 * re-fetches it naturally too (the QueryClient is created fresh on every
 * full load).
 *
 * We use a bare axios.get (no auth interceptor) so the request never
 * carries — or needs — a token.
 */
export function useDeploymentConfig() {
  return useQuery({
    queryKey: ["system", "config"],
    queryFn: async () => (await axios.get<DeploymentConfig>("/api/system/config")).data,
    staleTime: Infinity,
    gcTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: 2,
  });
}

/**
 * Returns `true` when the given feature is present in the backend's
 * `features` array.
 *
 * While the config request is still in flight we answer `true`, i.e. we
 * assume server mode. That is deliberate and is the *opposite* of the
 * instinctive "deny until proven" default, because these flags do not
 * guard access — the backend already refuses disabled features with a 404
 * regardless of what the UI believes. What they actually do is decide
 * whether team-scoped behaviour applies, and answering `false` too early
 * changes behaviour in server mode on every single page load: CalendarPage
 * derives `canEdit = teamsEnabled ? selectedTeam.can_edit : true`, so a
 * momentary `false` hands every viewer edit affordances and fires an
 * extra unscoped calendar query that is immediately superseded.
 *
 * Defaulting to enabled makes server mode - the overwhelmingly common
 * case - behave exactly as it did before feature flags existed. The cost
 * is that a local deployment may show team UI for the few milliseconds
 * before the config arrives, which is cosmetic and self-correcting.
 */
export function useFeature(feature: Feature): boolean {
  const { data } = useDeploymentConfig();
  if (!data) return true;
  return data.features.includes(feature);
}

/** Convenience: `true` when the backend is running in local (single-user) mode. */
export function useIsLocalMode(): boolean {
  const { data } = useDeploymentConfig();
  return data?.mode === "local";
}

/** The runtime-tunable frontend knobs, with defaults while loading. */
export function useUiConfig(): UiConfig {
  const { data } = useDeploymentConfig();
  return data?.ui ?? UI_CONFIG_FALLBACK;
}

/** Branding: whatever the operator set in Settings. */
export function useBranding(): { name: string; tagline: string; supportEmail: string } {
  const { data } = useDeploymentConfig();
  return {
    name: data?.app_name || "Thanos",
    tagline: data?.app_tagline ?? "",
    supportEmail: data?.support_email ?? "",
  };
}
