import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { UI_CONFIG_FALLBACK, useFeature, useUiConfig } from "../hooks/useDeploymentConfig";
import { useAuthStore } from "../store/authStore";
import { api, SLOW_REQUEST_TIMEOUT_MS } from "./client";
import type {
  AuditLogEntry,
  CalendarEntry,
  EnvironmentTag,
  EnvironmentTagCreate,
  EnvironmentTagReorderItem,
  EnvironmentTagUpdate,
  FreezeSyncStatus,
  FreezeWindow,
  Occurrence,
  OverrideIn,
  RecurringTask,
  RecurringTaskCreate,
  RecurringTaskUpdate,
  Task,
  TaskCreate,
  TaskReorderItem,
  TaskUpdate,
  Team,
  TeamCreate,
  TeamMemberCreate,
  TeamMemberOut,
  TeamMemberUpdate,
  TeamUpdate,
  Token,
  UserOut,
} from "../types";

// ---- auth ----
export async function login(username: string, password: string): Promise<Token> {
  const form = new URLSearchParams();
  form.set("username", username);
  form.set("password", password);
  const { data } = await api.post<Token>("/auth/login", form, {
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
  });
  return data;
}

export function useUsers() {
  return useQuery({ queryKey: ["users"], queryFn: async () => (await api.get<UserOut[]>("/auth/users")).data });
}

export function useCreateUser() {
  const qc = useQueryClient();
  return useMutation({
    // No role: every account is created as a viewer and edit rights are
    // granted per application on the Users page. The server ignores
    // anything else, so sending one would only be misleading.
    mutationFn: async (payload: { username: string; password: string }) =>
      (await api.post<UserOut>("/auth/users", payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["users"] }),
  });
}

export function useUpdateUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: { username?: string; password?: string; is_active?: boolean } }) =>
      (await api.patch<UserOut>(`/auth/users/${id}`, payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["users"] }),
  });
}

export function useChangeOwnPassword() {
  return useMutation({
    mutationFn: async (payload: { current_password: string; new_password: string }) =>
      (await api.patch<{ user: UserOut; access_token: string }>("/auth/me/password", payload)).data,
    onSuccess: (data) => {
      // The backend invalidates all existing sessions when the password
      // changes, so if we don't adopt the fresh token here the very next
      // API call would 401 and force a logout.
      const { setSession } = useAuthStore.getState();
      setSession(data.access_token, data.user.username, data.user.role);
    },
  });
}

export function useDeleteUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      await api.delete(`/auth/users/${id}`);
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["users"] }),
  });
}

function invalidateReleaseOps(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["tasks"] });
  qc.invalidateQueries({ queryKey: ["recurring"] });
  qc.invalidateQueries({ queryKey: ["calendar"] });
  qc.invalidateQueries({ queryKey: ["environment-tags"] });
}

// ---- environment tags ----
export function useEnvironmentTags() {
  return useQuery({
    queryKey: ["environment-tags"],
    queryFn: async () => (await api.get<EnvironmentTag[]>("/environment-tags")).data,
  });
}

export function useCreateEnvironmentTag() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: EnvironmentTagCreate) => (await api.post<EnvironmentTag>("/environment-tags", payload)).data,
    onSuccess: () => invalidateReleaseOps(qc),
  });
}

export function useUpdateEnvironmentTag() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: EnvironmentTagUpdate }) =>
      (await api.patch<EnvironmentTag>(`/environment-tags/${id}`, payload)).data,
    onSuccess: () => invalidateReleaseOps(qc),
  });
}

export function useReorderEnvironmentTags() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: EnvironmentTagReorderItem[]) =>
      (await api.put<EnvironmentTag[]>("/environment-tags/reorder", payload)).data,
    onSuccess: () => invalidateReleaseOps(qc),
  });
}

