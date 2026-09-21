import { useEffect, useState } from "react";
import toast from "react-hot-toast";
import {
  useCloudAccessCheck,
  useCloudObjects,
  useCloudPush,
  useCloudStatus,
  useDeleteCloudObject,
  useDownloadCloudObject,
  useRestoreFromCloud,
  useRestoreLatestFromCloud,
  useUpdateCloudSettings,
  type CloudAccessCheck,
  type CloudObject,
} from "../api/hooks";
import { getErrorMessage } from "../utils/errorMessage";
import { formatBytes } from "../utils/formatBytes";
import { parseServerDate } from "../utils/serverDate";

function whenText(iso: string | null): string {
  if (!iso) return "never";
  const date = parseServerDate(iso);
  if (Number.isNaN(date.getTime())) return "never";
  const minutes = Math.round((Date.now() - date.getTime()) / 60000);
  const relative =
    minutes < 1 ? "just now" : minutes < 60 ? `${minutes}m ago` : minutes < 1440 ? `${Math.round(minutes / 60)}h ago` : `${Math.round(minutes / 1440)}d ago`;
  return `${date.toLocaleString()} (${relative})`;
}

/** Bucket timestamps come straight from gcloud as RFC 3339 with a zone, so
 * they're safe for `new Date` - unlike our own API's naive UTC strings. */
function objectWhen(iso: string | null): string {
  if (!iso) return "-";
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? iso : parsed.toLocaleString();
}

function HealthBadge({ ok, label }: { ok: boolean; label: string }) {
  return (
    <span
      className={`rounded px-2 py-0.5 text-xs font-medium ${
        ok ? "bg-thanos-green/15 text-thanos-green" : "bg-thanos-red/15 text-thanos-red"
      }`}
    >
      {label}
    </span>
  );
}

function SettingsForm({
  bucketUri,
  intervalHours,
  keep,
  enabled,
}: {
  bucketUri: string;
  intervalHours: number;
  keep: number;
  enabled: boolean;
}) {
  const update = useUpdateCloudSettings();
  const [uri, setUri] = useState(bucketUri);
  const [hours, setHours] = useState(String(intervalHours));
  const [retain, setRetain] = useState(String(keep));

  // Adopt server values whenever they change underneath us (another admin,
  // or the initial load landing after this component mounted).
  useEffect(() => setUri(bucketUri), [bucketUri]);
  useEffect(() => setHours(String(intervalHours)), [intervalHours]);
  useEffect(() => setRetain(String(keep)), [keep]);

  const dirty = uri !== bucketUri || hours !== String(intervalHours) || retain !== String(keep);
  const hoursNum = Number(hours);
  const retainNum = Number(retain);
  // `type="number"` inputs still allow an empty value, and `Number("")` is
  // 0 rather than NaN - so an emptied field would otherwise save silently
  // as "every 0 hours" instead of surfacing as invalid.
  const hoursValid = hours.trim() !== "" && Number.isFinite(hoursNum) && hoursNum >= 1 && hoursNum <= 24;
  const retainValid = retain.trim() !== "" && Number.isFinite(retainNum) && retainNum >= 2 && retainNum <= 500;
  const invalid = !hoursValid || !retainValid;

  async function save() {
    if (invalid) return;
    try {
      await update.mutateAsync({
        bucket_uri: uri.trim(),
        interval_hours: hoursNum,
        keep: retainNum,
      });
      toast.success("Off-site backup settings saved");
    } catch (err) {
      toast.error(getErrorMessage(err, "Could not save settings"));
    }
  }

  async function toggle() {
    try {
      const next = await update.mutateAsync({ enabled: !enabled });
      toast.success(next.enabled ? "Automatic off-site backup is on" : "Automatic off-site backup is off");
    } catch (err) {
      toast.error(getErrorMessage(err, "Could not change that"));
    }
  }

  return (
    <div className="space-y-3">
      <label className="block">
        <span className="text-xs text-thanos-text-dim">Bucket destination</span>
        <input
          value={uri}
          onChange={(e) => setUri(e.target.value)}
          spellCheck={false}
          placeholder="gs://my-bucket/atsev2/thanos-data"
          className="thanos-input mt-1 w-full font-mono text-sm"
        />
      </label>
      <div className="flex flex-wrap gap-3">
        <label className="block">
          <span className="text-xs text-thanos-text-dim">Every (hours)</span>
          <input
            type="number"
            min={1}
            max={24}
            value={hours}
            onChange={(e) => setHours(e.target.value)}
            className="thanos-input mt-1 w-24 text-sm"
          />
        </label>
        <label className="block">
          <span className="text-xs text-thanos-text-dim">Keep last</span>
          <input
            type="number"
            min={2}
            max={500}
            value={retain}
            onChange={(e) => setRetain(e.target.value)}
            className="thanos-input mt-1 w-24 text-sm"
          />
        </label>
        <div className="flex items-end gap-2">
          <button
            onClick={() => void save()}
            disabled={!dirty || invalid || update.isPending}
            className="thanos-btn thanos-btn-primary thanos-btn-sm"
          >
            {update.isPending ? "Saving…" : "Save settings"}
          </button>
          <button onClick={() => void toggle()} disabled={update.isPending} className="thanos-btn thanos-btn-sm">
            {enabled ? "Turn automatic backup off" : "Turn automatic backup on"}
          </button>
        </div>
      </div>
      {dirty && invalid ? (
        <p className="text-xs text-thanos-red">
          "Every (hours)" must be 1-24 and "Keep last" must be 2-500 to save.
        </p>
      ) : null}
      <p className="text-xs text-thanos-text-dim">
        Changes apply immediately - no restart needed. Retention only prunes timestamped archives; the fixed
        <span className="font-mono"> thanos-data-latest.tar.gz</span> pointer is always kept.
      </p>
    </div>
  );
}

