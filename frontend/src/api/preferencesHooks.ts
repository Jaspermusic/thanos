import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";

/** The preference set the server stores per user. Every field is optional:
 * a user who has never opened Settings has an empty object, and a PATCH
 * only sends what actually changed. */
export interface ServerPreferences {
  theme_id?: string | null;
  timezone?: string | null;
  timezones?: { code: string; label: string; zone: string }[] | null;
  density?: string | null;
  clock_format?: string | null;
  calendar_default_view?: string | null;
  landing_page?: string | null;
  default_team_id?: number | null;
}

export function useServerPreferences(enabled: boolean) {
  return useQuery({
    queryKey: ["preferences"],
    queryFn: async () => (await api.get<ServerPreferences>("/auth/me/preferences")).data,
    enabled,
    // Preferences change rarely and only from this browser's own Settings
    // page, so there is nothing to gain from re-fetching them on every
    // window focus - and a refetch that lands mid-edit would fight the
    // local store.
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: 1,
  });
}

export function useSavePreferences() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: ServerPreferences) =>
      (await api.patch<ServerPreferences>("/auth/me/preferences", payload)).data,
    onSuccess: (data) => qc.setQueryData(["preferences"], data),
  });
}