export function useDeleteEnvironmentTag() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/environment-tags/${id}`),
    onSuccess: () => invalidateReleaseOps(qc),
  });
}

// ---- tasks ----
export function useCreateTask() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TaskCreate) => (await api.post<Task>("/tasks", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

export function useUpdateTask() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: TaskUpdate }) =>
      (await api.patch<Task>(`/tasks/${id}`, payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

export function useReorderTasks() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TaskReorderItem[]) => (await api.put<Task[]>("/tasks/reorder", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

/** Sets the display order of one calendar day across *both* one-off tasks
 * and release train occurrences. Release trains have no task id, so this
 * takes the opaque entry refs the calendar already hands out rather than
 * the numeric ids `useReorderTasks` expects. */
export function useReorderCalendarDay() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: { date: string; refs: string[] }) =>
      (await api.put<{ ok: boolean }>("/calendar/reorder", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
      qc.invalidateQueries({ queryKey: ["recurring"] });
    },
  });
}

export function useDeleteTask() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/tasks/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

// ---- recurring ----
export function useRecurringTasks(teamId?: number | null) {
  return useQuery({
    queryKey: ["recurring", teamId ?? "all"],
    queryFn: async () =>
      (await api.get<RecurringTask[]>("/recurring", { params: teamId ? { team_id: teamId } : {} })).data,
    enabled: teamId !== null,
  });
}

export function useCreateRecurring() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: RecurringTaskCreate) => (await api.post<RecurringTask>("/recurring", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

export function useUpdateRecurring() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ key, payload }: { key: string; payload: RecurringTaskUpdate }) =>
      (await api.patch<RecurringTask>(`/recurring/${key}`, payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
      qc.invalidateQueries({ queryKey: ["occurrences"] });
    },
  });
}

export function useAddRule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ key, effective_from, interval_weeks }: { key: string; effective_from: string; interval_weeks: number }) =>
      (await api.post<RecurringTask>(`/recurring/${key}/rules`, { effective_from, interval_weeks })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

export function useDeleteRule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ key, ruleId }: { key: string; ruleId: number }) =>
      (await api.delete<RecurringTask>(`/recurring/${key}/rules/${ruleId}`)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

export function useSetOverride() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ key, payload }: { key: string; payload: OverrideIn }) =>
      (await api.post(`/recurring/${key}/overrides`, payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
      qc.invalidateQueries({ queryKey: ["occurrences"] });
    },
  });
}

export function useClearOverride() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ key, occurrenceDate }: { key: string; occurrenceDate: string }) =>
      api.delete(`/recurring/${key}/overrides/${occurrenceDate}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
      qc.invalidateQueries({ queryKey: ["occurrences"] });
    },
  });
}