function AccessCheckResult({ result }: { result: CloudAccessCheck }) {
  return (
    <div className="mt-3 rounded border border-thanos-border p-3 text-xs">
      <p className="mb-2 text-thanos-text">
        {result.ok ? "All bucket permissions look good." : "Something is wrong with bucket access:"}
      </p>
      <ul className="space-y-1">
        {result.checks.map((check) => (
          <li key={check.name} className="flex items-start gap-2">
            <span className={check.ok ? "text-thanos-green" : "text-thanos-red"}>{check.ok ? "✓" : "✕"}</span>
            <span className="text-thanos-text-dim">
              <span className="text-thanos-text">{check.name}</span>
              {check.detail ? ` - ${check.detail}` : ""}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function ObjectRow({ object }: { object: CloudObject }) {
  const restore = useRestoreFromCloud();
  const remove = useDeleteCloudObject();
  const download = useDownloadCloudObject();
  const [mode, setMode] = useState<"idle" | "restore" | "delete">("idle");
  const [typed, setTyped] = useState("");

  async function handleRestore() {
    try {
      const result = await restore.mutateAsync({ name: object.name, confirm: typed });
      toast.success(`Restored from ${result.object_name}. A snapshot of the previous state was kept locally.`);
      setMode("idle");
      setTyped("");
    } catch (err) {
      toast.error(getErrorMessage(err, "Restore failed"));
    }
  }

  async function handleDelete() {
    try {
      await remove.mutateAsync(object.name);
      toast.success(`Deleted ${object.name} from the bucket`);
      setMode("idle");
    } catch (err) {
      toast.error(getErrorMessage(err, "Delete failed"));
    }
  }

  async function handleDownload() {
    try {
      await download.mutateAsync(object.name);
    } catch (err) {
      toast.error(getErrorMessage(err, "Download failed"));
    }
  }

  return (
    <div className="px-4 py-2 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate font-mono text-xs text-thanos-text">
            {object.name}
            {object.is_latest && (
              <span className="ml-2 rounded bg-thanos-arc/15 px-1.5 py-0.5 font-sans text-[10px] uppercase tracking-wide text-thanos-arc">
                latest
              </span>
            )}
          </p>
          <p className="text-xs text-thanos-text-dim">
            {objectWhen(object.updated_at)} · {formatBytes(object.size_bytes)}
          </p>
        </div>
        <div className="flex shrink-0 gap-2">
          <button onClick={() => void handleDownload()} disabled={download.isPending} className="thanos-btn thanos-btn-sm">
            Download
          </button>
          <button onClick={() => setMode("restore")} disabled={restore.isPending} className="thanos-btn thanos-btn-sm">
            Restore
          </button>
          <button
            onClick={() => setMode("delete")}
            disabled={remove.isPending}
            className="thanos-btn thanos-btn-ghost thanos-btn-sm text-thanos-red"
          >
            Delete
          </button>
        </div>
      </div>

      {mode === "restore" && (
        <div className="mt-2 rounded border border-thanos-red/50 bg-thanos-red/10 p-3 text-sm">
          <p className="text-thanos-text">
            This replaces the entire live database with the contents of this archive - every task, user, note and
            audit entry created since it was taken will be gone. A snapshot of the current state is saved locally
            first, so this can itself be undone. Type the archive name to confirm.
          </p>
          <input
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder={object.name}
            spellCheck={false}
            className="thanos-input mt-2 w-full font-mono text-xs"
          />
          <div className="mt-2 flex gap-2">
            <button
              onClick={() => void handleRestore()}
              disabled={typed !== object.name || restore.isPending}
              className="thanos-btn thanos-btn-danger thanos-btn-sm"
            >
              {restore.isPending ? "Restoring…" : "Yes, restore this backup"}
            </button>
            <button
              onClick={() => {
                setMode("idle");
                setTyped("");
              }}
              className="thanos-btn thanos-btn-sm"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {mode === "delete" && (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
          <span className="text-thanos-text-dim">Delete this archive from the bucket permanently?</span>
          <button
            onClick={() => void handleDelete()}
            disabled={remove.isPending}
            className="thanos-btn thanos-btn-danger thanos-btn-sm"
          >
            {remove.isPending ? "Deleting…" : "Yes, delete"}
          </button>
          <button onClick={() => setMode("idle")} className="thanos-btn thanos-btn-sm">
            Cancel
          </button>
        </div>
      )}
    </div>
  );
}

function RestoreLatestButton() {
  const restoreLatest = useRestoreLatestFromCloud();
  const [confirming, setConfirming] = useState(false);
  const [typed, setTyped] = useState("");

  async function run() {
    try {
      const result = await restoreLatest.mutateAsync(typed);
      toast.success(`Restored from ${result.object_name}`);
      setConfirming(false);
      setTyped("");
    } catch (err) {
      toast.error(getErrorMessage(err, "Restore failed"));
    }
  }

  if (!confirming) {
    return (
      <button onClick={() => setConfirming(true)} className="thanos-btn thanos-btn-sm">
        Restore latest from bucket
      </button>
    );
  }

  return (
    <div className="w-full rounded border border-thanos-red/50 bg-thanos-red/10 p-3 text-sm">
      <p className="text-thanos-text">
        Pull the newest archive from the bucket and make it the live database. Use this on a freshly cloned server -
        it needs no filename. Type <span className="font-semibold">RESTORE</span> to confirm.
      </p>
      <input
        value={typed}
        onChange={(e) => setTyped(e.target.value)}
        placeholder="RESTORE"
        className="thanos-input mt-2 w-full text-sm"
      />
      <div className="mt-2 flex gap-2">
        <button
          onClick={() => void run()}
          disabled={typed.trim().toUpperCase() !== "RESTORE" || restoreLatest.isPending}
          className="thanos-btn thanos-btn-danger thanos-btn-sm"
        >
          {restoreLatest.isPending ? "Restoring…" : "Yes, restore the latest backup"}
        </button>
        <button
          onClick={() => {
            setConfirming(false);
            setTyped("");
          }}
          className="thanos-btn thanos-btn-sm"
        >
          Cancel
        </button>
      </div>
    </div>
  );
}

export default function CloudBackupPanel() {
  const { data: status, isLoading } = useCloudStatus();
  const objects = useCloudObjects(Boolean(status?.configured));
  const push = useCloudPush();
  const check = useCloudAccessCheck();
  const [checkResult, setCheckResult] = useState<CloudAccessCheck | null>(null);

  async function handlePush() {
    try {
      const result = await push.mutateAsync();
      toast.success(`Uploaded ${result.object_name} (${formatBytes(result.size_bytes)})`);
    } catch (err) {
      toast.error(getErrorMessage(err, "Off-site backup failed"));
    }
  }

  async function handleCheck() {
    try {
      const result = await check.mutateAsync();
      setCheckResult(result);
      if (result.ok) toast.success("Bucket access is fully working");
      else toast.error("Bucket access has problems - see the details below");
    } catch (err) {
      setCheckResult(null);
      toast.error(getErrorMessage(err, "Access check failed"));
    }
  }

  if (isLoading || !status) return <p className="text-sm text-thanos-text-dim">Loading…</p>;

  const healthy = Boolean(status.last_success_at) && !status.last_error;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <HealthBadge ok={status.enabled} label={status.enabled ? `Automatic · every ${status.interval_hours}h` : "Automatic backup OFF"} />
        <HealthBadge ok={healthy} label={healthy ? "Last backup OK" : status.last_success_at ? "Last attempt failed" : "No backup yet"} />
        <span className="text-xs text-thanos-text-dim">
          Last success: {whenText(status.last_success_at)}
          {status.last_object ? ` · ${status.last_object} (${formatBytes(status.last_size_bytes)})` : ""}
        </span>
      </div>

      {status.last_error && (
        <div className="rounded border border-thanos-red/50 bg-thanos-red/10 p-3">
          <p className="text-xs font-semibold text-thanos-text">Last attempt failed ({whenText(status.last_run_at)})</p>
          <pre className="mt-1 whitespace-pre-wrap break-words text-xs text-thanos-text-dim">{status.last_error}</pre>
        </div>
      )}

      <SettingsForm
        bucketUri={status.bucket_uri}
        intervalHours={status.interval_hours}
        keep={status.keep}
        enabled={status.enabled}
      />

      <div className="flex flex-wrap items-center gap-2">
        <button
          onClick={() => void handlePush()}
          disabled={push.isPending || !status.configured}
          className="thanos-btn thanos-btn-primary thanos-btn-sm"
        >
          {push.isPending ? "Uploading…" : "Back up to bucket now"}
        </button>
        <button onClick={() => void handleCheck()} disabled={check.isPending} className="thanos-btn thanos-btn-sm">
          {check.isPending ? "Checking…" : "Test bucket access"}
        </button>
        <RestoreLatestButton />
      </div>

      {checkResult && <AccessCheckResult result={checkResult} />}

      <div>
        <div className="mb-2 flex items-center justify-between">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-thanos-text-dim">In the bucket</h3>
          <button
            onClick={() => void objects.refetch()}
            disabled={objects.isFetching}
            className="thanos-btn thanos-btn-ghost thanos-btn-sm"
          >
            {objects.isFetching ? "Refreshing…" : "Refresh"}
          </button>
        </div>
        {objects.isError ? (
          <p className="text-xs text-thanos-red">{getErrorMessage(objects.error, "Could not list the bucket")}</p>
        ) : objects.data && objects.data.length > 0 ? (
          <div className="thanos-card divide-y divide-thanos-border overflow-hidden">
            {objects.data.map((object) => (
              <ObjectRow key={object.name} object={object} />
            ))}
          </div>
        ) : (
          <p className="text-xs text-thanos-text-dim">
            {objects.isLoading ? "Loading…" : "No archives in the bucket yet - run a backup to create the first one."}
          </p>
        )}
      </div>
    </div>
  );
}
