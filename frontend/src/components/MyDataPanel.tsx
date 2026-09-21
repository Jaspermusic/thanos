/**
 * "My data" - one person's own copy of their Thanos data in a bucket.
 *
 * The counterpart to the admin's off-site backup panel, but scoped to the
 * signed-in user. It exists to answer one question: "I've been running
 * Thanos on my laptop and the team now has a server - how do I move my
 * stuff across?" Push here, pull there.
 *
 * Deliberately small: a destination, two buttons, and a list. Everything
 * that needs explaining lives behind the 'i' rather than on the page.
 */
import { useState } from "react";
import { formatDistanceToNow } from "date-fns";
import toast from "react-hot-toast";
import InfoBubble, { InfoCode, InfoLine } from "./InfoBubble";
import {
  useDeleteMySyncObject,
  useMySyncCheck,
  useMySyncObjects,
  useMySyncPull,
  useMySyncPush,
  useMySyncStatus,
  useUpdateMySyncSettings,
  type CloudAccessCheck,
  type UserSyncImportCounts,
} from "../api/hooks";
import { getErrorMessage } from "../utils/errorMessage";
import { parseServerDate } from "../utils/serverDate";

function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const index = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / 1024 ** index).toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

function formatWhen(value: string | null): string {
  if (!value) return "never";
  try {
    return formatDistanceToNow(parseServerDate(value), { addSuffix: true });
  } catch {
    return "unknown";
  }
}

/** Turns the import counts into one plain sentence, so a pull reports what
 * it actually did instead of a bare "success". */
function describeImport(counts: UserSyncImportCounts): string {
  const parts: string[] = [];
  const add = (n: number, label: string) => {
    if (n > 0) parts.push(`${n} ${label}${n === 1 ? "" : "s"}`);
  };
  add(counts.notes, "note");
  add(counts.todo_folders, "folder");
  add(counts.todo_items, "to-do");
  add(counts.apps, "app");
  add(counts.releases, "release");
  add(counts.tasks, "task");
  add(counts.release_trains, "release train");
  if (parts.length === 0) return "Nothing new — everything in that archive is already here.";
  return `Added ${parts.join(", ")}.`;
}