export function useDeleteRecurring() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (key: string) => api.delete(`/recurring/${key}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["recurring"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
    },
  });
}

export function useOccurrences(key: string | null, start: string, end: string) {
  return useQuery({
    queryKey: ["occurrences", key, start, end],
    queryFn: async () => (await api.get<Occurrence[]>(`/recurring/${key}/occurrences`, { params: { start, end } })).data,
    enabled: !!key,
  });
}

// ---- calendar ----
export function useCalendar(start: string, end: string, teamId?: number | null) {
  return useQuery({
    queryKey: ["calendar", start, end, teamId ?? "all"],
    queryFn: async () =>
      (await api.get<CalendarEntry[]>("/calendar", { params: { start, end, ...(teamId ? { team_id: teamId } : {}) } })).data,
    enabled: teamId !== null,
  });
}

// ---- freezes (ServiceNow change-freeze calendar) ----
/**
 * Freeze windows in a date range.
 *
 * Both freeze queries are disabled when the Freezes section is switched
 * off - the endpoints 404 in that case, and the Dashboard and Calendar
 * call these unconditionally, so without the guard every page load would
 * fire a doomed request. The poll interval is operator-tunable.
 */
export function useFreezes(start: string, end: string) {
  const enabled = useFeature("freezes");
  const ui = useUiConfig();
  return useQuery({
    queryKey: ["freezes", start, end],
    queryFn: async () => (await api.get<FreezeWindow[]>("/freezes", { params: { start, end } })).data,
    refetchInterval: ui.freeze_poll_seconds * 1000,
    enabled,
  });
}

export function useFreezeSyncStatus() {
  const enabled = useFeature("freezes");
  const ui = useUiConfig();
  return useQuery({
    queryKey: ["freezes", "status"],
    queryFn: async () => (await api.get<FreezeSyncStatus>("/freezes/status")).data,
    refetchInterval: ui.freeze_poll_seconds * 1000,
    enabled,
  });
}

export function useTriggerFreezeSync() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => (await api.post<FreezeSyncStatus>("/freezes/sync", undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["freezes"] });
    },
  });
}

// ---- audit ----
/** Matches the server's hard ceiling on `?limit=`; asking for more is a 422. */
export const AUDIT_MAX_LIMIT = 1000;

/** Fallback page size for the audit log, used only while the runtime
 * config request is in flight. The table grows forever, so the page asks
 * for one screenful at a time and lets the reader load more - rendering
 * the whole history at once froze the tab on a busy install. */
export const AUDIT_PAGE_SIZE = UI_CONFIG_FALLBACK.audit_page_size;

/** Operator-tunable audit page size, clamped to the server's ceiling so a
 * bad settings value can never turn every audit request into a 422. */
export function useAuditPageSize(): number {
  const ui = useUiConfig();
  return Math.min(Math.max(ui.audit_page_size, 1), AUDIT_MAX_LIMIT);
}

export function useAuditLog(limit: number = AUDIT_PAGE_SIZE) {
  const capped = Math.min(limit, AUDIT_MAX_LIMIT);
  return useQuery({
    queryKey: ["audit", capped],
    queryFn: async () => (await api.get<AuditLogEntry[]>("/audit", { params: { limit: capped } })).data,
    placeholderData: (previous) => previous,
  });
}

// ---- teams ----
export function useTeams() {
  const token = useAuthStore((state) => state.token);
  return useQuery({
    // Guarded on the token: ProtectedRoute consults this query to decide
    // whether a user has operator access, and it renders on the logged-out
    // path too - without this, every visit to /login would fire a 401.
    enabled: Boolean(token),
    queryKey: ["teams"],
    queryFn: async () => (await api.get<Team[]>("/teams")).data,
    // Team edit access (`can_edit`) is a security-relevant permission that
    // can be revoked by an admin at any moment while a user is mid-session
    // on the Calendar/Recurring page - a short background poll (on top of
    // the refetch-on-focus/staleTime defaults) means a revoked user's
    // edit controls disable themselves within a minute even if they never
    // switch tabs or navigate away, rather than only self-correcting the
    // next time the query happens to remount.
    refetchInterval: 60_000,
  });
}

export function useCreateTeam() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TeamCreate) => (await api.post<Team>("/teams", payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["teams"] }),
  });
}

export function useUpdateTeam() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: TeamUpdate }) =>
      (await api.patch<Team>(`/teams/${id}`, payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["teams"] }),
  });
}

export function useDeleteTeam() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/teams/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["teams"] }),
  });
}

export function useTeamMembers(teamId: number | null) {
  return useQuery({
    queryKey: ["team-members", teamId],
    queryFn: async () => (await api.get<TeamMemberOut[]>(`/teams/${teamId}/members`)).data,
    enabled: teamId != null,
  });
}

export function useAddTeamMember() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ teamId, payload }: { teamId: number; payload: TeamMemberCreate }) =>
      (await api.post<TeamMemberOut>(`/teams/${teamId}/members`, payload)).data,
    onSuccess: (_data, { teamId }) => {
      qc.invalidateQueries({ queryKey: ["team-members", teamId] });
      qc.invalidateQueries({ queryKey: ["teams"] });
    },
  });
}

export function useUpdateTeamMember() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ teamId, memberId, payload }: { teamId: number; memberId: number; payload: TeamMemberUpdate }) =>
      (await api.patch<TeamMemberOut>(`/teams/${teamId}/members/${memberId}`, payload)).data,
    onSuccess: (_data, { teamId }) => {
      qc.invalidateQueries({ queryKey: ["team-members", teamId] });
      qc.invalidateQueries({ queryKey: ["teams"] });
    },
  });
}

export interface BackupInfo {
  filename: string;
  size_bytes: number;
  created_at: string;
}

export interface IntegrityCheckResult {
  ok: boolean;
  detail: string;
}

export interface StorageUsage {
  live_db_bytes: number;
  backups_dir_bytes: number;
  backups_dir: string;
  backup_count: number;
}

export function useBackups() {
  return useQuery({
    queryKey: ["admin-backups"],
    queryFn: async () => (await api.get<BackupInfo[]>("/admin/backups")).data,
  });
}

export function useCreateBackup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => (await api.post<BackupInfo>("/admin/backups", undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-backups"] });
      qc.invalidateQueries({ queryKey: ["admin-storage"] });
    },
  });
}

export function useRestoreBackup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (filename: string) =>
      (await api.post<{ restored_from: string }>(`/admin/backups/${encodeURIComponent(filename)}/restore`, undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      // Everything is now potentially different post-restore - drop every
      // cached query rather than trying to selectively invalidate.
      qc.invalidateQueries();
    },
  });
}

export function useDeleteBackup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (filename: string) => api.delete(`/admin/backups/${encodeURIComponent(filename)}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-backups"] });
      qc.invalidateQueries({ queryKey: ["admin-storage"] });
    },
  });
}

