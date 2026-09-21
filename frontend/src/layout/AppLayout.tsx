import { useState } from "react";
import clsx from "clsx";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import ErrorBoundary from "../components/ErrorBoundary";
import PreferencesSync from "../components/PreferencesSync";
import TimezoneBar from "../components/TimezoneBar";
import { useTodayTodoCount } from "../api/todoHooks";
import { useIsOperator } from "../hooks/useIsOperator";
import { useBranding, useDeploymentConfig, useIsLocalMode, type Feature } from "../hooks/useDeploymentConfig";
import { hasRole, useAuthStore } from "../store/authStore";
import type { Role } from "../types";

interface NavEntry {
  to: string;
  label: string;
  icon: string;
  minRole: Role;
  /** When set, the item is only shown if this feature is in the backend's
   * enabled-features list. Omit for items visible in every mode. */
  feature?: Feature;
}

const TOP_NAV: NavEntry[] = [{ to: "/dashboard", label: "Dashboard", icon: "◎", minRole: "viewer" }];

const RELEASE_OPS_NAV: NavEntry[] = [
  { to: "/calendar", label: "Calendar", icon: "▦", minRole: "viewer" },
  { to: "/calendar/config", label: "Config", icon: "⚙", minRole: "operator" },
  { to: "/freezes", label: "Freezes", icon: "❄", minRole: "viewer", feature: "freezes" },
  { to: "/recurring", label: "Release Trains", icon: "↻", minRole: "viewer", feature: "release_trains" },
  { to: "/runner", label: "Runner", icon: "⎔", minRole: "viewer", feature: "runner" },
];

const BOTTOM_NAV: NavEntry[] = [
  { to: "/todo", label: "To-Do List", icon: "☑", minRole: "viewer", feature: "todo" },
  { to: "/notes", label: "Notes", icon: "✎", minRole: "viewer", feature: "notes" },
  { to: "/audit", label: "Audit Log", icon: "▤", minRole: "operator", feature: "audit_log" },
  { to: "/users", label: "Users", icon: "◈", minRole: "admin", feature: "user_management" },
  { to: "/admin", label: "Admin", icon: "❖", minRole: "admin" },
  { to: "/settings", label: "Settings", icon: "⚙", minRole: "viewer" },
];

const NAV_PIN_KEY = "thanos-nav-sidebar-open";
const RELEASE_OPS_GROUP_KEY = "thanos-nav-release-ops-open";

function readStoredOpenState(key: string): boolean {
  try {
    return localStorage.getItem(key) !== "0";
  } catch {
    return true;
  }
}

function writeStoredOpenState(key: string, open: boolean): void {
  try {
    localStorage.setItem(key, open ? "1" : "0");
  } catch {
    // Ignore storage failures (private mode / restrictive browser policy).
  }
}

function NavItem({
  to,
  icon,
  label,
  navOpen,
  badge,
}: {
  to: string;
  icon: string;
  label: string;
  navOpen: boolean;
  badge?: number;
}) {
  // Zero is deliberately not rendered: the badge exists to say "there is
  // something left today", so once today's list is clear it disappears
  // entirely rather than sitting there showing a 0.
  const showBadge = typeof badge === "number" && badge > 0;
  return (
    <NavLink
      to={to}
      end
      title={!navOpen ? (showBadge ? `${label} (${badge} due today)` : label) : undefined}
      className={({ isActive }) =>
        clsx(
          "thanos-nav-item flex items-center gap-3 rounded-lg px-3 py-2 font-medium transition-colors duration-150",
          !navOpen && "justify-center px-0",
          isActive
            ? "bg-thanos-arc/10 text-thanos-arc border border-thanos-arc/40"
            : "text-thanos-text-dim hover:bg-thanos-panel-light hover:text-thanos-text"
        )
      }
    >
      <span className="w-4 text-center">{icon}</span>
      {navOpen && <span className="flex-1">{label}</span>}
      {showBadge && (
        <span
          // Just the number - no pill, no ring. When the rail is collapsed
          // it tucks against the icon so it stays visible without the
          // label to sit beside.
          className={clsx("text-xs font-semibold tabular-nums text-thanos-arc", !navOpen && "-ml-1 self-start")}
          aria-label={`${badge} due today`}
        >
          {badge}
        </span>
      )}
    </NavLink>
  );
}

