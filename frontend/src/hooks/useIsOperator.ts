import { useTeams } from "../api/hooks";
import { hasRole, useAuthStore } from "../store/authStore";

export interface OperatorAccess {
  /** True once we know the user may perform operator actions. */
  allowed: boolean;
  /** True while team memberships are still loading and `allowed` is not yet trustworthy. */
  loading: boolean;
}

/**
 * Whether the current user may perform "operator" actions: running and
 * registering scripts, managing script schedules, triggering a freeze
 * sync, and reading the audit log.
 *
 * Note that environment tags are deliberately NOT in this list: they are a
 * single global taxonomy whose rename rewrites task rows across every
 * team, so the API restricts mutating them to site admins.
 *
 * Accounts no longer carry a site-wide operator role - everybody is
 * created as a viewer and the only thing that varies is which
 * applications they were granted *editor* access to. So the rule is:
 * site admin (or a legacy operator account), or editor on at least one
 * application. This mirrors `has_any_editor_membership` on the server;
 * the two must agree or the UI will offer buttons that 403.
 *
 * `loading` matters for route guards: treating "teams not fetched yet" as
 * "not allowed" would bounce a legitimate editor off /audit on a cold
 * page load, before their memberships had even arrived.
 */
export function useIsOperator(): OperatorAccess {
  const role = useAuthStore((s) => s.role);
  const { data: teams, isPending } = useTeams();
  if (hasRole(role, "operator")) return { allowed: true, loading: false };
  if (teams === undefined) return { allowed: false, loading: isPending };
  return { allowed: teams.some((team) => team.my_role === "editor"), loading: false };
}