export function useIntegrityCheck() {
  return useMutation({
    mutationFn: async () => (await api.get<IntegrityCheckResult>("/admin/integrity-check")).data,
  });
}

export function useStorageUsage() {
  return useQuery({
    queryKey: ["admin-storage"],
    queryFn: async () => (await api.get<StorageUsage>("/admin/storage")).data,
  });
}

// --- Data management: per-team/per-user overview, export, quarantine ---

export interface TeamDataStats {
  team_id: number;
  team_key: string;
  team_name: string;
  apps: number;
  releases: number;
  tasks: number;
  release_trains: number;
  last_activity: string | null;
}

export interface UserDataStats {
  user_id: number;
  username: string;
  role: string;
  notes: number;
  todo_folders: number;
  todo_items: number;
  last_activity: string | null;
}

export interface QuarantineExportInfo {
  filename: string;
  size_bytes: number;
  created_at: string;
}

export interface DataOverview {
  teams: TeamDataStats[];
  users: UserDataStats[];
  quarantine_exports: QuarantineExportInfo[];
}

export function useDataOverview() {
  return useQuery({
    queryKey: ["admin-data-overview"],
    queryFn: async () => (await api.get<DataOverview>("/admin/data/overview")).data,
  });
}

async function downloadJson(path: string, fallbackFilename: string) {
  const response = await api.get(path, { responseType: "blob" });
  const disposition: string | undefined = response.headers["content-disposition"];
  const match = disposition?.match(/filename="?([^"]+)"?/);
  const filename = match?.[1] ?? fallbackFilename;
  const url = window.URL.createObjectURL(response.data as Blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
}

export function useExportTeamData() {
  return useMutation({
    mutationFn: async (team: { id: number; key: string }) =>
      downloadJson(`/admin/data/teams/${team.id}/export`, `thanos-team-${team.key}-export.json`),
  });
}

export function useExportUserData() {
  return useMutation({
    mutationFn: async (user: { id: number; username: string }) =>
      downloadJson(`/admin/data/users/${user.id}/export`, `thanos-user-${user.username}-export.json`),
  });
}

export function useQuarantineTeam() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ teamId, confirmName }: { teamId: number; confirmName: string }) =>
      (await api.post<{ quarantined: boolean; export_path: string }>(`/admin/data/teams/${teamId}/quarantine`, {
        confirm_name: confirmName,
      })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-data-overview"] });
      qc.invalidateQueries({ queryKey: ["calendar"] });
      qc.invalidateQueries({ queryKey: ["teams"] });
    },
  });
}

export function useQuarantineUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ userId, confirmUsername }: { userId: number; confirmUsername: string }) =>
      (await api.post<{ quarantined: boolean; export_path: string }>(`/admin/data/users/${userId}/quarantine`, {
        confirm_username: confirmUsername,
      })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-data-overview"] });
      qc.invalidateQueries({ queryKey: ["notes"] });
      qc.invalidateQueries({ queryKey: ["todos"] });
    },
  });
}

// --- My data in a bucket (see backend services/user_sync.py) ---
// The per-user counterpart to the admin backup below: one person's notes,
// to-dos and editable-team calendar data, so they can move between a local
// copy and a shared server.

