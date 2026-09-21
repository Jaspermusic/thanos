// ---- Git credentials ----

export interface GitCredentialOut {
  host: string;
  label: string;
  configured: boolean;
  hint: string;
  created_at: string | null;
  updated_at: string | null;
  last_used_at: string | null;
}

export interface GitCredentialUpsert {
  token: string;
  host?: string;
  label?: string;
}

// ---- Repos ----

export interface GitRepoOut {
  id: number;
  name: string;
  url: string;
  default_ref: string;
  description: string;
  team_id: number | null;
  team_name: string | null;
  owner_username: string | null;
  is_owner: boolean;
  script_count: number;
  created_at: string;
  updated_at: string;
}

export interface GitRepoCreate {
  name: string;
  url: string;
  default_ref?: string;
  description?: string;
  team_id?: number | null;
}

export interface GitRepoUpdate {
  name?: string;
  url?: string;
  default_ref?: string;
  description?: string;
  share?: boolean;
  team_id?: number | null;
}

// ---- Repo scripts ----

export type VenvMode = "auto" | "on" | "off";
export type GoMode = "auto" | "on" | "off";

// ---- Run history (job-number-based API) ----

export type RunStatus = "running" | "success" | "failed" | "cancelled";

export interface RunStage {
  name: string;
  status: string;
  offset_s?: number;
  duration_s?: number;
}

export interface RunArtifact {
  name: string;
  size_bytes: number;
}

export interface RunSummary {
  job_number: number;
  run_id: string;
  script_id: number | null;
  script_name: string;
  task_ref: string;
  triggered_by: string;
  status: RunStatus;
  returncode: number;
  duration_s: number;
  started_at: string;
  finished_at: string | null;
  stages: RunStage[];
  artifact_count: number;
}

export interface RunDetail extends RunSummary {
  output: string;
  args: string[];
  artifacts: RunArtifact[];
}

export interface RepoScriptOut {
  id: number;
  repo_id: number;
  repo_name: string;
  repo_url: string;
  name: string;
  description: string;
  entry_path: string;
  ref: string;
  effective_ref: string;
  setup_command: string;
  args: string;
  timeout_seconds: number | null;
  venv_mode: VenvMode;
  go_mode: GoMode;
  schedule_count: number;
  flow: string[];
  flow_updated_at: string | null;
  flow_ref: string;
  is_enabled: boolean;
  team_id: number | null;
  team_name: string | null;
  owner_username: string | null;
  is_owner: boolean;
  created_at: string;
  updated_at: string;
}

export interface RepoScriptCreate {
  repo_id: number;
  name: string;
  description?: string;
  entry_path: string;
  ref?: string;
  setup_command?: string;
  args?: string;
  timeout_seconds?: number | null;
  venv_mode?: VenvMode;
  go_mode?: GoMode;
  is_enabled?: boolean;
  team_id?: number | null;
}

export interface RepoScriptUpdate {
  name?: string;
  description?: string;
  entry_path?: string;
  ref?: string;
  setup_command?: string;
  args?: string;
  timeout_seconds?: number | null;
  venv_mode?: VenvMode;
  go_mode?: GoMode;
  is_enabled?: boolean;
  share?: boolean;
  team_id?: number | null;
}

// ---- Running ----

export interface RepoScriptRunRequest {
  task_ref?: string;
  args?: string[];
}

export interface RepoScriptRunResponse {
  run_id: string;
  job_number: number;
  warning: string | null;
}

export interface RepoScriptFlowResponse {
  stages: string[];
  updated_at: string | null;
  ref: string;
  stale: boolean;
}

// ---- Secrets ----

export interface UserSecretOut {
  id: number;
  name: string;
  description: string;
  hint: string;
  value_length: number;
  team_id: number | null;
  team_name: string | null;
  owner_username: string | null;
  is_owner: boolean;
  created_at: string;
  updated_at: string;
  last_used_at: string | null;
}

export interface UserSecretCreate {
  name: string;
  value: string;
  description?: string;
  team_id?: number | null;
}

export interface UserSecretUpdate {
  value?: string;
  description?: string;
  team_id?: number | null;
  share?: boolean;
}

// ---- Schedules ----

export interface RepoScheduleOut {
  id: number;
  repo_script_id: number;
  script_name: string;
  repo_name: string;
  cron_expression: string;
  timezone: string;
  args: string;
  enabled: boolean;
  owner_username: string | null;
  is_owner: boolean;
  last_triggered_at: string | null;
  next_run_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface RepoScheduleCreate {
  repo_script_id: number;
  cron_expression: string;
  timezone?: string;
  args?: string;
  enabled?: boolean;
}

export interface RepoScheduleUpdate {
  cron_expression?: string;
  timezone?: string;
  args?: string;
  enabled?: boolean;
}

// ---- Admin runner ----

export interface RunnerOverview {
  counts: {
    repos: number;
    scripts: number;
    enabled_schedules: number;
    secrets: number;
  };
  totals: {
    total_runs: number;
    runs_24h: number;
    runs_7d: number;
    runs_30d: number;
    success_count: number;
    failure_count: number;
    total_duration_s: number;
    avg_duration_s: number;
  };
  per_user: RunnerPerUser[];
  storage: {
    runner_output_bytes: number;
    builtin_output_bytes: number;
    sandbox_bytes: number;
    sandbox_count: number;
    repo_run_log_retention_days: number;
  };
  top_scripts_30d: RunnerTopScript[];
}

export interface RunnerPerUser {
  user_id: number | null;
  username: string;
  total_runs: number;
  runs_24h: number;
  runs_7d: number;
  runs_30d: number;
  failure_count: number;
  total_duration_s: number;
  output_bytes: number;
  last_run_at: string | null;
}

export interface RunnerTopScript {
  repo_script_id: number;
  script_name: string;
  repo_name: string;
  run_count_30d: number;
}

export interface LogDeleteResult {
  rows_deleted: number;
  bytes_freed: number;
}

export interface SandboxPurgeResult {
  sandboxes_removed: number;
}
