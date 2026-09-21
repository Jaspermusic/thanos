import { useMemo, useState } from "react";
import toast from "react-hot-toast";
import { useFreezes, useFreezeSyncStatus, useTriggerFreezeSync } from "../api/hooks";
import FreezeChip from "../components/FreezeChip";
import { FREEZE_HEX, type FreezeEnvironment } from "../types";
import { useIsOperator } from "../hooks/useIsOperator";
import { formatTz, useActiveTimezone } from "../store/timezoneStore";
import { format } from "date-fns";
import { parseServerDate } from "../utils/serverDate";
import { useUiConfig } from "../hooks/useDeploymentConfig";
import { useNow } from "../hooks/useNow";

type Filter = "upcoming" | "active" | "past" | "all";

/** Dedicated, full-page view of the SNOW freeze calendar - the calendar page
 * itself only surfaces a "next freeze" glance card so the grid stays
 * uncluttered; this page is where you come to browse/search the full list. */
export default function Freezes() {
  const [filter, setFilter] = useState<Filter>("upcoming");
  const [envFilter, setEnvFilter] = useState<FreezeEnvironment | "all">("all");
  const [search, setSearch] = useState("");

  const { zone } = useActiveTimezone();
  const canSync = useIsOperator().allowed;

  // Window width is operator-tunable; the times are pinned to midnight so
  // the query key only changes once a day rather than on every render.
  const ui = useUiConfig();
  const start = format(new Date(Date.now() - ui.freezes_days_back * 86400000), "yyyy-MM-dd'T'00:00:00");
  const end = format(new Date(Date.now() + ui.freezes_days_ahead * 86400000), "yyyy-MM-dd'T'00:00:00");
  const { data: freezes = [], isLoading } = useFreezes(start, end);
  const { data: syncStatus } = useFreezeSyncStatus();
  const triggerSync = useTriggerFreezeSync();

  // A ticking clock, not `Date.now()` read during render: the latter is a
  // new value on every render (so the useMemo below never actually
  // memoised) yet is never refreshed on its own, so a window that starts
  // while the page is open would stay listed as "upcoming" indefinitely.
  const now = useNow();

  const filtered = useMemo(() => {
    return freezes
      .filter((f) => (envFilter === "all" ? true : f.environment === envFilter))
      .filter((f) => f.name.toLowerCase().includes(search.toLowerCase()))
      .filter((f) => {
        const s = parseServerDate(f.start_at).getTime();
        const e = parseServerDate(f.end_at).getTime();
        if (filter === "active") return s <= now && e >= now;
        if (filter === "upcoming") return s > now;
        if (filter === "past") return e < now;
        return true;
      })
      .sort((a, b) => parseServerDate(a.start_at).getTime() - parseServerDate(b.start_at).getTime());
  }, [freezes, envFilter, search, filter, now]);

  return (
    <div className="flex h-full flex-col gap-4 px-6 py-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold text-thanos-text">Change Freezes</h1>
          <p className="text-sm text-thanos-text-dim">
            Live PROD/CERT blackout windows synced daily from ServiceNow · {freezes.length} tracked
          </p>
        </div>
        {canSync && (
          <button
            onClick={() =>
              toast.promise(triggerSync.mutateAsync(), {
                loading: "Syncing…",
                success: "Synced",
                error: "Sync failed",
              })
            }
            disabled={triggerSync.isPending}
            className="rounded-md border border-thanos-border px-3 py-1.5 text-xs text-thanos-text-dim hover:border-thanos-arc hover:text-thanos-arc"
          >
            Sync now
          </button>
        )}
      </header>

      <div className="thanos-card flex flex-wrap items-center gap-4 p-3 text-xs text-thanos-text-dim">
        <div>
          Status:{" "}
          <span className={syncStatus?.success ? "text-thanos-green" : "text-thanos-red"}>
            {syncStatus?.success ? "OK" : "Attention"}
          </span>
        </div>
        <div>Last synced: {syncStatus?.last_success_at ? formatTz(syncStatus.last_success_at, zone) : "never"}</div>
        {syncStatus?.message && <div className="truncate">{syncStatus.message}</div>}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {(["upcoming", "active", "past", "all"] as Filter[]).map((f) => (
          <button
            key={f}
            onClick={() => setFilter(f)}
            className={`rounded-md border px-3 py-1.5 text-xs capitalize transition-colors ${
              filter === f
                ? "border-thanos-arc/40 bg-thanos-arc/10 text-thanos-arc"
                : "border-thanos-border text-thanos-text-dim hover:text-thanos-text"
            }`}
          >
            {f}
          </button>
        ))}
        <span className="mx-1 h-4 w-px bg-thanos-border" />
        <button
          onClick={() => setEnvFilter("all")}
          className={`rounded-md border px-3 py-1.5 text-xs transition-colors ${
            envFilter === "all" ? "border-thanos-arc/40 bg-thanos-arc/10 text-thanos-arc" : "border-thanos-border text-thanos-text-dim"
          }`}
        >
          all envs
        </button>
        <button onClick={() => setEnvFilter("prod")} className={envFilter !== "prod" ? "opacity-40" : ""}>
          <FreezeChip env="prod" />
        </button>
        <button onClick={() => setEnvFilter("cert")} className={envFilter !== "cert" ? "opacity-40" : ""}>
          <FreezeChip env="cert" />
        </button>
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search freeze name…"
          className="thanos-input ml-auto w-64"
        />
      </div>

      <div className="thanos-card flex-1 overflow-y-auto p-0">
        {isLoading && <p className="p-4 text-xs text-thanos-text-dim">Loading…</p>}
        {!isLoading && filtered.length === 0 && <p className="p-4 text-xs text-thanos-text-dim">No freezes match this filter.</p>}
        <ul className="divide-y divide-thanos-border">
          {filtered.map((f) => {
            const active = parseServerDate(f.start_at).getTime() <= now && parseServerDate(f.end_at).getTime() >= now;
            return (
              <li key={f.id} className="flex items-center gap-4 px-4 py-3">
                <FreezeChip env={f.environment} />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-sm font-medium text-thanos-text">{f.name}</div>
                  <div className="text-[11px] text-thanos-text-dim">
                    {formatTz(f.start_at, zone)} → {formatTz(f.end_at, zone)}
                  </div>
                </div>
                {active && (
                  <span className="shrink-0 text-[10px] font-semibold uppercase" style={{ color: FREEZE_HEX[f.environment] }}>
                    ● active
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