export default function MyDataPanel() {
  const { data: status, isLoading } = useMySyncStatus();
  const [showObjects, setShowObjects] = useState(false);
  const { data: objects = [], isLoading: objectsLoading, error: objectsError } = useMySyncObjects(showObjects);

  const updateSettings = useUpdateMySyncSettings();
  const push = useMySyncPush();
  const pull = useMySyncPull();
  const check = useMySyncCheck();
  const remove = useDeleteMySyncObject();

  const [bucketDraft, setBucketDraft] = useState<string | null>(null);
  const [checkResult, setCheckResult] = useState<CloudAccessCheck | null>(null);

  // `null` means "not being edited", so the field keeps showing the saved
  // value until the user actually types - without this an in-flight save
  // would blank the box.
  const bucketValue = bucketDraft ?? status?.bucket_uri ?? "";
  const dirty = bucketDraft !== null && bucketDraft !== (status?.bucket_uri ?? "");

  async function saveBucket() {
    try {
      await updateSettings.mutateAsync({ bucket_uri: bucketValue.trim() });
      setBucketDraft(null);
      setCheckResult(null);
      toast.success(bucketValue.trim() ? "Bucket saved" : "Using the shared bucket");
    } catch (err) {
      toast.error(getErrorMessage(err, "Could not save that bucket"));
    }
  }

  async function runPush() {
    try {
      const result = await push.mutateAsync();
      toast.success(`Pushed ${formatBytes(result.size_bytes)} to your bucket`);
    } catch (err) {
      toast.error(getErrorMessage(err, "Push failed"));
    }
  }

  async function runPull(name: string) {
    try {
      const counts = await pull.mutateAsync(name);
      toast.success(describeImport(counts));
      if (counts.skipped_teams.length > 0) {
        // Not an error: the pull worked, but some data had nowhere to go
        // and the user needs to know which teams to ask for access to.
        toast(
          `Skipped data for ${counts.skipped_teams.join(", ")} — you need edit access to those applications here.`,
          { duration: 8000 },
        );
      }
    } catch (err) {
      toast.error(getErrorMessage(err, "Pull failed"));
    }
  }

  async function runCheck() {
    try {
      setCheckResult(await check.mutateAsync());
    } catch (err) {
      toast.error(getErrorMessage(err, "Could not reach that bucket"));
    }
  }

  async function runDelete(name: string) {
    if (!window.confirm(`Delete ${name} from your bucket? This cannot be undone.`)) return;
    try {
      await remove.mutateAsync(name);
      toast.success("Archive deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Could not delete that archive"));
    }
  }

  if (isLoading) return <p className="text-xs text-thanos-text-dim">Loading…</p>;

  const busy = push.isPending || pull.isPending || check.isPending;

  return (
    <div className="space-y-4">
      <div>
        <label className="mb-1 flex items-center gap-2 text-xs text-thanos-text-dim" htmlFor="my-bucket">
          Your bucket
          <InfoBubble label="How my data works" title="Moving your data between machines" width="w-96">
            <InfoLine term="Push">
              Writes a copy of your notes, to-do lists, and the applications you can edit to a bucket.
            </InfoLine>
            <InfoLine term="Pull">
              Reads a copy back. It only ever <b className="text-thanos-text">adds what's missing</b> — nothing
              you have here is changed or deleted, so running it twice is safe.
            </InfoLine>
            <InfoLine term="Your own bucket">
              Paste something like <InfoCode>gs://my-bucket/thanos/me</InfoCode>. Leave it blank and Thanos keeps
              your copy in your own folder inside the shared bucket instead.
            </InfoLine>
            <InfoLine term="Teams">
              Applications only come across if the same application exists where you're pulling and you have edit
              access to it. Anything that doesn't is listed for you afterwards.
            </InfoLine>
          </InfoBubble>
        </label>
        <div className="flex gap-2">
          <input
            id="my-bucket"
            value={bucketValue}
            onChange={(e) => setBucketDraft(e.target.value)}
            placeholder="gs://my-bucket/thanos/me — or leave blank to use the shared bucket"
            className="thanos-input flex-1 font-mono text-xs"
            spellCheck={false}
          />
          <button
            type="button"
            onClick={saveBucket}
            disabled={!dirty || updateSettings.isPending}
            className="thanos-btn text-xs disabled:opacity-40"
          >
            Save
          </button>
        </div>

        {status && (
          <p className="mt-1.5 text-[11px] text-thanos-text-dim">
            {status.configured ? (
              <>
                Your data goes to <code className="text-thanos-arc">{status.effective_uri}</code>
                {status.destination_kind === "shared" && " (your folder in the shared bucket)"}
              </>
            ) : (
              <span className="text-thanos-gold">{status.configuration_error}</span>
            )}
          </p>
        )}
      </div>

      {status && (
        <div className="grid grid-cols-2 gap-3 text-[11px] text-thanos-text-dim">
          <div>
            Last push: <span className="text-thanos-text">{formatWhen(status.last_push_at)}</span>
            {status.last_size_bytes > 0 && ` · ${formatBytes(status.last_size_bytes)}`}
          </div>
          <div>
            Last pull: <span className="text-thanos-text">{formatWhen(status.last_pull_at)}</span>
          </div>
        </div>
      )}

      {status?.last_error && (
        <p className="rounded border border-thanos-red/40 bg-thanos-red/10 px-3 py-2 text-[11px] text-thanos-red">
          {status.last_error}
        </p>
      )}

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          onClick={runPush}
          disabled={busy || !status?.configured}
          className="thanos-btn-primary text-xs disabled:opacity-40"
        >
          {push.isPending ? "Pushing…" : "Push my data"}
        </button>        <button
          type="button"
          onClick={() => setShowObjects((v) => !v)}
          disabled={!status?.configured}
          className="thanos-btn text-xs disabled:opacity-40"
        >
          {showObjects ? "Hide copies" : "Show my copies"}
        </button>
        <button
          type="button"
          onClick={runCheck}
          disabled={busy || !status?.configured}
          className="thanos-btn text-xs disabled:opacity-40"
        >
          {check.isPending ? "Testing…" : "Test access"}
        </button>
      </div>

      <label className="flex items-center gap-2 text-[11px] text-thanos-text-dim">
        <input
          type="checkbox"
          checked={status?.auto_push ?? false}
          disabled={!status?.configured || updateSettings.isPending}
          onChange={(e) => {
            updateSettings
              .mutateAsync({ auto_push: e.target.checked })
              .catch((err) => toast.error(getErrorMessage(err, "Could not change that setting")));
          }}
          className="accent-thanos-arc"
        />
        Push automatically every 3 hours
      </label>

      {checkResult && (
        <div className="space-y-1 rounded border border-thanos-border bg-thanos-panel-light p-3 text-[11px]">
          {checkResult.checks.map((item) => (
            <div key={item.name} className="flex gap-2">
              <span className={item.ok ? "text-thanos-green" : "text-thanos-red"}>{item.ok ? "✓" : "✕"}</span>
              <span className="text-thanos-text">{item.name}</span>
              <span className="min-w-0 flex-1 truncate text-thanos-text-dim" title={item.detail}>
                {item.detail}
              </span>
            </div>
          ))}
        </div>
      )}

      {showObjects && (
        <div className="space-y-1">
          {objectsLoading && <p className="text-xs text-thanos-text-dim">Loading…</p>}
          {objectsError && (
            <p className="text-xs text-thanos-red">{getErrorMessage(objectsError, "Could not list your bucket")}</p>
          )}
          {!objectsLoading && !objectsError && objects.length === 0 && (
            <p className="text-xs text-thanos-text-dim">Nothing here yet — push once to create your first copy.</p>
          )}
          {objects.map((obj) => (
            <div
              key={obj.name}
              className="flex items-center gap-3 rounded border border-thanos-border bg-thanos-panel-light px-3 py-2 text-[11px]"
            >
              <span className="min-w-0 flex-1 truncate font-mono text-thanos-text" title={obj.name}>
                {obj.name}
                {obj.is_latest && <span className="ml-2 text-thanos-arc">newest</span>}
              </span>
              <span className="shrink-0 text-thanos-text-dim">{formatBytes(obj.size_bytes)}</span>
              <button
                type="button"
                onClick={() => runPull(obj.name)}
                disabled={busy}
                className="shrink-0 text-thanos-arc hover:underline disabled:opacity-40"
              >
                {pull.isPending ? "Pulling…" : "Pull"}
              </button>
              <button
                type="button"
                onClick={() => runDelete(obj.name)}
                disabled={remove.isPending}
                className="shrink-0 text-thanos-text-dim hover:text-thanos-red disabled:opacity-40"
              >
                Delete
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
