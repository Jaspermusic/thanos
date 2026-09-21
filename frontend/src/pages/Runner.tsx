import { useEffect, useMemo, useRef, useState, useCallback, memo } from "react";
import clsx from "clsx";
import { formatDistanceToNow } from "date-fns";
import toast from "react-hot-toast";
import {
  useGitRepos,
  useCreateGitRepo,
  useUpdateGitRepo,
  useDeleteGitRepo,
  useRepoScripts,
  useCreateRepoScript,
  useUpdateRepoScript,
  useDeleteRepoScript,
  useRunRepoScript,
  useRefreshScriptFlow,
  useSecrets,
  useCreateSecret,
  useUpdateSecret,
  useDeleteSecret,
  useRepoSchedules,
  useCreateRepoSchedule,
  useUpdateRepoSchedule,
  useDeleteRepoSchedule,
} from "../api/gitHooks";
import {
  useTeams,
  useScriptRuns,
  useRunDetail,
  useCancelRun,
  useRerun,
  downloadRunArtifact,
} from "../api/hooks";
import ModalShell from "../components/ModalShell";
import InfoBubble, { InfoCode, InfoLine } from "../components/InfoBubble";
import RunnerHelp from "../components/RunnerHelp";
import { useRunLogStream } from "../hooks/useRunLogStream";
import { useFeature } from "../hooks/useDeploymentConfig";
import { getErrorMessage } from "../utils/errorMessage";
import { parseServerDate } from "../utils/serverDate";
import type {
  GitRepoOut,
  GitRepoCreate,
  GitRepoUpdate,
  RepoScriptOut,
  RepoScriptCreate,
  RepoScriptUpdate,
  UserSecretOut,
  RepoScheduleOut,
  VenvMode,
  GoMode,
  RunSummary,
  RunStage,
} from "../types/git";
import type { Team } from "../types";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

type Tab = "scripts" | "secrets" | "schedules";

function fmtAgo(value: string) {
  return formatDistanceToNow(parseServerDate(value), { addSuffix: true });
}

function fmtUsedAt(value: string | null) {
  if (!value) return "never used";
  return `used ${formatDistanceToNow(parseServerDate(value), { addSuffix: true })}`;
}

const CRON_FIELD_PATTERN = /^[0-9*,/-]+$/;
function isPlausibleCronExpression(expression: string): boolean {
  const fields = expression.split(/\s+/).filter(Boolean);
  return fields.length === 5 && fields.every((field) => CRON_FIELD_PATTERN.test(field));
}

const CRON_PRESETS: Array<{ label: string; cron: string }> = [
  { label: "Every 15 min", cron: "*/15 * * * *" },
  { label: "Hourly", cron: "0 * * * *" },
  { label: "Daily 6 AM", cron: "0 6 * * *" },
  { label: "Weekdays 6 AM", cron: "0 6 * * 1-5" },
  { label: "Weekly Mon 6 AM", cron: "0 6 * * 1" },
];

const STAGE_PREFIX = "[thanos] ▸ ";

function normalizeVenvMode(value: VenvMode | undefined): VenvMode {
  return value === "on" ? "on" : "off";
}

function normalizeGoMode(value: GoMode | undefined): GoMode {
  return value === "on" ? "on" : "off";
}

// ---------------------------------------------------------------------------
// Run panel resize constants — a resizable, drag-to-resize log height
// ---------------------------------------------------------------------------

const DEFAULT_LOG_HEIGHT = 288; // ~max-h-72 equivalent
const MIN_LOG_HEIGHT = 120;
const LOG_HEIGHT_LS_KEY = "thanos-runner-log-height";

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(max, value));
}

function readSavedLogHeight(): number {
  try {
    const stored = localStorage.getItem(LOG_HEIGHT_LS_KEY);
    if (stored) {
      const parsed = Number(stored);
      if (Number.isFinite(parsed) && parsed >= MIN_LOG_HEIGHT) return parsed;
    }
  } catch { /* ignore */ }
  return DEFAULT_LOG_HEIGHT;
}