export default function AppLayout() {
  const { username, role, logout } = useAuthStore();
  const operator = useIsOperator();
  const todayTodoCount = useTodayTodoCount();
  const { data: config } = useDeploymentConfig();
  const branding = useBranding();
  const isLocal = useIsLocalMode();
  const enabledFeatures = config?.features ?? [];
  // "Operator" is no longer a site role - it means editor access on at
  // least one application (see useIsOperator), so nav visibility has to
  // consult memberships rather than the token's role claim alone.
  const canSee = (n: NavEntry) => {
    if (n.minRole === "operator" ? !operator.allowed : !hasRole(role, n.minRole)) return false;
    // `config` is undefined until the request lands; treating that as
    // "everything enabled" matches useFeature() and avoids a flash where
    // nav items disappear and then reappear.
    if (n.feature && config && !enabledFeatures.includes(n.feature)) return false;
    return true;
  };
  const navigate = useNavigate();
  const location = useLocation();
  const [navOpen, setNavOpen] = useState(() => readStoredOpenState(NAV_PIN_KEY));
  const [releaseOpsOpen, setReleaseOpsOpen] = useState(() => readStoredOpenState(RELEASE_OPS_GROUP_KEY));

  function toggleNav() {
    setNavOpen((prev) => {
      const next = !prev;
      writeStoredOpenState(NAV_PIN_KEY, next);
      return next;
    });
  }

  function toggleReleaseOps() {
    setReleaseOpsOpen((prev) => {
      const next = !prev;
      writeStoredOpenState(RELEASE_OPS_GROUP_KEY, next);
      return next;
    });
  }

  return (
    <div className="flex h-screen w-full bg-thanos-bg text-thanos-text">
      {/* Pulls this account's saved settings (theme, timezone, default
          application...) and keeps the server copy in step - so they
          follow the person, not the browser. Renders nothing. */}
      <PreferencesSync />
      <aside
        className={clsx(
          "flex shrink-0 flex-col border-r border-thanos-border bg-thanos-panel transition-[width] duration-150",
          navOpen ? "w-60" : "w-14"
        )}
      >
        <div className={clsx("flex items-center gap-2 border-b border-thanos-border px-5 py-5", !navOpen && "justify-center px-0")}>
          {/* Always rendered (just visually hidden when collapsed) so the
              header keeps a constant height whether pinned or not - if we
              unmounted this on collapse, the shorter header would shift the
              pin toggle and every button below it up a few pixels each time
              the sidebar was pinned/unpinned. */}
          <div className={clsx(!navOpen && "invisible")}>
            <div className="text-lg font-semibold tracking-wide text-thanos-text">{branding.name.toUpperCase()}</div>
            {branding.tagline ? (
              <div className="text-[10px] uppercase tracking-widest text-thanos-text-dim">{branding.tagline}</div>
            ) : null}
          </div>
        </div>

        <div className={clsx("px-3 pt-3", !navOpen && "px-0 flex justify-center")}>
          <button onClick={toggleNav} title={navOpen ? "Unpin sidebar - use full width" : "Pin sidebar back"} className="thanos-btn thanos-btn-sm">
            <span aria-hidden>{navOpen ? "«" : "»"}</span>
            {navOpen && "Unpin"}
          </button>
        </div>

        <nav className="flex-1 space-y-1 overflow-y-auto px-3 py-4">
          {TOP_NAV.filter(canSee).map((n) => (
            <NavItem key={n.to} {...n} navOpen={navOpen} />
          ))}

          <div className={clsx("pt-2", !navOpen && "flex justify-center")}>
            {navOpen ? (
              <button onClick={toggleReleaseOps} className="flex w-full items-center justify-between rounded-md px-3 py-1.5 text-[10px] font-semibold uppercase tracking-widest text-thanos-text-dim hover:text-thanos-text">
                Release Ops
                <span className={clsx("transition-transform duration-150", !releaseOpsOpen && "-rotate-90")}>▾</span>
              </button>
            ) : (
              <div className="my-1 h-px w-6 bg-thanos-border" />
            )}
          </div>

          {(navOpen ? releaseOpsOpen : true) && (
            <div className="space-y-1">
              {RELEASE_OPS_NAV.filter(canSee).map((n) => (
                <NavItem key={n.to} {...n} navOpen={navOpen} />
              ))}
            </div>
          )}

          <div className={clsx("pt-2", !navOpen && "flex justify-center")}>
            {navOpen && <div className="h-px w-full bg-thanos-border" />}
            {!navOpen && <div className="my-1 h-px w-6 bg-thanos-border" />}
          </div>

          {BOTTOM_NAV.filter(canSee).map((n) => (
            <NavItem key={n.to} {...n} navOpen={navOpen} badge={n.to === "/todo" ? todayTodoCount : undefined} />
          ))}
        </nav>

        <div className={clsx("border-t border-thanos-border px-4 py-4", !navOpen && "px-2")}>
          {navOpen && (
            <div className="mb-2 text-xs text-thanos-text-dim">
              Signed in as <span className="text-thanos-text">{username}</span>
              <span className="ml-1 rounded bg-thanos-panel-light px-1.5 py-0.5 text-[10px] uppercase text-thanos-arc">{role}</span>
            </div>
          )}
          <button
            onClick={() => {
              logout();
              navigate("/login");
            }}
            title="Sign out"
            className="w-full rounded-md border border-thanos-border py-1.5 text-xs text-thanos-text-dim hover:border-thanos-red hover:text-thanos-red"
          >
            {navOpen ? "Sign out" : "⏻"}
          </button>
          {/* Deliberately quiet: nobody needs to read this every day, but
              anyone who hits a problem and goes looking for "who do I ask
              about this thing?" finds an answer without having to guess.
              The full address is in the tooltip and the mailto link. */}
          {navOpen && branding.supportEmail && (
            <a
              href={`mailto:${branding.supportEmail}?subject=${encodeURIComponent(branding.name)}`}
              title={`Built by ${branding.supportEmail} - get in touch about bugs, ideas or access`}
              className="mt-3 block text-center text-[10px] text-thanos-text-dim/50 transition-colors hover:text-thanos-text-dim"
            >
              built by {branding.supportEmail}
            </a>
          )}
          {isLocal && navOpen && (
            <div
              className="mt-2 text-center text-[10px] uppercase tracking-widest text-thanos-text-dim/50"
              title="Running in local (single-user) mode"
            >
              Local
            </div>
          )}
        </div>
      </aside>

      <main className="flex flex-1 flex-col overflow-hidden">
        <TimezoneBar />
        <div className="flex-1 overflow-y-auto">
          {/* Keyed on the route so navigating away from a page that
              crashed clears the error instead of pinning the user there. */}
          <ErrorBoundary resetKey={location.pathname}>
            <Outlet />
          </ErrorBoundary>
        </div>
      </main>
    </div>
  );
}
