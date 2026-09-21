import { useState } from "react";
import toast from "react-hot-toast";
import { useRunRepoScript } from "../api/gitHooks";
import { useRunLogStream } from "../hooks/useRunLogStream";
import type { RepoScriptOut } from "../types/git";

/** Runs a Runner script attached to a calendar task / release train slot and
 * streams its live output. Runner scripts have no typed parameter form (only
 * free-text positional args), so this is intentionally a single "Run" button
 * plus an optional args field rather than the old registry's per-param form. */
export default function ScriptRunPanel({
  script,
  taskRef,
  onClose,
}: {
  script: RepoScriptOut;
  taskRef: string;
  onClose?: () => void;
}) {
  const [args, setArgs] = useState("");
  const [runId, setRunId] = useState<string | null>(null);
  const runMutation = useRunRepoScript();
  const log = useRunLogStream(runId);

  async function handleRun() {
    try {
      const res = await runMutation.mutateAsync({
        id: script.id,
        payload: { task_ref: taskRef, args: args.trim() ? args.trim().split(/\s+/) : [] },
      });
      setRunId(res.run_id);
      if (res.warning) toast(res.warning, { icon: "⚠️" });
    } catch {
      toast.error("Failed to start script");
    }
  }

  return (
    <div className="thanos-card p-4">
      <div className="mb-3 flex items-center justify-between">
        <div>
          <div className="text-sm font-semibold text-thanos-text">{script.name}</div>
          <div className="text-xs text-thanos-text-dim">{script.description || script.repo_name}</div>
        </div>
        {onClose && (
          <button onClick={onClose} className="text-thanos-text-dim hover:text-thanos-text">
            ✕
          </button>
        )}
      </div>

      <label className="mb-3 block text-xs text-thanos-text-dim">
        Args (optional)
        <input
          value={args}
          onChange={(e) => setArgs(e.target.value)}
          placeholder="space-separated arguments"
          className="mt-1 w-full rounded border border-thanos-border bg-thanos-panel-light px-2 py-1 text-sm text-thanos-text outline-none focus:border-thanos-arc"
        />
      </label>

      <button
        onClick={handleRun}
        disabled={runMutation.isPending || (runId !== null && !log.done)}
        className="mb-3 rounded-md bg-thanos-arc px-4 py-1.5 text-sm font-semibold text-[#181a1e] hover:bg-thanos-arc/90 disabled:opacity-40"
      >
        {runId && !log.done ? "Running…" : "▶ Run Script"}
      </button>

      {runId && (
        <div className="rounded-md border border-thanos-border bg-black/60 p-3 font-mono text-xs">
          <div className="mb-1 flex items-center justify-between text-thanos-text-dim">
            <span>run: {runId}</span>
            {log.done && log.status && (
              <span className={log.status.success ? "text-thanos-green" : "text-thanos-red"}>
                {log.status.success ? "✓ success" : `✗ failed (${log.status.returncode ?? "?"})`}
              </span>
            )}
          </div>
          <div className="max-h-56 overflow-y-auto whitespace-pre-wrap text-thanos-text">
            {log.connecting && "connecting…"}
            {log.lines.join("\n")}
            {!log.done && <span className="animate-pulse text-thanos-arc">▊</span>}
          </div>
        </div>
      )}
    </div>
  );
}