/** Format bytes into a human-readable size string. */
function fmtBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Format duration in seconds into a compact human string. */
function fmtDuration(seconds: number): string {
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m${s}s`;
}

type LiveLogBlock =
  | { type: "plain"; key: string; lines: string[] }
  | { type: "stage"; key: string; name: string; lines: string[] };

function groupLiveLogLines(lines: string[]): LiveLogBlock[] {
  const blocks: LiveLogBlock[] = [];
  let current: LiveLogBlock | null = null;
  let plainLines: string[] = [];

  for (const line of lines) {
    if (line.startsWith(STAGE_PREFIX)) {
      if (plainLines.length > 0) {
        blocks.push({ type: "plain", key: `plain-${blocks.length}`, lines: plainLines });
        plainLines = [];
      }
      current = { type: "stage", key: `stage-${blocks.length}`, name: line.slice(STAGE_PREFIX.length).trim() || "Stage", lines: [] };
      blocks.push(current);
      continue;
    }
    if (current?.type === "stage") {
      current.lines.push(line);
    } else {
      plainLines.push(line);
    }
  }

  if (plainLines.length > 0) {
    blocks.push({ type: "plain", key: `plain-${blocks.length}`, lines: plainLines });
  }
  return blocks;
}

// ---------------------------------------------------------------------------
// Repo form modal
// ---------------------------------------------------------------------------

function RepoModal({
  repo,
  teams,
  onClose,
}: {
  repo: GitRepoOut | null;
  teams: Team[];
  onClose: () => void;
}) {
  const create = useCreateGitRepo();
  const update = useUpdateGitRepo();
  const editing = repo !== null;

  const [form, setForm] = useState<GitRepoCreate & { team_id: number | null }>({
    name: repo?.name ?? "",
    url: repo?.url ?? "",
    default_ref: repo?.default_ref ?? "main",
    description: repo?.description ?? "",
    team_id: repo?.team_id ?? null,
  });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    try {
      if (editing) {
        const payload: GitRepoUpdate = {
          name: form.name,
          url: form.url,
          default_ref: form.default_ref,
          description: form.description,
          share: true,
          team_id: form.team_id,
        };
        await update.mutateAsync({ id: repo.id, payload });
        toast.success("Repo updated");
      } else {
        await create.mutateAsync(form);
        toast.success("Repo created");
      }
      onClose();
    } catch (err) {
      toast.error(getErrorMessage(err, editing ? "Failed to update repo" : "Failed to create repo"));
    }
  }

  const pending = create.isPending || update.isPending;
  const editableTeams = teams.filter((t) => t.can_edit);

  return (
    <ModalShell onClose={onClose} label={editing ? "Edit repository" : "Add repository"}>
      <form onSubmit={submit} className="space-y-4">
        <h2 className="text-lg font-semibold text-thanos-text">{editing ? "Edit repository" : "Add repository"}</h2>
        <label className="block text-xs text-thanos-text-dim">
          Name
          <input value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} className="thanos-input mt-1" required />
        </label>
        <label className="block text-xs text-thanos-text-dim">
          URL (HTTPS only)
          <input value={form.url} onChange={(e) => setForm((f) => ({ ...f, url: e.target.value }))} className="thanos-input mt-1" placeholder="https://github.com/org/repo.git" required />
        </label>
        <div className="grid grid-cols-2 gap-3">
          <label className="block text-xs text-thanos-text-dim">
            Default ref
            <input value={form.default_ref} onChange={(e) => setForm((f) => ({ ...f, default_ref: e.target.value }))} className="thanos-input mt-1" placeholder="main" />
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Share with
            <select
              value={form.team_id ?? ""}
              onChange={(e) => setForm((f) => ({ ...f, team_id: e.target.value ? Number(e.target.value) : null }))}
              className="thanos-input mt-1"
            >
              <option value="">Personal</option>
              {editableTeams.map((t) => (
                <option key={t.id} value={t.id}>{t.name}</option>
              ))}
            </select>
          </label>
        </div>
        <label className="block text-xs text-thanos-text-dim">
          Description
          <input value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} className="thanos-input mt-1" />
        </label>
        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="thanos-btn thanos-btn-sm">Cancel</button>
          <button type="submit" disabled={pending} className="thanos-btn thanos-btn-sm thanos-btn-primary">
            {pending ? "Saving…" : editing ? "Save" : "Create"}
          </button>
        </div>
      </form>
    </ModalShell>
  );
}

// ---------------------------------------------------------------------------
// Script form modal (with venv_mode)
// ---------------------------------------------------------------------------

function ScriptModal({
  script,
  repos,
  teams,
  defaultRepoId,
  onClose,
}: {
  script: RepoScriptOut | null;
  repos: GitRepoOut[];
  teams: Team[];
  defaultRepoId: number | null;
  onClose: () => void;
}) {
  const create = useCreateRepoScript();
  const update = useUpdateRepoScript();
  const editing = script !== null;

  const [form, setForm] = useState<RepoScriptCreate & { team_id: number | null; venv_mode: VenvMode; go_mode: GoMode }>({
    repo_id: script?.repo_id ?? defaultRepoId ?? repos[0]?.id ?? 0,
    name: script?.name ?? "",
    description: script?.description ?? "",
    entry_path: script?.entry_path ?? "",
    ref: script?.ref ?? "",
    setup_command: script?.setup_command ?? "",
    args: script?.args ?? "",
    timeout_seconds: script?.timeout_seconds ?? null,
    venv_mode: normalizeVenvMode(script?.venv_mode),
    go_mode: normalizeGoMode(script?.go_mode),
    is_enabled: script?.is_enabled ?? true,
    team_id: script?.team_id ?? null,
  });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    try {
      if (editing) {
        const payload: RepoScriptUpdate = {
          name: form.name,
          description: form.description,
          entry_path: form.entry_path,
          ref: form.ref,
          setup_command: form.setup_command,
          args: form.args,
          timeout_seconds: form.timeout_seconds,
          venv_mode: form.venv_mode,
          go_mode: form.go_mode,
          is_enabled: form.is_enabled,
          share: true,
          team_id: form.team_id,
        };
        await update.mutateAsync({ id: script.id, payload });
        toast.success("Script updated");
      } else {
        await create.mutateAsync({
          ...form,
          ref: form.ref || undefined,
          timeout_seconds: form.timeout_seconds || undefined,
        });
        toast.success("Script created");
      }
      onClose();
    } catch (err) {
      toast.error(getErrorMessage(err, editing ? "Failed to update script" : "Failed to create script"));
    }
  }

  const pending = create.isPending || update.isPending;
  const editableTeams = teams.filter((t) => t.can_edit);

  return (
    <ModalShell
      onClose={onClose}
      label={editing ? "Edit script" : "Add script"}
      panelClassName="thanos-card w-full max-w-lg p-6"
    >
      <form onSubmit={submit} className="space-y-4">
        <h2 className="text-lg font-semibold text-thanos-text">{editing ? "Edit script" : "Add script"}</h2>

        <div className="grid grid-cols-2 gap-3">
          <label className="block text-xs text-thanos-text-dim">
            Repository
            <select
              value={form.repo_id}
              onChange={(e) => setForm((f) => ({ ...f, repo_id: Number(e.target.value) }))}
              className="thanos-input mt-1"
              disabled={editing}
            >
              {repos.map((r) => (
                <option key={r.id} value={r.id}>{r.name}</option>
              ))}
            </select>
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Name
            <input value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} className="thanos-input mt-1" required />
          </label>
        </div>

        <label className="block text-xs text-thanos-text-dim">
          Entry path (relative to repo root, e.g. <code className="text-thanos-arc">scripts/deploy.sh</code>)
          <input value={form.entry_path} onChange={(e) => setForm((f) => ({ ...f, entry_path: e.target.value }))} className="thanos-input mt-1" required />
        </label>

        <label className="block text-xs text-thanos-text-dim">
          Git ref (leave blank for repo default)
          <input value={form.ref} onChange={(e) => setForm((f) => ({ ...f, ref: e.target.value }))} className="thanos-input mt-1" placeholder="main, v1.2.0, abc1234…" />
        </label>

        <label className="block text-xs text-thanos-text-dim">
          Setup command (optional — runs before the script, e.g. <code className="text-thanos-arc">pip install -r requirements.txt</code>)
          <input value={form.setup_command} onChange={(e) => setForm((f) => ({ ...f, setup_command: e.target.value }))} className="thanos-input mt-1" />
          <span className="text-[10px] text-thanos-text-dim/70">Thanos does not manage toolchains — the required interpreter and tools must already be installed on the server.</span>
        </label>

        <div className="grid grid-cols-2 gap-3">
          <label className="block text-xs text-thanos-text-dim">
            Arguments
            <input value={form.args} onChange={(e) => setForm((f) => ({ ...f, args: e.target.value }))} className="thanos-input mt-1" placeholder="--verbose --dry-run" />
          </label>
          <label className="block text-xs text-thanos-text-dim">
            Timeout (seconds, blank = global default)
            <input
              type="number"
              value={form.timeout_seconds ?? ""}
              onChange={(e) => setForm((f) => ({ ...f, timeout_seconds: e.target.value ? Number(e.target.value) : null }))}
              className="thanos-input mt-1"
              min={1}
            />
          </label>
        </div>

        {/* Toolchains — isolated build environments for this run */}
        <fieldset className="space-y-2 rounded border border-thanos-border/40 px-3 py-2">
          <legend className="px-1 text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">
            Toolchain isolation
            <InfoBubble label="What this does" title="Toolchain isolation">
              <InfoLine term="Python venv">Creates a fresh virtualenv so pip packages are isolated to this run and cleaned up after.</InfoLine>
              <InfoLine term="Go module cache">Gives the run its own GOPATH/GOMODCACHE so builds don't pollute the host cache.</InfoLine>
            </InfoBubble>
          </legend>
          <label className="flex items-start gap-2 text-xs text-thanos-text-dim">
            <input
              type="checkbox"
              checked={form.venv_mode === "on"}
              onChange={(e) => setForm((f) => ({ ...f, venv_mode: e.target.checked ? "on" : "off" }))}
              className="mt-0.5 accent-thanos-arc"
            />
            <span>
              <span className="block text-thanos-text">Python virtualenv</span>
              <span className="text-[10px] text-thanos-text-dim/70">Only needed if your script runs pip install.</span>
            </span>
          </label>
          <label className="flex items-start gap-2 text-xs text-thanos-text-dim">
            <input
              type="checkbox"
              checked={form.go_mode === "on"}
              onChange={(e) => setForm((f) => ({ ...f, go_mode: e.target.checked ? "on" : "off" }))}
              className="mt-0.5 accent-thanos-arc"
            />
            <span>
              <span className="block text-thanos-text">Go module isolation</span>
              <span className="text-[10px] text-thanos-text-dim/70">Sandboxes GOPATH and GOMODCACHE inside the run directory.</span>
            </span>
          </label>
        </fieldset>

        <label className="block text-xs text-thanos-text-dim">
          Description
          <input value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} className="thanos-input mt-1" />
        </label>

        <div className="grid grid-cols-2 gap-3">
          <label className="block text-xs text-thanos-text-dim">
            Share with
            <select
              value={form.team_id ?? ""}
              onChange={(e) => setForm((f) => ({ ...f, team_id: e.target.value ? Number(e.target.value) : null }))}
              className="thanos-input mt-1"
            >
              <option value="">Personal</option>
              {editableTeams.map((t) => (
                <option key={t.id} value={t.id}>{t.name}</option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2 self-end py-2 text-xs text-thanos-text-dim">
            <input
              type="checkbox"
              checked={form.is_enabled}
              onChange={(e) => setForm((f) => ({ ...f, is_enabled: e.target.checked }))}
              className="accent-thanos-arc"
            />
            Enabled
          </label>
        </div>

        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="thanos-btn thanos-btn-sm">Cancel</button>
          <button type="submit" disabled={pending} className="thanos-btn thanos-btn-sm thanos-btn-primary">
            {pending ? "Saving…" : editing ? "Save" : "Create"}
          </button>
        </div>
      </form>
    </ModalShell>
  );
}

// ---------------------------------------------------------------------------
// Shared log viewer — used for both live and historical logs
// ---------------------------------------------------------------------------

const LogViewer = memo(function LogViewer({
  blocks,
  isLive,
  connecting,
  done,
  height,
  collapsedStages,
  toggleStage,
}: {
  blocks: LiveLogBlock[];
  isLive: boolean;
  connecting: boolean;
  done: boolean;
  height: number;
  collapsedStages: Record<string, boolean>;
  toggleStage: (key: string) => void;
}) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const wasAtBottomRef = useRef(true);

  // Auto-scroll to bottom for live output, preserving position if user scrolled up
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !isLive) return;
    if (wasAtBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [blocks, isLive]);

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    wasAtBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  }

  return (
    <div
      ref={scrollRef}
      onScroll={handleScroll}
      className="overflow-y-auto whitespace-pre-wrap text-thanos-text"
      style={{ height }}
    >
      {connecting && "connecting…"}
      {blocks.map((block) => {
        if (block.type === "plain") {
          return <div key={block.key}>{block.lines.join("\n")}</div>;
        }
        const collapsed = collapsedStages[block.key] ?? false;
        return (
          <div key={block.key} className="mb-1 rounded border border-thanos-border/60 bg-thanos-panel/50">
            <button
              type="button"
              onClick={() => toggleStage(block.key)}
              className="flex w-full items-center justify-between px-2 py-1 text-left text-thanos-arc"
            >
              <span>▸ {block.name}</span>
              <span className="text-[10px] text-thanos-text-dim">{collapsed ? "show" : "hide"}</span>
            </button>
            {!collapsed && (
              <div className="border-t border-thanos-border/60 px-2 py-1 text-thanos-text">
                {block.lines.length > 0 ? block.lines.join("\n") : <span className="text-thanos-text-dim">waiting…</span>}
              </div>
            )}
          </div>
        );
      })}
      {!done && isLive && <span className="animate-pulse text-thanos-arc">▊</span>}
    </div>
  );
});

// ---------------------------------------------------------------------------
// Stage timeline — compact per-stage status/duration for a finished run
// ---------------------------------------------------------------------------

function StageLine({ stage }: { stage: RunStage }) {
  const statusColor =
    stage.status === "success" ? "text-thanos-green"
    : stage.status === "failed" ? "text-thanos-red"
    : stage.status === "running" ? "text-thanos-arc"
    : "text-thanos-text-dim";

  return (
    <span className="inline-flex items-center gap-1">
      <span className={clsx("text-[10px]", statusColor)}>●</span>
      <span className="text-thanos-text">{stage.name}</span>
      {stage.duration_s != null && (
        <span className="text-thanos-text-dim">{fmtDuration(stage.duration_s)}</span>
      )}
    </span>
  );
}

// ---------------------------------------------------------------------------
// Run history row
// ---------------------------------------------------------------------------

const RunHistoryRow = memo(function RunHistoryRow({
  run,
  isSelected,
  onSelect,
}: {
  run: RunSummary;
  isSelected: boolean;
  onSelect: (run: RunSummary) => void;
}) {
  const statusColor =
    run.status === "success" ? "text-thanos-green"
    : run.status === "failed" ? "text-thanos-red"
    : run.status === "cancelled" ? "text-thanos-text-dim"
    : "text-thanos-arc";

  return (
    <button
      type="button"
      onClick={() => onSelect(run)}
      className={clsx(
        "flex w-full items-center gap-3 px-3 py-1.5 text-left text-xs transition-colors",
        isSelected ? "bg-thanos-arc/10" : "hover:bg-thanos-panel/60",
      )}
    >
      <span className="font-mono font-semibold text-thanos-text">#{run.job_number}</span>
      <span className={clsx("font-medium", statusColor)}>{run.status}</span>
      <span className="text-thanos-text-dim">{fmtAgo(run.started_at)}</span>
      {run.duration_s > 0 && <span className="text-thanos-text-dim">{fmtDuration(run.duration_s)}</span>}
      <span className="ml-auto truncate text-thanos-text-dim">{run.triggered_by}</span>
    </button>
  );
});

// ---------------------------------------------------------------------------
// Run panel (resizable, with history, cancel, re-run, artifacts)
// ---------------------------------------------------------------------------

function RunPanel({
  script,
  onClose,
}: {
  script: RepoScriptOut;
  onClose: () => void;
}) {
  const [adHocArgs, setAdHocArgs] = useState("");
  const [runId, setRunId] = useState<string | null>(null);
  const [jobNumber, setJobNumber] = useState<number | null>(null);
  const [warning, setWarning] = useState<string | null>(null);
  const [collapsedStages, setCollapsedStages] = useState<Record<string, boolean>>({});
  const [selectedRun, setSelectedRun] = useState<RunSummary | null>(null);
  const [expanded, setExpanded] = useState(false);

  // Resizable log height — drag the pointer to resize, persisted via localStorage
  const [logHeight, setLogHeight] = useState(readSavedLogHeight);
  const preExpandHeightRef = useRef(logHeight);
  const dragRef = useRef<{ start: number; origin: number } | null>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  const maxLogHeight = useCallback(() => {
    // Limit to 80% of viewport so the panel never fully covers the page
    return Math.floor(window.innerHeight * 0.8);
  }, []);

  function persistHeight(h: number) {
    setLogHeight(h);
    try { localStorage.setItem(LOG_HEIGHT_LS_KEY, String(h)); } catch { /* quota */ }
  }

  function startResize(e: React.PointerEvent) {
    e.preventDefault();
    e.stopPropagation();
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = { start: e.clientY, origin: logHeight };
  }

  function moveResize(e: React.PointerEvent) {
    if (!dragRef.current) return;
    // Dragging up = bigger panel (inverted delta)
    const next = clamp(dragRef.current.origin - (e.clientY - dragRef.current.start), MIN_LOG_HEIGHT, maxLogHeight());
    setLogHeight(next);
  }

  function endResize(e: React.PointerEvent) {
    if (!dragRef.current) return;
    // Compute from dragRef to avoid reading a stale logHeight closure
    const finalHeight = clamp(
      dragRef.current.origin - (e.clientY - dragRef.current.start),
      MIN_LOG_HEIGHT,
      maxLogHeight(),
    );
    persistHeight(finalHeight);
    dragRef.current = null;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  }

  function resetHeight() {
    persistHeight(DEFAULT_LOG_HEIGHT);
  }

  function toggleExpand() {
    if (expanded) {
      // Restore previous height
      setLogHeight(preExpandHeightRef.current);
      setExpanded(false);
    } else {
      preExpandHeightRef.current = logHeight;
      setLogHeight(maxLogHeight());
      setExpanded(true);
    }
  }

  // Mutations
  const runMutation = useRunRepoScript();
  const cancelMutation = useCancelRun();
  const rerunMutation = useRerun();

  // Live log stream (for new runs or attaching to a running historical run)
  const log = useRunLogStream(runId);
  const logBlocks = useMemo(() => groupLiveLogLines(log.lines), [log.lines]);

  // History list
  const { data: runs = [], refetch: refetchRuns } = useScriptRuns(script.id);

  // Historical run detail (only when viewing a finished run)
  const viewingHistorical = selectedRun && selectedRun.status !== "running" && selectedRun.job_number !== jobNumber;
  const { data: runDetail } = useRunDetail(viewingHistorical ? selectedRun.job_number : null);
  const historicalBlocks = useMemo(
    () => (runDetail ? groupLiveLogLines(runDetail.output.split("\n")) : []),
    [runDetail],
  );

  // Determine which log blocks to show
  const isShowingLive = runId !== null && !viewingHistorical;
  const activeBlocks = isShowingLive ? logBlocks : historicalBlocks;
  const activeDone = isShowingLive ? log.done : true;

  // The history row for a live run is written with status "running" and only
  // becomes success/failed/cancelled when the run finalizes. Without this the
  // run the user just watched finish would sit in the list as "running" until
  // something else happened to refetch it.
  useEffect(() => {
    if (runId && log.done) void refetchRuns();
  }, [runId, log.done, refetchRuns]);

  // A height saved on a large monitor must not open a panel taller than the
  // window it is restored into.
  useEffect(() => {
    setLogHeight((h) => clamp(h, MIN_LOG_HEIGHT, Math.floor(window.innerHeight * 0.8)));
  }, []);

  const toggleStage = useCallback((key: string) => {
    setCollapsedStages((s) => ({ ...s, [key]: !s[key] }));
  }, []);

  async function handleRun() {
    setWarning(null);
    setSelectedRun(null);
    try {
      const argsArr = adHocArgs.trim() ? adHocArgs.trim().split(/\s+/) : undefined;
      const res = await runMutation.mutateAsync({ id: script.id, payload: { args: argsArr } });
      setRunId(res.run_id);
      setJobNumber(res.job_number);
      if (res.warning) setWarning(res.warning);
      void refetchRuns();
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to start script"));
    }
  }

  async function handleCancel() {
    if (!jobNumber) return;
    try {
      await cancelMutation.mutateAsync(jobNumber);
      toast.success("Run cancelled");
      void refetchRuns();
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to cancel run"));
    }
  }

  async function handleRerun(job: number) {
    setWarning(null);
    setSelectedRun(null);
    try {
      const res = await rerunMutation.mutateAsync(job);
      setRunId(res.run_id);
      setJobNumber(res.job_number);
      if (res.warning) setWarning(res.warning);
      void refetchRuns();
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to re-run"));
    }
  }

  const selectHistoricalRun = useCallback((run: RunSummary) => {
    if (run.status === "running" && run.run_id) {
      // Attach to live stream
      setRunId(run.run_id);
      setJobNumber(run.job_number);
      setSelectedRun(null);
    } else {
      setSelectedRun(run);
    }
  }, []);

  // Current status display
  const currentJobDisplay = jobNumber ? `#${jobNumber}` : null;
  const selectedJobDisplay = selectedRun ? `#${selectedRun.job_number}` : null;

  // Whether we have something to show in the log area
  const hasLogContent = runId || selectedRun;

  return (
    <div ref={panelRef} className="thanos-card flex flex-col overflow-hidden">
      {/* Resize grip at the top — drag up to enlarge (inverted delta) */}
      <div
        onPointerDown={startResize}
        onPointerMove={moveResize}
        onPointerUp={endResize}
        onPointerCancel={endResize}
        onDoubleClick={resetHeight}
        title="Drag to resize · double-click to reset"
        className="group flex h-2 shrink-0 cursor-row-resize items-center justify-center"
      >
        <div className="h-0.5 w-10 rounded-full bg-thanos-border transition-colors group-hover:bg-thanos-arc" />
      </div>

      <div className="flex flex-1 flex-col overflow-hidden px-4 pb-4">
        {/* Header */}
        <div className="mb-3 flex items-center justify-between">
          <div>
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-thanos-text">{script.name}</span>
              {currentJobDisplay && isShowingLive && (
                <span className="font-mono text-xs font-semibold text-thanos-arc" title={runId ?? undefined}>
                  {currentJobDisplay}
                </span>
              )}
              {selectedJobDisplay && viewingHistorical && (
                <span className="font-mono text-xs font-semibold text-thanos-text-dim" title={selectedRun.run_id || undefined}>
                  {selectedJobDisplay}
                </span>
              )}
            </div>
            <div className="text-xs text-thanos-text-dim">
              {script.repo_name} · {script.entry_path} @ {script.effective_ref}
            </div>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              onClick={toggleExpand}
              title={expanded ? "Restore size" : "Expand"}
              className="text-xs text-thanos-text-dim hover:text-thanos-arc"
            >
              {expanded ? "⊟" : "⊞"}
            </button>
            <button onClick={onClose} className="text-thanos-text-dim hover:text-thanos-text">✕</button>
          </div>
        </div>

        {warning && (
          <div className="mb-3 rounded-md border border-thanos-gold/40 bg-thanos-gold/10 px-3 py-2 text-xs text-thanos-gold">
            ⚠ {warning}
          </div>
        )}

        {/* Action bar: args + run/cancel */}
        <div className="mb-3 flex items-end gap-2">
          <label className="flex-1 text-xs text-thanos-text-dim">
            Extra arguments (optional)
            <input
              value={adHocArgs}
              onChange={(e) => setAdHocArgs(e.target.value)}
              className="thanos-input mt-1"
              placeholder="--dry-run --verbose"
            />
          </label>
          {runId && !log.done ? (
            <button
              onClick={() => void handleCancel()}
              disabled={cancelMutation.isPending}
              className="shrink-0 rounded-md bg-thanos-red/90 px-4 py-1.5 text-sm font-semibold text-thanos-text hover:bg-thanos-red disabled:opacity-40"
            >
              {cancelMutation.isPending ? "Cancelling…" : "■ Cancel"}
            </button>
          ) : (
            <button
              onClick={() => void handleRun()}
              disabled={runMutation.isPending || (runId !== null && !log.done)}
              className="shrink-0 rounded-md bg-thanos-arc px-4 py-1.5 text-sm font-semibold text-[#181a1e] hover:bg-thanos-arc/90 disabled:opacity-40"
            >
              {runMutation.isPending ? "Starting…" : "▶ Run"}
            </button>
          )}
        </div>

        {/* Log area */}
        {hasLogContent && (
          <div className="flex-1 overflow-hidden rounded-md border border-thanos-border bg-black/60 p-3 font-mono text-xs">
            {/* Status bar */}
            <div className="mb-1 flex items-center justify-between text-thanos-text-dim">
              <span className="flex items-center gap-2">
                {isShowingLive && (
                  <span className="rounded bg-thanos-arc/20 px-1.5 py-0.5 text-[10px] font-medium text-thanos-arc">
                    LIVE
                  </span>
                )}
                {viewingHistorical && (
                  <span className="rounded bg-thanos-panel px-1.5 py-0.5 text-[10px] font-medium text-thanos-text-dim">
                    HISTORY
                  </span>
                )}
                {isShowingLive && runId && (
                  <span className="truncate text-[10px]" title={runId}>{runId.slice(0, 8)}…</span>
                )}
              </span>
              {isShowingLive && log.done && log.status && (
                <span className={log.status.success ? "text-thanos-green" : "text-thanos-red"}>
                  {log.status.success ? "✓ success" : `✗ failed (${log.status.returncode ?? "?"})`}
                </span>
              )}
              {viewingHistorical && selectedRun && (
                <span className={selectedRun.status === "success" ? "text-thanos-green" : selectedRun.status === "failed" ? "text-thanos-red" : "text-thanos-text-dim"}>
                  {selectedRun.status === "success" ? "✓ success" : selectedRun.status === "failed" ? `✗ failed (${selectedRun.returncode})` : selectedRun.status}
                </span>
              )}
            </div>
            <LogViewer
              blocks={activeBlocks}
              isLive={isShowingLive}
              connecting={isShowingLive ? log.connecting : false}
              done={activeDone}
              height={logHeight}
              collapsedStages={collapsedStages}
              toggleStage={toggleStage}
            />
          </div>
        )}

        {/* Stage timeline for finished historical run */}
        {viewingHistorical && selectedRun && selectedRun.stages.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-3 text-[11px]">
            {selectedRun.stages.map((stage, i) => (
              <StageLine key={`${stage.name}-${i}`} stage={stage} />
            ))}
          </div>
        )}

        {/* Artifacts for finished historical run */}
        {viewingHistorical && runDetail && runDetail.artifacts.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-2 text-[11px]">
            <span className="text-thanos-text-dim">Artifacts:</span>
            {runDetail.artifacts.map((a) => (
              <button
                key={a.name}
                onClick={() => void downloadRunArtifact(runDetail.job_number, a.name).catch(
                  (err) => toast.error(getErrorMessage(err, `Failed to download ${a.name}`)),
                )}
                className="text-thanos-arc underline underline-offset-2 hover:text-thanos-arc/80"
                title={`Download ${a.name} (${fmtBytes(a.size_bytes)})`}
              >
                {a.name} <span className="text-thanos-text-dim">({fmtBytes(a.size_bytes)})</span>
              </button>
            ))}
          </div>
        )}

        {/* Re-run button for finished historical run */}
        {viewingHistorical && selectedRun && selectedRun.status !== "running" && (
          <div className="mt-2">
            <button
              onClick={() => void handleRerun(selectedRun.job_number)}
              disabled={rerunMutation.isPending}
              className="thanos-btn thanos-btn-sm thanos-btn-primary"
            >
              {rerunMutation.isPending ? "Starting…" : "↻ Re-run"}
            </button>
          </div>
        )}

        {/* Recent runs list */}
        {runs.length > 0 && (
          <div className="mt-3 border-t border-thanos-border pt-2">
            <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">
              Recent runs
            </div>
            <div className="max-h-32 overflow-y-auto rounded border border-thanos-border/40">
              {runs.map((r) => (
                <RunHistoryRow
                  key={r.job_number}
                  run={r}
                  isSelected={(viewingHistorical && selectedRun?.job_number === r.job_number) || (isShowingLive && jobNumber === r.job_number)}
                  onSelect={selectHistoricalRun}
                />
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Section help
//
// One 'i' per tab rather than a permanent note: the guidance is there the
// first time someone needs it and out of the way every time after.
// ---------------------------------------------------------------------------

function ScriptsHelp() {
  return (
    <InfoBubble label="How Runner scripts work" title="Scripts & repos">
      <InfoLine term="Shell only">
        Point a script at a <InfoCode>.sh</InfoCode> entry point in your repo. To run Python, Go or Node,
        install and call it from inside that script.
      </InfoLine>
      <InfoLine term="Stages">
        Add <InfoCode># [STAGE] Deploy</InfoCode> lines to split the live log and history into named steps.
      </InfoLine>
      <InfoLine term="Secrets">
        They arrive as environment variables — a secret named <InfoCode>API_TOKEN</InfoCode> is simply{" "}
        <InfoCode>$API_TOKEN</InfoCode> in the script, and is inherited by anything the script runs. Add them
        in the Secrets tab; never commit one to the repo.
      </InfoLine>
    </InfoBubble>
  );
}

function SecretsHelp() {
  return (
    <InfoBubble label="How to use secrets" title="Using secrets">
      <InfoLine term="The name is the variable">
        A secret called <InfoCode>API_TOKEN</InfoCode> is read as <InfoCode>$API_TOKEN</InfoCode> in your shell
        script, and by anything it starts — <InfoCode>curl</InfoCode>, <InfoCode>python3</InfoCode>,{" "}
        <InfoCode>gcloud</InfoCode> — since child processes inherit it. Nothing to import, no file to read.
      </InfoLine>
      <InfoLine term="Example">
        <InfoCode>curl -H &quot;Authorization: Bearer $API_TOKEN&quot; https://api.example.com</InfoCode>
      </InfoLine>
      <InfoLine term="Never leaks">
        Values are stripped from every run log, so a stray <InfoCode>echo</InfoCode> or a{" "}
        <InfoCode>set -x</InfoCode> trace cannot expose one.
      </InfoLine>
      <InfoLine term="Missing ones are absent">
        Only your secrets and your teams&apos; are injected. Guard with{" "}
        <InfoCode>&quot;${"{"}API_TOKEN:?not set{"}"}&quot;</InfoCode> if the script must not run without it.
      </InfoLine>
      <InfoLine term="Private">
        Personal secrets are visible only to you, admins included. Share one with a team to let that
        team&apos;s scripts use it.
      </InfoLine>
    </InfoBubble>
  );
}

function SchedulesHelp() {
  return (
    <InfoBubble label="How scheduled runs use secrets" title="Scheduled runs">
      <InfoLine term="Runs as you">
        A cron run uses your GitHub token and gets exactly the same secrets as when you press Run, injected the
        same way (<InfoCode>$MY_SECRET</InfoCode>). Nothing extra to configure.
      </InfoLine>
      <InfoLine term="Fail loudly">
        Nobody is watching at 3am, so use <InfoCode>set -euo pipefail</InfoCode> and{" "}
        <InfoCode>&quot;${"{"}MY_SECRET:?not set{"}"}&quot;</InfoCode> rather than letting the script run
        unauthenticated against production.
      </InfoLine>
    </InfoBubble>
  );
}

// ---------------------------------------------------------------------------
// Secrets section
// ---------------------------------------------------------------------------

function SecretForm({
  secret,
  teams,
  onClose,
}: {
  secret: UserSecretOut | null;
  teams: Team[];
  onClose: () => void;
}) {
  const create = useCreateSecret();
  const update = useUpdateSecret();
  const editing = secret !== null;

  const [name, setName] = useState(secret?.name ?? "");
  const [value, setValue] = useState("");
  const [description, setDescription] = useState(secret?.description ?? "");
  const [teamId, setTeamId] = useState<number | null>(secret?.team_id ?? null);

  const upperName = name.toUpperCase().replace(/[^A-Z0-9_]/g, "_");

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    try {
      if (editing) {
        await update.mutateAsync({
          id: secret.id,
          payload: {
            value: value || undefined,
            description,
            team_id: teamId,
            share: true,
          },
        });
        toast.success("Secret updated");
      } else {
        await create.mutateAsync({ name, value, description, team_id: teamId });
        toast.success("Secret created");
      }
      onClose();
    } catch (err) {
      toast.error(getErrorMessage(err, editing ? "Failed to update secret" : "Failed to create secret"));
    }
  }

  const pending = create.isPending || update.isPending;
  const editableTeams = teams.filter((t) => t.can_edit);

  return (
    <form onSubmit={submit} className="space-y-3 rounded-lg border border-thanos-border bg-thanos-panel-light p-4">
      <div className="text-xs font-medium text-thanos-text">
        {editing ? `Edit secret: ${secret.name}` : "Add a new secret"}
      </div>

      {!editing && (
        <label className="block text-xs text-thanos-text-dim">
          Name
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            className="thanos-input mt-1"
            placeholder="MY_SECRET_TOKEN"
            required
          />
          {name && (
            <span className="mt-0.5 block text-[10px] text-thanos-arc">
              Will be stored as: <code>{upperName}</code>
            </span>
          )}
        </label>
      )}

      <label className="block text-xs text-thanos-text-dim">
        {editing ? "New value (leave blank to keep current)" : "Value"}
        <input
          type="password"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          className="thanos-input mt-1"
          placeholder="••••••••"
          required={!editing}
          minLength={editing ? 0 : 4}
          autoComplete="off"
        />
        <span className="text-[10px] text-thanos-text-dim/70">Minimum 4 characters — shorter values cannot be redacted from logs.</span>
      </label>

      <div className="grid grid-cols-2 gap-3">
        <label className="block text-xs text-thanos-text-dim">
          Description (optional)
          <input
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            className="thanos-input mt-1"
            placeholder="What this secret is for"
          />
        </label>
        <label className="block text-xs text-thanos-text-dim">
          Share with
          <select
            value={teamId ?? ""}
            onChange={(e) => setTeamId(e.target.value ? Number(e.target.value) : null)}
            className="thanos-input mt-1"
          >
            <option value="">Personal</option>
            {editableTeams.map((t) => (
              <option key={t.id} value={t.id}>{t.name}</option>
            ))}
          </select>
        </label>
      </div>

      <div className="flex gap-2">
        <button type="submit" disabled={pending} className="thanos-btn thanos-btn-sm thanos-btn-primary">
          {pending ? "Saving…" : editing ? "Save" : "Create"}
        </button>
        <button type="button" onClick={onClose} className="thanos-btn thanos-btn-sm">
          Cancel
        </button>
      </div>
    </form>
  );
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  function handleCopy() {
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), 1500);
    });
  }

  return (
    <button
      onClick={handleCopy}
      title="Copy to clipboard"
      className="text-[10px] text-thanos-text-dim hover:text-thanos-arc"
    >
      {copied ? "✓" : "⎘"}
    </button>
  );
}

