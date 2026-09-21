import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import { useUiConfig } from "../hooks/useDeploymentConfig";

export interface SystemStatus {
  status: string;
  app: string;
  environment: string;
  uptime_seconds: number;
  memory_mb: number;
  counts: {
    tasks: number;
    recurring_trains: number;
    freeze_windows: number;
    todo_folders: number;
    todo_items: number;
  };
  freeze_sync: {
    last_run_at: string | null;
    last_success_at: string | null;
    success: boolean | null;
  };
  db_backup: {
    count: number;
    latest_file: string | null;
    latest_at: string | null;
  };
}

export interface RequestHistoryBucket {
  minute: number;
  requests: number;
  errors: number;
}

export function useSystemStatus() {
  const ui = useUiConfig();
  return useQuery({
    queryKey: ["system", "status"],
    queryFn: async () => (await api.get<SystemStatus>("/system/status")).data,
    // Defaults to 60s: the status endpoint aggregates five COUNT(*) queries
    // plus a filesystem scan, and the sparkline chart does not need
    // 15-second resolution. Tunable from Settings for busier installs.
    refetchInterval: ui.system_poll_seconds * 1000,
  });
}

export function useSystemHistory() {
  const ui = useUiConfig();
  return useQuery({
    queryKey: ["system", "history"],
    queryFn: async () => (await api.get<RequestHistoryBucket[]>("/system/history")).data,
    // Matched to status above; the one-minute-bucketed sparkline is already
    // inherently low-resolution, so polling faster adds load with no
    // visible benefit.
    refetchInterval: ui.system_poll_seconds * 1000,
  });
}