export interface UserSyncStatus {
  bucket_uri: string;
  effective_uri: string;
  destination_kind: "personal" | "shared" | "none";
  configured: boolean;
  configuration_error: string;
  auto_push: boolean;
  last_push_at: string | null;
  last_pull_at: string | null;
  last_object: string;
  last_size_bytes: number;
  last_error: string;
}

export interface UserSyncPushResult {
  object_name: string;
  size_bytes: number;
  destination: string;
  destination_kind: string;
  pruned: string[];
}

export interface UserSyncImportCounts {
  notes: number;
  todo_folders: number;
  todo_items: number;
  apps: number;
  releases: number;
  tasks: number;
  release_trains: number;
  recurrence_rules: number;
  occurrence_overrides: number;
  skipped_teams: string[];
}

export interface UserSyncSettingsInput {
  bucket_uri?: string;
  auto_push?: boolean;
}

export function useMySyncStatus() {
  return useQuery({
    queryKey: ["my-sync-status"],
    queryFn: async () => (await api.get<UserSyncStatus>("/cloud/me/status")).data,
  });
}

export function useMySyncObjects(enabled: boolean) {
  return useQuery({
    queryKey: ["my-sync-objects"],
    queryFn: async () => (await api.get<CloudObject[]>("/cloud/me/objects", { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    enabled,
    // Each listing is a round trip to GCS; don't re-issue it on focus.
    staleTime: 30_000,
    retry: false,
  });
}

export function useUpdateMySyncSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (input: UserSyncSettingsInput) =>
      (await api.put<UserSyncStatus>("/cloud/me/settings", input, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["my-sync-status"] });
      qc.invalidateQueries({ queryKey: ["my-sync-objects"] });
    },
  });
}

export function useMySyncPush() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => (await api.post<UserSyncPushResult>("/cloud/me/push", undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["my-sync-status"] });
      qc.invalidateQueries({ queryKey: ["my-sync-objects"] });
    },
  });
}

export function useMySyncPull() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (objectName: string) =>
      (await api.post<UserSyncImportCounts>("/cloud/me/pull", { object_name: objectName }, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    // A pull writes notes, to-dos and calendar rows straight into the
    // database, so every view holding that data has to be re-read - not
    // just the sync panel the user is looking at.
    onSuccess: () => {
      qc.invalidateQueries();
    },
  });
}

export function useMySyncCheck() {
  return useMutation({
    mutationFn: async () => (await api.post<CloudAccessCheck>("/cloud/me/check", undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
  });
}

export function useDeleteMySyncObject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (name: string) => api.delete(`/cloud/me/objects/${encodeURIComponent(name)}`, { timeout: SLOW_REQUEST_TIMEOUT_MS }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["my-sync-objects"] });
      qc.invalidateQueries({ queryKey: ["my-sync-status"] });
    },
  });
}

// --- Off-site backup to a GCS bucket (see backend services/cloud_backup.py) ---

export interface CloudBackupStatus {
  enabled: boolean;
  configured: boolean;
  bucket_uri: string;
  interval_hours: number;
  keep: number;
  last_run_at: string | null;
  last_success_at: string | null;
  last_error: string;
  last_object: string;
  last_size_bytes: number;
  last_duration_ms: number;
  updated_at: string | null;
  updated_by: string;
  gcloud_path: string;
}

export interface CloudObject {
  name: string;
  size_bytes: number;
  updated_at: string | null;
  uri: string;
  is_latest: boolean;
}

export interface CloudPushResult {
  object_name: string;
  size_bytes: number;
  duration_ms: number;
  pruned: string[];
}

export interface CloudRestoreResult {
  object_name: string;
  size_bytes: number;
  manifest: Record<string, unknown>;
  local_snapshot: string;
}

export interface CloudAccessCheck {
  ok: boolean;
  bucket_uri: string;
  checks: { name: string; ok: boolean; detail: string }[];
}

export interface CloudSettingsInput {
  enabled?: boolean;
  bucket_uri?: string;
  interval_hours?: number;
  keep?: number;
}