function SecretRow({
  secret,
  onEdit,
}: {
  secret: UserSecretOut;
  onEdit: () => void;
}) {
  const remove = useDeleteSecret();

  async function handleDelete() {
    if (!window.confirm(`Delete secret "${secret.name}"? Any script referencing it will lose access.`)) return;
    try {
      await remove.mutateAsync(secret.id);
      toast.success("Secret deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete secret"));
    }
  }

  const envSnippet = `$${secret.name}`;
  const pySnippet = `os.environ["${secret.name}"]`;

  return (
    <div className="thanos-anim-fade-in flex items-center justify-between gap-3 border-b border-thanos-border/40 px-4 py-3 last:border-b-0">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-thanos-text">{secret.name}</span>
          <span className="rounded bg-thanos-panel px-1.5 py-0.5 text-[10px] text-thanos-text-dim">
            ····{secret.hint} · {secret.value_length} chars
          </span>
          {secret.team_id !== null && (
            <span className="rounded bg-thanos-arc/15 px-1.5 py-0.5 text-[10px] text-thanos-arc">
              {secret.team_name}{!secret.is_owner && secret.owner_username ? ` · ${secret.owner_username}` : ""}
            </span>
          )}
        </div>
        {secret.description && (
          <div className="text-xs text-thanos-text-dim">{secret.description}</div>
        )}
        <div className="mt-1 flex flex-wrap items-center gap-3 text-[11px] text-thanos-text-dim">
          <span>{fmtUsedAt(secret.last_used_at)}</span>
          <span className="flex items-center gap-1">
            <code className="text-thanos-arc">{envSnippet}</code>
            <CopyButton text={envSnippet} />
          </span>
          <span className="flex items-center gap-1">
            <code className="text-thanos-arc">{pySnippet}</code>
            <CopyButton text={pySnippet} />
          </span>
        </div>
      </div>
      {secret.is_owner && (
        <div className="flex shrink-0 gap-1.5">
          <button onClick={onEdit} className="thanos-btn thanos-btn-sm">Edit</button>
          <button onClick={() => void handleDelete()} className="thanos-btn thanos-btn-sm thanos-btn-danger">✕</button>
        </div>
      )}
    </div>
  );
}

