import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, SLOW_REQUEST_TIMEOUT_MS } from "./client";
import type {
  GitCredentialOut,
  GitCredentialUpsert,
  GitRepoCreate,
  GitRepoOut,
  GitRepoUpdate,
  LogDeleteResult,
  RepoScriptCreate,
  RepoScriptOut,
  RepoScriptFlowResponse,
  RepoScriptRunRequest,
  RepoScriptRunResponse,
  RepoScriptUpdate,
  RepoScheduleCreate,
  RepoScheduleOut,
  RepoScheduleUpdate,
  RunnerOverview,
  SandboxPurgeResult,
  UserSecretCreate,
  UserSecretOut,
  UserSecretUpdate,
} from "../types/git";

// ---- credentials ----

export function useGitCredentials() {
  return useQuery({
    queryKey: ["git-credentials"],
    queryFn: async () => (await api.get<GitCredentialOut[]>("/git/credentials")).data,
  });
}

export function useUpsertGitCredential() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: GitCredentialUpsert) =>
      (await api.put<GitCredentialOut>("/git/credentials", payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-credentials"] }),
  });
}

export function useDeleteGitCredential() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (host: string) => api.delete(`/git/credentials/${encodeURIComponent(host)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-credentials"] }),
  });
}

// ---- repos ----

export function useGitRepos() {
  return useQuery({
    queryKey: ["git-repos"],
    queryFn: async () => (await api.get<GitRepoOut[]>("/git/repos")).data,
  });
}

export function useCreateGitRepo() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: GitRepoCreate) =>
      (await api.post<GitRepoOut>("/git/repos", payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-repos"] }),
  });
}

export function useUpdateGitRepo() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: GitRepoUpdate }) =>
      (await api.patch<GitRepoOut>(`/git/repos/${id}`, payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-repos"] }),
  });
}

export function useDeleteGitRepo() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/git/repos/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-repos"] });
      qc.invalidateQueries({ queryKey: ["git-scripts"] });
    },
  });
}

// ---- scripts ----

export function useRepoScripts() {
  return useQuery({
    queryKey: ["git-scripts"],
    queryFn: async () => (await api.get<RepoScriptOut[]>("/git/scripts")).data,
  });
}

export function useCreateRepoScript() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: RepoScriptCreate) =>
      (await api.post<RepoScriptOut>("/git/scripts", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-scripts"] });
      qc.invalidateQueries({ queryKey: ["git-repos"] });
    },
  });
}

export function useUpdateRepoScript() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: RepoScriptUpdate }) =>
      (await api.patch<RepoScriptOut>(`/git/scripts/${id}`, payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-scripts"] });
      qc.invalidateQueries({ queryKey: ["git-repos"] });
    },
  });
}


export function useRefreshScriptFlow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) =>
      (await api.post<RepoScriptFlowResponse>(`/git/scripts/${id}/flow`, undefined, {
        // Clones/pulls the repo inline (server ceiling:
        // repo_clone_timeout_seconds, 180s by default), so this must not
        // inherit the 30s default meant for ordinary CRUD.
        timeout: SLOW_REQUEST_TIMEOUT_MS,
      })).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-scripts"] }),
  });
}

export function useDeleteRepoScript() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/git/scripts/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-scripts"] });
      qc.invalidateQueries({ queryKey: ["git-repos"] });
    },
  });
}

// ---- running ----

export function useRunRepoScript() {
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: RepoScriptRunRequest }) =>
      (await api.post<RepoScriptRunResponse>(`/git/scripts/${id}/run`, payload)).data,
  });
}

// ---- secrets ----

export function useSecrets() {
  return useQuery({
    queryKey: ["git-secrets"],
    queryFn: async () => (await api.get<UserSecretOut[]>("/git/secrets")).data,
  });
}

export function useCreateSecret() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: UserSecretCreate) =>
      (await api.post<UserSecretOut>("/git/secrets", payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-secrets"] }),
  });
}

export function useUpdateSecret() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: UserSecretUpdate }) =>
      (await api.patch<UserSecretOut>(`/git/secrets/${id}`, payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-secrets"] }),
  });
}

export function useDeleteSecret() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/git/secrets/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-secrets"] }),
  });
}

// ---- schedules ----

export function useRepoSchedules() {
  return useQuery({
    queryKey: ["git-schedules"],
    queryFn: async () => (await api.get<RepoScheduleOut[]>("/git/schedules")).data,
  });
}

export function useCreateRepoSchedule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: RepoScheduleCreate) =>
      (await api.post<RepoScheduleOut>("/git/schedules", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-schedules"] });
      qc.invalidateQueries({ queryKey: ["git-scripts"] });
    },
  });
}

export function useUpdateRepoSchedule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: RepoScheduleUpdate }) =>
      (await api.patch<RepoScheduleOut>(`/git/schedules/${id}`, payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["git-schedules"] }),
  });
}

export function useDeleteRepoSchedule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/git/schedules/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["git-schedules"] });
      qc.invalidateQueries({ queryKey: ["git-scripts"] });
    },
  });
}

// ---- admin runner ----

export function useRunnerOverview() {
  return useQuery({
    queryKey: ["admin-runner-overview"],
    queryFn: async () => (await api.get<RunnerOverview>("/admin/runner/overview")).data,
  });
}

export function useDeleteRunnerLogs() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (olderThanDays: number) =>
      (await api.delete<LogDeleteResult>(`/admin/runner/logs?older_than_days=${olderThanDays}`)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["admin-runner-overview"] }),
  });
}

export function useDeleteUserRunnerLogs() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (userId: number) =>
      (await api.delete<LogDeleteResult>(`/admin/runner/logs/user/${userId}`)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["admin-runner-overview"] }),
  });
}

export function usePurgeSandboxes() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (maxAgeHours: number) =>
      (await api.post<SandboxPurgeResult>(`/admin/runner/sandboxes/purge?max_age_hours=${maxAgeHours}`)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["admin-runner-overview"] }),
  });
}