export function useCloudStatus() {
  return useQuery({
    queryKey: ["admin-cloud-status"],
    queryFn: async () => (await api.get<CloudBackupStatus>("/admin/cloud/status")).data,
    // The whole point of this panel is answering "is the off-site backup
    // actually running?", so it stays fresh while an admin is watching it.
    refetchInterval: 60_000,
  });
}

export function useCloudObjects(enabled: boolean) {
  return useQuery({
    queryKey: ["admin-cloud-objects"],
    queryFn: async () => (await api.get<CloudObject[]>("/admin/cloud/objects", { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    enabled,
    // A listing is a network round trip to GCS - don't re-issue it on every
    // window focus.
    staleTime: 30_000,
    retry: false,
  });
}

export function useUpdateCloudSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (input: CloudSettingsInput) =>
      (await api.put<CloudBackupStatus>("/admin/cloud/settings", input, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-cloud-status"] });
      qc.invalidateQueries({ queryKey: ["admin-cloud-objects"] });
    },
  });
}

export function useCloudPush() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => (await api.post<CloudPushResult>("/admin/cloud/push", undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-cloud-status"] });
      qc.invalidateQueries({ queryKey: ["admin-cloud-objects"] });
    },
  });
}

export function useCloudAccessCheck() {
  return useMutation({
    mutationFn: async () => (await api.post<CloudAccessCheck>("/admin/cloud/check", undefined, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
  });
}

export function useDeleteCloudObject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (name: string) => api.delete(`/admin/cloud/objects/${encodeURIComponent(name)}`, { timeout: SLOW_REQUEST_TIMEOUT_MS }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-cloud-objects"] });
      qc.invalidateQueries({ queryKey: ["admin-cloud-status"] });
    },
  });
}

export function useDownloadCloudObject() {
  return useMutation({
    mutationFn: async (name: string) =>
      downloadJson(`/admin/cloud/objects/${encodeURIComponent(name)}/download`, name),
  });
}

export function useRestoreFromCloud() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ name, confirm }: { name: string; confirm: string }) =>
      (
        await api.post<CloudRestoreResult>(
          `/admin/cloud/objects/${encodeURIComponent(name)}/restore`,
          { confirm_object: confirm },
          { timeout: SLOW_REQUEST_TIMEOUT_MS }
        )
      ).data,
    // Every row in the database may now be different - drop the entire
    // cache rather than trying to guess what survived.
    onSuccess: () => qc.invalidateQueries(),
  });
}

export function useRestoreLatestFromCloud() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (confirm: string) =>
      (await api.post<CloudRestoreResult>("/admin/cloud/restore-latest", { confirm_object: confirm }, { timeout: SLOW_REQUEST_TIMEOUT_MS })).data,
    onSuccess: () => qc.invalidateQueries(),
  });
}

// ---- Runner: run history (job-number-based) ----

import type { RunSummary, RunDetail } from "../types/git";

export function useScriptRuns(scriptId: number | null) {
  const limit = useUiConfig().runner_history_limit;
  return useQuery({
    queryKey: ["git-script-runs", scriptId, limit],
    queryFn: async () =>
      (await api.get<RunSummary[]>(`/git/scripts/${scriptId}/runs`, { params: { limit } })).data,
    enabled: scriptId !== null,
  });
}

export function useRunDetail(jobNumber: number | null) {
  return useQuery({
    queryKey: ["git-run-detail", jobNumber],
    queryFn: async () => (await api.get<RunDetail>(`/git/runs/${jobNumber}`)).data,
    enabled: jobNumber !== null,
  });
}

export function useCancelRun() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (jobNumber: number) =>
      (await api.post<{ cancelled: boolean; detail: string }>(`/git/runs/${jobNumber}/cancel`)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-script-runs"] });
    },
  });
}

export function useRerun() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (jobNumber: number) =>
      (await api.post<{ run_id: string; job_number: number; warning?: string | null }>(`/git/runs/${jobNumber}/rerun`)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-script-runs"] });
    },
  });
}

export async function downloadRunArtifact(jobNumber: number, artifactName: string) {
  await downloadJson(
    `/git/runs/${jobNumber}/artifacts/${encodeURIComponent(artifactName)}`,
    artifactName,
  );
}
