import { useEffect, useState } from "react";
import clsx from "clsx";
import { formatInTimeZone } from "date-fns-tz";
import { useTimezoneStore } from "../store/timezoneStore";
import { useUiPreferencesStore } from "../store/uiPreferencesStore";
import { useFeature } from "../hooks/useDeploymentConfig";
import TeamSwitcher from "./TeamSwitcher";

/** Slim top bar: which application team you're viewing + live clock per
 * timezone + the "active" timezone selector that every date/time in the
 * app (calendar grid, freeze windows, task timestamps) renders against.
 * Rendered once in AppLayout so both are visible on every page.
 *
 * The zone list itself is per-user and fully customisable from Settings -
 * this bar just renders whatever the account has configured. */
export default function TimezoneBar() {
  const zones = useTimezoneStore((s) => s.zones);
  const tz = useTimezoneStore((s) => s.tz);
  const setTz = useTimezoneStore((s) => s.setTz);
  const active = zones.find((z) => z.code === tz) ?? zones[0];
  const clockFormat = useUiPreferencesStore((s) => s.clockFormat);
  const teamsEnabled = useFeature("teams");
  const [now, setNow] = useState(() => new Date());
  const clockFmt = clockFormat === "12h" ? "hh:mm:ss a" : "HH:mm:ss";

  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(id);
  }, []);

  return (
    <div className="flex h-11 shrink-0 items-center justify-between border-b border-thanos-border bg-thanos-panel px-5 font-mono text-xs">
      <div className="flex items-center gap-4">
        {teamsEnabled && (
          <>
            <TeamSwitcher />
            <span className="h-4 w-px bg-thanos-border" />
          </>
        )}
        {zones.map((entry) => (
          <button
            key={entry.code}
            onClick={() => setTz(entry.code)}
            title={entry.label}
            className={clsx(
              "flex items-center gap-1.5 rounded px-2 py-1 transition-colors",
              tz === entry.code
                ? "border border-thanos-arc/50 bg-thanos-arc/10 text-thanos-arc"
                : "text-thanos-text-dim hover:text-thanos-text"
            )}
          >
            <span className="font-semibold">{entry.code}</span>
            <span className="tabular-nums">{formatInTimeZone(now, entry.zone, clockFmt)}</span>
          </button>
        ))}
      </div>
      {active && (
        <div className="text-thanos-text-dim">
          Active timezone:{" "}
          <span className="font-semibold text-thanos-arc">{active.label}</span>
          <span className="mx-2 text-thanos-border">|</span>
          {formatInTimeZone(now, active.zone, "EEE, MMM d yyyy")}
        </div>
      )}
    </div>
  );
}

