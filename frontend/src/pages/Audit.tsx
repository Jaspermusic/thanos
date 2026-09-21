import { useMemo, useState } from "react";
import { format } from "date-fns";
import { AUDIT_MAX_LIMIT, useAuditLog, useAuditPageSize } from "../api/hooks";
import { useAuthStore } from "../store/authStore";
import { parseServerDate } from "../utils/serverDate";

export default function Audit() {
  const pageSize = useAuditPageSize();
  const [limit, setLimit] = useState(pageSize);
  const { data: entries = [], isLoading, isFetching } = useAuditLog(limit);
  const role = useAuthStore((s) => s.role);

  // The server already returns newest-first; sorting here as well is a
  // cheap guard against two entries sharing a timestamp, and it is done
  // once per data change rather than on every render.
  const ordered = useMemo(
    () => entries.slice().sort((a, b) => b.timestamp.localeCompare(a.timestamp)),
    [entries]
  );
  // If we got a full page back there is probably more behind it.
  const hasMore = entries.length >= limit && limit < AUDIT_MAX_LIMIT;

  return (
    <div className="mx-auto max-w-5xl px-8 py-8">
      <header className="mb-6">
        <h1 className="text-2xl font-semibold text-thanos-text">Audit Log</h1>
        <p className="text-sm text-thanos-text-dim">
          {role === "admin"
            ? "Every login, mutation, and script run — full traceability."
            : "Activity involving your account — logins, changes you made, and anything an admin did to your account."}
        </p>
      </header>

      {isLoading ? (
        <p className="text-thanos-text-dim">Loading…</p>
      ) : (
        <div className="thanos-card divide-y divide-thanos-border">
          {ordered.map((e) => (
              <div key={e.id} className="flex items-center justify-between px-5 py-3 text-sm">
                <div>
                  <span className="font-mono text-xs text-thanos-arc">{e.action}</span>
                  <span className="ml-2 text-thanos-text">{e.target}</span>
                  <div className="text-xs text-thanos-text-dim">
                    by {e.actor} {e.ip && `· ${e.ip}`}
                  </div>
                </div>
                <span className="text-xs text-thanos-text-dim">{format(parseServerDate(e.timestamp), "MMM d, HH:mm:ss")}</span>
              </div>
          ))}
          {ordered.length === 0 && <p className="px-5 py-4 text-sm text-thanos-text-dim">Nothing recorded yet.</p>}
        </div>
      )}

      {!isLoading && hasMore && (
        <div className="mt-4 flex justify-center">
          <button
            onClick={() => setLimit((current) => Math.min(current + pageSize, AUDIT_MAX_LIMIT))}
            disabled={isFetching}
            className="thanos-btn thanos-btn-sm"
          >
            {isFetching ? "Loading…" : `Load ${pageSize} more`}
          </button>
        </div>
      )}
    </div>
  );
}
