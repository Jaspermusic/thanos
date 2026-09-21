export type Role = "admin" | "operator" | "viewer";

export type TeamMemberRole = "viewer" | "editor";

export interface Team {
  id: number;
  key: string;
  name: string;
  description: string;
  color: string;
  created_at: string;
  member_count: number;
  my_role: TeamMemberRole | null;
  can_edit: boolean;
}

export interface TeamCreate {
  name: string;
  description?: string;
}

export interface TeamUpdate {
  name?: string;
  description?: string;
  color?: string;
}

export interface TeamMemberOut {
  id: number;
  team_id: number;
  user_id: number;
  username: string;
  role: TeamMemberRole;
  created_at: string;
}

export interface TeamMemberCreate {
  user_id: number;
  role: TeamMemberRole;
}

export interface TeamMemberUpdate {
  role: TeamMemberRole;
}

export type Environment = string;

export interface EnvironmentTag {
  id: number;
  name: string;
  color: string;
  position: number;
  created_at: string;
}

export interface EnvironmentTagCreate {
  name: string;
  color: string;
  position?: number;
}

export interface EnvironmentTagUpdate {
  name?: string;
  color?: string;
  position?: number;
}

export interface EnvironmentTagReorderItem {
  id: number;
  position: number;
}

export interface Token {
  access_token: string;
  token_type: string;
  role: Role;
  username: string;
}

export interface UserOut {
  id: number;
  username: string;
  role: Role;
  is_active: boolean;
}

export interface Task {
  id: number;
  team_id: number | null;
  app_name: string;
  release_name: string;
  title: string;
  due_date: string | null;
  position: number;
  environment: Environment;
  is_skipped: boolean;
  owner: string;
  cr_number: string;
  notes: string;
  script_ref: string;
  script_params: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface TaskCreate {
  team_id?: number | null;
  app_name: string;
  release_name: string;
  title: string;
  due_date?: string | null;
  environment?: Environment;
  owner?: string;
  cr_number?: string;
  notes?: string;
  script_ref?: string;
  script_params?: Record<string, unknown>;
}

export interface TaskUpdate {
  title?: string;
  due_date?: string | null;
  position?: number;
  environment?: Environment;
  is_skipped?: boolean;
  owner?: string;
  cr_number?: string;
  notes?: string;
  script_ref?: string;
  script_params?: Record<string, unknown>;
}

export interface TaskReorderItem {
  id: number;
  position: number;
}

export interface RecurrenceRule {
  id?: number;
  effective_from: string;
  interval_weeks: number;
}

export interface RecurringTask {
  id: number;
  team_id: number | null;
  key: string;
  app_name: string;
  title_template: string;
  start_number: number;
  environment: Environment;
  owner: string;
  script_ref: string;
  script_params: Record<string, unknown>;
  end_date: string | null;
  rules: RecurrenceRule[];
}

export interface RecurringTaskCreate {
  team_id?: number | null;
  key?: string | null;
  app_name?: string;
  title_template?: string;
  start_number?: number;
  environment?: Environment;
  script_ref?: string;
  script_params?: Record<string, unknown>;
  end_date?: string | null;
  first_rule: RecurrenceRule;
}

export interface RecurringTaskUpdate {
  app_name?: string;
  title_template?: string;
  start_number?: number;
  environment?: Environment;
  owner?: string;
  script_ref?: string;
  script_params?: Record<string, unknown>;
  end_date?: string | null;
}

export interface OverrideIn {
  occurrence_date: string;
  title?: string | null;
  status?: string | null;
  notes?: string | null;
  cr_number?: string | null;
  skipped?: boolean;
  override_date?: string | null;
}

export interface Occurrence {
  recurring_task_id: number;
  recurring_key: string;
  team_id: number | null;
  app_name: string;
  slot_date: string;
  occurrence_date: string;
  rescheduled: boolean;
  number: number;
  title: string;
  status: string;
  environment: Environment;
  owner: string;
  notes: string;
  cr_number: string;
  script_ref: string;
  script_params: Record<string, unknown>;
  /** Struck through rather than removed - a skipped occurrence still holds
   * its slot in the cadence and can be un-skipped. */
  skipped: boolean;
  /** Order within its day, shared with one-off tasks. Null = unpositioned. */
  position: number | null;
}

export interface CalendarEntry {
  kind: "oneoff" | "recurring";
  team_id: number | null;
  date: string;
  app_name: string;
  title: string;
  environment: Environment;
  owner: string;
  notes: string;
  cr_number: string;
  ref: string;
  script_ref: string;
  script_params: Record<string, unknown>;
  position: number | null;
  rescheduled: boolean;
  is_skipped: boolean;
}

export type FreezeEnvironment = "prod" | "cert";

export interface FreezeWindow {
  id: number;
  name: string;
  environment: FreezeEnvironment;
  start_at: string;
  end_at: string;
  source: string;
  synced_at: string;
}

export interface FreezeSyncStatus {
  last_run_at: string | null;
  last_success_at: string | null;
  success: boolean;
  windows_count: number;
  message: string;
}

export interface AuditLogEntry {
  id: number;
  timestamp: string;
  actor: string;
  action: string;
  target: string;
  detail: Record<string, unknown>;
  ip: string;
}

export const DEFAULT_ENVIRONMENT_TAGS: EnvironmentTag[] = [
  { id: 0, name: "dev", color: "#4f9e7a", position: 0, created_at: "" },
  { id: 0, name: "qa", color: "#4d8bab", position: 1, created_at: "" },
  { id: 0, name: "staging", color: "#c9973f", position: 2, created_at: "" },
  { id: 0, name: "uat", color: "#8b7bc4", position: 3, created_at: "" },
  { id: 0, name: "cert", color: "#8f6bb0", position: 4, created_at: "" },
  { id: 0, name: "prod", color: "#b25560", position: 5, created_at: "" },
  { id: 0, name: "extra", color: "#bd7a45", position: 6, created_at: "" },
];

export const FREEZE_HEX: Record<FreezeEnvironment, string> = {
  prod: "#b25560",
  cert: "#8f6bb0",
};