function SecretsSection({ secrets, teams }: { secrets: UserSecretOut[]; teams: Team[] }) {
  const [adding, setAdding] = useState(false);
  const [editingSecret, setEditingSecret] = useState<UserSecretOut | null>(null);

  const personalSecrets = useMemo(() => secrets.filter((s) => s.team_id === null), [secrets]);
  const teamSecrets = useMemo(() => secrets.filter((s) => s.team_id !== null), [secrets]);

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-1.5">
          <p className="text-xs text-thanos-text-dim">
            Secrets are injected as environment variables into every run. Values are encrypted and never displayed.
          </p>
          <SecretsHelp />
        </div>
        <button onClick={() => { setAdding(true); setEditingSecret(null); }} className="thanos-btn thanos-btn-sm thanos-btn-primary shrink-0">
          + Add secret
        </button>
      </div>

      {(adding || editingSecret) && (
        // `key` is load-bearing, not decoration. The form seeds its fields
        // from the prop in useState initialisers, and the rows behind it
        // stay clickable, so switching edit targets without this would
        // reuse the same instance and keep the previous secret's
        // description/sharing/value - then save them onto the new one.
        <SecretForm
          key={editingSecret?.id ?? "new"}
          secret={editingSecret}
          teams={teams}
          onClose={() => { setAdding(false); setEditingSecret(null); }}
        />
      )}

      {secrets.length === 0 && !adding && (
        <div className="py-8 text-center text-sm text-thanos-text-dim">
          No secrets yet — add one to make it available in your scripts.
        </div>
      )}

      {personalSecrets.length > 0 && (
        <div>
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">Personal</div>
          <div className="thanos-card overflow-hidden">
            {personalSecrets.map((s) => (
              <SecretRow key={s.id} secret={s} onEdit={() => { setEditingSecret(s); setAdding(false); }} />
            ))}
          </div>
        </div>
      )}

      {teamSecrets.length > 0 && (
        <div>
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">Team</div>
          <div className="thanos-card overflow-hidden">
            {teamSecrets.map((s) => (
              <SecretRow key={s.id} secret={s} onEdit={() => { setEditingSecret(s); setAdding(false); }} />
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Schedules section
// ---------------------------------------------------------------------------

function ScheduleForm({
  schedule,
  scripts,
  onClose,
}: {
  schedule: RepoScheduleOut | null;
  scripts: RepoScriptOut[];
  onClose: () => void;
}) {
  const create = useCreateRepoSchedule();
  const update = useUpdateRepoSchedule();
  const editing = schedule !== null;

  const [scriptId, setScriptId] = useState(schedule?.repo_script_id ?? scripts[0]?.id ?? 0);
  const [cronExpression, setCronExpression] = useState(schedule?.cron_expression ?? "0 6 * * *");
  const [timezone, setTimezone] = useState(schedule?.timezone ?? "UTC");
  const [args, setArgs] = useState(schedule?.args ?? "");
  const [enabled, setEnabled] = useState(schedule?.enabled ?? true);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = cronExpression.trim();
    if (!isPlausibleCronExpression(trimmed)) {
      toast.error("Cron expression must have 5 space-separated fields (minute hour day month weekday)");
      return;
    }
    try {
      if (editing) {
        await update.mutateAsync({
          id: schedule.id,
          payload: { cron_expression: trimmed, timezone, args, enabled },
        });
        toast.success("Schedule updated");
      } else {
        await create.mutateAsync({
          repo_script_id: scriptId,
          cron_expression: trimmed,
          timezone,
          args,
          enabled,
        });
        toast.success("Schedule created");
      }
      onClose();
    } catch (err) {
      toast.error(getErrorMessage(err, editing ? "Failed to update schedule" : "Failed to create schedule"));
    }
  }

  const pending = create.isPending || update.isPending;

  return (
    <form onSubmit={submit} className="space-y-3 rounded-lg border border-thanos-border bg-thanos-panel/70 p-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="text-sm font-semibold text-thanos-text">
            {editing ? `Edit schedule #${schedule.id}` : "New schedule"}
          </div>
          <div className="text-xs text-thanos-text-dim">Pick a preset or write a cron expression.</div>
        </div>
        <button type="button" onClick={onClose} className="thanos-btn thanos-btn-sm">Cancel</button>
      </div>

      {!editing && (
        <label className="block text-xs text-thanos-text-dim">
          Script
          <select value={scriptId} onChange={(e) => setScriptId(Number(e.target.value))} className="thanos-input mt-1">
            {scripts.map((s) => (
              <option key={s.id} value={s.id}>{s.name} ({s.repo_name})</option>
            ))}
          </select>
        </label>
      )}

      <div className="flex flex-wrap gap-2">
        {CRON_PRESETS.map((p) => (
          <button key={p.label} type="button" onClick={() => setCronExpression(p.cron)} className="thanos-btn thanos-btn-sm">
            {p.label}
          </button>
        ))}
      </div>

      <div className="grid grid-cols-3 gap-3">
        <label className="block text-xs text-thanos-text-dim">
          Cron expression
          <input value={cronExpression} onChange={(e) => setCronExpression(e.target.value)} className="thanos-input mt-1" placeholder="0 6 * * *" />
        </label>
        <label className="block text-xs text-thanos-text-dim">
          Timezone
          <input value={timezone} onChange={(e) => setTimezone(e.target.value)} className="thanos-input mt-1" placeholder="UTC" />
        </label>
        <label className="block text-xs text-thanos-text-dim">
          Arguments
          <input value={args} onChange={(e) => setArgs(e.target.value)} className="thanos-input mt-1" placeholder="--dry-run" />
        </label>
      </div>

      <label className="flex items-center gap-2 text-xs text-thanos-text-dim">
        <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} className="accent-thanos-arc" />
        Enabled
      </label>

      <div className="rounded border border-thanos-gold/30 bg-thanos-gold/5 px-3 py-2 text-[11px] text-thanos-gold">
        ⚠ Scheduled runs execute as <b>you</b>, using your GitHub token and your secrets.
      </div>

      <div className="flex justify-end gap-2">
        <button type="button" onClick={onClose} className="thanos-btn thanos-btn-sm">Cancel</button>
        <button type="submit" disabled={pending} className="thanos-btn thanos-btn-sm thanos-btn-primary">
          {pending ? "Saving…" : editing ? "Save" : "Create"}
        </button>
      </div>
    </form>
  );
}

function ScheduleRow({
  schedule,
  onEdit,
}: {
  schedule: RepoScheduleOut;
  onEdit: () => void;
}) {
  const update = useUpdateRepoSchedule();
  const remove = useDeleteRepoSchedule();

  async function toggleEnabled() {
    try {
      await update.mutateAsync({
        id: schedule.id,
        payload: { enabled: !schedule.enabled },
      });
      toast.success(schedule.enabled ? "Schedule disabled" : "Schedule enabled");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to update schedule"));
    }
  }

  async function handleDelete() {
    if (!window.confirm(`Delete schedule for "${schedule.script_name}" (${schedule.cron_expression})?`)) return;
    try {
      await remove.mutateAsync(schedule.id);
      toast.success("Schedule deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete schedule"));
    }
  }

  return (
    <div className="thanos-anim-fade-in rounded-lg border border-thanos-border bg-thanos-panel-light/20 p-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-thanos-text">{schedule.cron_expression}</span>
            <span className="rounded bg-thanos-panel px-1.5 py-0.5 text-[10px] uppercase text-thanos-text-dim">{schedule.timezone}</span>
            <span className={schedule.enabled ? "text-[10px] text-thanos-green" : "text-[10px] text-thanos-text-dim"}>
              {schedule.enabled ? "enabled" : "disabled"}
            </span>
          </div>
          <div className="mt-1 text-xs text-thanos-text-dim">
            {schedule.script_name} · {schedule.repo_name}
            {schedule.owner_username && !schedule.is_owner && ` · ${schedule.owner_username}`}
          </div>
          <div className="mt-2 grid gap-1 text-[11px] text-thanos-text-dim md:grid-cols-2">
            <div>
              Next run:{" "}
              <span className={schedule.next_run_at ? "text-thanos-text" : "font-semibold text-thanos-red"}>
                {schedule.next_run_at ? fmtAgo(schedule.next_run_at) : "Never"}
              </span>
            </div>
            <div>Last triggered: {schedule.last_triggered_at ? fmtAgo(schedule.last_triggered_at) : "never"}</div>
          </div>
          {schedule.args && (
            <div className="mt-1 text-[11px] text-thanos-text-dim">Args: {schedule.args}</div>
          )}
        </div>
        {schedule.is_owner && (
          <div className="flex flex-wrap gap-2 lg:justify-end">
            <button onClick={toggleEnabled} className="thanos-btn thanos-btn-sm">
              {schedule.enabled ? "Disable" : "Enable"}
            </button>
            <button onClick={onEdit} className="thanos-btn thanos-btn-sm">Edit</button>
            <button onClick={() => void handleDelete()} className="thanos-btn thanos-btn-sm thanos-btn-danger">Delete</button>
          </div>
        )}
      </div>
    </div>
  );
}

function SchedulesSection({
  schedules,
  scripts,
}: {
  schedules: RepoScheduleOut[];
  scripts: RepoScriptOut[];
}) {
  const [adding, setAdding] = useState(false);
  const [editingSchedule, setEditingSchedule] = useState<RepoScheduleOut | null>(null);

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-1.5">
          <p className="text-xs text-thanos-text-dim">
            Cron schedules for your Runner scripts. Runs execute as you, using your GitHub token and secrets.
          </p>
          <SchedulesHelp />
        </div>
        <button
          onClick={() => { setAdding(true); setEditingSchedule(null); }}
          disabled={scripts.length === 0}
          title={scripts.length === 0 ? "Add a script first" : undefined}
          className="thanos-btn thanos-btn-sm thanos-btn-primary shrink-0"
        >
          + Add schedule
        </button>
      </div>

      {(adding || editingSchedule) && (
        // Same remount-on-target-change requirement as SecretForm above:
        // without it, editing schedule A then clicking B saves A's cron
        // expression, timezone and args against B.
        <ScheduleForm
          key={editingSchedule?.id ?? "new"}
          schedule={editingSchedule}
          scripts={scripts}
          onClose={() => { setAdding(false); setEditingSchedule(null); }}
        />
      )}

      {schedules.length === 0 && !adding && (
        <div className="py-8 text-center text-sm text-thanos-text-dim">
          No schedules yet — add one to run scripts on a timer.
        </div>
      )}

      <div className="space-y-3">
        {schedules.map((s) => (
          <ScheduleRow
            key={s.id}
            schedule={s}
            onEdit={() => { setEditingSchedule(s); setAdding(false); }}
          />
        ))}
      </div>
    </div>
  );
}

function ScriptFlow({ script }: { script: RepoScriptOut }) {
  const refreshFlow = useRefreshScriptFlow();
  const stages = ["Setup", ...script.flow];

  async function handleRefresh() {
    try {
      const res = await refreshFlow.mutateAsync(script.id);
      toast.success(res.stale ? "Flow refreshed (stale ref)" : "Flow refreshed");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to refresh flow"));
    }
  }

  return (
    <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-thanos-text-dim">
      {script.flow_updated_at ? (
        <span title={`Read from ${script.flow_ref} ${fmtAgo(script.flow_updated_at)}`} className="truncate">
          {stages.map((stage, index) => (
            <span key={`${stage}-${index}`} className={index === 0 ? "text-thanos-text-dim" : "text-thanos-text"}>
              {index > 0 && <span className="mx-1 text-thanos-text-dim">→</span>}
              {stage}
            </span>
          ))}
        </span>
      ) : (
        <span>flow not inspected yet</span>
      )}
      <button
        type="button"
        onClick={() => void handleRefresh()}
        disabled={refreshFlow.isPending}
        className="thanos-btn thanos-btn-sm px-2 py-0.5 text-[10px]"
      >
        {refreshFlow.isPending ? "Refreshing…" : "Refresh"}
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main page
// ---------------------------------------------------------------------------

export default function Runner() {
  const { data: repos = [], isLoading: reposLoading } = useGitRepos();
  const { data: scripts = [], isLoading: scriptsLoading } = useRepoScripts();
  const { data: teams = [] } = useTeams();
  const { data: secrets = [], isLoading: secretsLoading } = useSecrets();
  const { data: schedules = [], isLoading: schedulesLoading } = useRepoSchedules();
  const deleteRepo = useDeleteGitRepo();
  const deleteScript = useDeleteRepoScript();
  const sharingEnabled = useFeature("sharing");

  const [repoModal, setRepoModal] = useState<{ open: boolean; repo: GitRepoOut | null }>({ open: false, repo: null });
  const [scriptModal, setScriptModal] = useState<{ open: boolean; script: RepoScriptOut | null; repoId: number | null }>({ open: false, script: null, repoId: null });
  const [runningScript, setRunningScript] = useState<RepoScriptOut | null>(null);
  const [search, setSearch] = useState("");
  const [tab, setTab] = useState<Tab>("scripts");

  /** When sharing is off, pass no teams so all team-related UI disappears. */
  const visibleTeams = useMemo(() => (sharingEnabled ? teams : []), [sharingEnabled, teams]);
  const editableTeams = useMemo(() => visibleTeams.filter((t) => t.can_edit), [visibleTeams]);

  // Group repos: personal then team
  const personalRepos = useMemo(() => repos.filter((r) => r.team_id === null), [repos]);
  const teamRepos = useMemo(() => (sharingEnabled ? repos.filter((r) => r.team_id !== null) : []), [repos, sharingEnabled]);

  // Scripts grouped by repo
  const scriptsByRepo = useMemo(() => {
    const map = new Map<number, RepoScriptOut[]>();
    for (const s of scripts) {
      if (!map.has(s.repo_id)) map.set(s.repo_id, []);
      map.get(s.repo_id)!.push(s);
    }
    return map;
  }, [scripts]);

  // Search filter
  const matchesSearch = (text: string) =>
    !search || text.toLowerCase().includes(search.toLowerCase());

  const filteredPersonalRepos = useMemo(
    () => personalRepos.filter((r) => matchesSearch(r.name) || matchesSearch(r.description) || matchesSearch(r.url)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [personalRepos, search],
  );
  const filteredTeamRepos = useMemo(
    () => teamRepos.filter((r) => matchesSearch(r.name) || matchesSearch(r.description) || matchesSearch(r.url) || matchesSearch(r.team_name ?? "")),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [teamRepos, search],
  );

  async function handleDeleteRepo(repo: GitRepoOut) {
    if (!window.confirm(`Delete "${repo.name}" and all its scripts? This can't be undone.`)) return;
    try {
      await deleteRepo.mutateAsync(repo.id);
      toast.success("Repository deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete repository"));
    }
  }

  async function handleDeleteScript(script: RepoScriptOut) {
    if (!window.confirm(`Delete script "${script.name}"? This can't be undone.`)) return;
    try {
      await deleteScript.mutateAsync(script.id);
      toast.success("Script deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete script"));
    }
  }

  function renderScriptRow(script: RepoScriptOut) {
    return (
      <div
        key={script.id}
        className="thanos-anim-fade-in flex items-center justify-between gap-3 border-b border-thanos-border/40 px-4 py-2.5 last:border-b-0"
      >
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className={clsx("text-sm font-medium", script.is_enabled ? "text-thanos-text" : "text-thanos-text-dim line-through")}>
              {script.name}
            </span>
            <code className="truncate text-[11px] text-thanos-text-dim">{script.entry_path}</code>
            {normalizeVenvMode(script.venv_mode) === "on" && (
              <span className="rounded bg-thanos-panel px-1.5 py-0.5 text-[10px] text-thanos-text-dim">venv</span>
            )}
            {normalizeGoMode(script.go_mode) === "on" && (
              <span className="rounded bg-thanos-panel px-1.5 py-0.5 text-[10px] text-thanos-text-dim">go</span>
            )}
            {script.schedule_count > 0 && (
              <span className="rounded bg-thanos-gold/15 px-1.5 py-0.5 text-[10px] text-thanos-gold">
                {script.schedule_count} schedule{script.schedule_count !== 1 ? "s" : ""}
              </span>
            )}
            {script.team_id !== null && (
              <span className="rounded bg-thanos-arc/15 px-1.5 py-0.5 text-[10px] text-thanos-arc">
                {script.team_name}{!script.is_owner && script.owner_username ? ` · ${script.owner_username}` : ""}
              </span>
            )}
          </div>
          {script.description && (
            <div className="truncate text-xs text-thanos-text-dim">{script.description}</div>
          )}
          <ScriptFlow script={script} />
        </div>
        <div className="flex shrink-0 gap-1.5">
          <button
            onClick={() => setRunningScript(script)}
            disabled={!script.is_enabled}
            title={script.is_enabled ? "Run this script" : "Script is disabled"}
            className="thanos-btn thanos-btn-sm thanos-btn-primary"
          >
            ▶
          </button>
          {script.is_owner && (
            <>
              <button
                onClick={() => setScriptModal({ open: true, script, repoId: script.repo_id })}
                className="thanos-btn thanos-btn-sm"
              >
                Edit
              </button>
              <button
                onClick={() => void handleDeleteScript(script)}
                className="thanos-btn thanos-btn-sm thanos-btn-danger"
              >
                ✕
              </button>
            </>
          )}
        </div>
      </div>
    );
  }

  function renderRepoCard(repo: GitRepoOut) {
    const repoScripts = scriptsByRepo.get(repo.id) ?? [];
    const filteredScripts = repoScripts.filter(
      (s) => matchesSearch(s.name) || matchesSearch(s.description) || matchesSearch(s.entry_path),
    );

    return (
      <div key={repo.id} className="thanos-card thanos-anim-fade-in overflow-hidden">
        <div className="flex items-center justify-between gap-3 border-b border-thanos-border px-5 py-3.5">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-thanos-text">{repo.name}</span>
              <span className="truncate text-xs text-thanos-text-dim">{repo.url}</span>
              {repo.team_id !== null && (
                <span className="rounded bg-thanos-arc/15 px-1.5 py-0.5 text-[10px] text-thanos-arc">
                  {repo.team_name}{!repo.is_owner && repo.owner_username ? ` · ${repo.owner_username}` : ""}
                </span>
              )}
            </div>
            <div className="mt-0.5 text-xs text-thanos-text-dim">
              ref: {repo.default_ref} · {repo.script_count} script{repo.script_count !== 1 ? "s" : ""} · {fmtAgo(repo.updated_at)}
              {repo.description && ` · ${repo.description}`}
            </div>
          </div>
          <div className="flex shrink-0 gap-1.5">
            <button
              onClick={() => setScriptModal({ open: true, script: null, repoId: repo.id })}
              title="Add script to this repo"
              className="thanos-btn thanos-btn-sm thanos-btn-primary"
            >
              + Script
            </button>
            {repo.is_owner && (
              <>
                <button onClick={() => setRepoModal({ open: true, repo })} className="thanos-btn thanos-btn-sm">
                  Edit
                </button>
                <button onClick={() => void handleDeleteRepo(repo)} className="thanos-btn thanos-btn-sm thanos-btn-danger">
                  ✕
                </button>
              </>
            )}
          </div>
        </div>
        {filteredScripts.length > 0 && (
          <div>{filteredScripts.map(renderScriptRow)}</div>
        )}
      </div>
    );
  }

  function renderSection(label: string, items: GitRepoOut[], hint?: string) {
    if (items.length === 0) return null;
    return (
      <div className="space-y-3">
        <div className="flex items-baseline gap-2">
          <span className="text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">{label}</span>
          <span className="text-[10px] text-thanos-text-dim/70">{items.length}</span>
          {hint && <span className="ml-auto text-[10px] text-thanos-text-dim/70">{hint}</span>}
        </div>
        {items.map(renderRepoCard)}
      </div>
    );
  }

  const isLoading = reposLoading || scriptsLoading || secretsLoading || schedulesLoading;

  return (
    <div className="mx-auto max-w-5xl space-y-6 px-8 py-8">
      <header className="flex items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-1.5">
            <h1 className="text-2xl font-semibold text-thanos-text">Runner</h1>
            <RunnerHelp />
          </div>
          <p className="text-sm text-thanos-text-dim">
            Register a GitHub repo and scripts inside it — run them on the server with live streamed logs.
          </p>
        </div>
        {tab === "scripts" && (
          <button
            onClick={() => setRepoModal({ open: true, repo: null })}
            className="thanos-btn thanos-btn-primary shrink-0"
          >
            + Add repo
          </button>
        )}
      </header>

      {/* Tab bar */}
      <div className="flex gap-1 border-b border-thanos-border">
        {([
          { key: "scripts" as Tab, label: "Scripts & Repos" },
          { key: "secrets" as Tab, label: "Secrets" },
          { key: "schedules" as Tab, label: "Schedules" },
        ]).map((t) => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={clsx(
              "border-b-2 px-4 py-2 text-sm font-medium transition-colors",
              tab === t.key
                ? "border-thanos-arc text-thanos-arc"
                : "border-transparent text-thanos-text-dim hover:text-thanos-text"
            )}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === "scripts" && (
        <>
          <div className="flex items-center gap-2">
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search repos, scripts…"
              className="thanos-input max-w-sm"
            />
            <ScriptsHelp />
          </div>

          {isLoading ? (
            <p className="text-sm text-thanos-text-dim">Loading…</p>
          ) : repos.length === 0 ? (
            <div className="py-12 text-center text-sm text-thanos-text-dim">
              No repositories yet — add one to get started.
              {editableTeams.length > 0 && " Repos can be shared with your teams."}
            </div>
          ) : (
            <div className="space-y-6">
              {renderSection("Personal", filteredPersonalRepos)}
              {sharingEnabled && renderSection("Team", filteredTeamRepos, filteredTeamRepos.length > 0 ? "shared" : undefined)}
              {filteredPersonalRepos.length === 0 && filteredTeamRepos.length === 0 && search && (
                <p className="py-8 text-center text-sm text-thanos-text-dim">No repos or scripts match your search.</p>
              )}
            </div>
          )}
        </>
      )}

      {tab === "secrets" && (
        <SecretsSection secrets={secrets} teams={visibleTeams} />
      )}

      {tab === "schedules" && (
        <SchedulesSection schedules={schedules} scripts={scripts} />
      )}

      {/* Run panel overlay */}
      {runningScript && (
        <div className="fixed inset-x-0 bottom-0 z-40 mx-auto max-w-3xl p-4">
          <RunPanel script={runningScript} onClose={() => setRunningScript(null)} />
        </div>
      )}

      {/* Modals */}
      {repoModal.open && (
        <RepoModal
          repo={repoModal.repo}
          teams={visibleTeams}
          onClose={() => setRepoModal({ open: false, repo: null })}
        />
      )}
      {scriptModal.open && (
        <ScriptModal
          script={scriptModal.script}
          repos={repos}
          teams={visibleTeams}
          defaultRepoId={scriptModal.repoId}
          onClose={() => setScriptModal({ open: false, script: null, repoId: null })}
        />
      )}
    </div>
  );
}
