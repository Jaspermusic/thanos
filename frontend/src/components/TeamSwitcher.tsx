import { useEffect, memo } from "react";
import { useTeams } from "../api/hooks";
import { useTeamStore } from "../store/teamStore";
import { useUiPreferencesStore } from "../store/uiPreferencesStore";

/** Global "which application am I looking at" switcher, rendered in the top
 * bar on every page (next to the timezone panel) so it's always visible,
 * not just on the Calendar/Release-Trains pages that actually filter by it.
 * There is no "All Teams" aggregate option - exactly one team is always
 * selected, and it auto-resolves the moment the team list loads (or if the
 * persisted selection no longer exists): first to the user's chosen
 * "default application" (Settings page), falling back to the first team in
 * the list if no default was set or that team no longer exists. */
function TeamSwitcher() {
  const { data: teams = [] } = useTeams();
  const { selectedTeamId, setSelectedTeamId } = useTeamStore();
  const defaultTeamId = useUiPreferencesStore((s) => s.defaultTeamId);

  useEffect(() => {
    if (teams.length === 0) return;
    const stillValid = teams.some((t) => t.id === selectedTeamId);
    if (stillValid) return;
    const preferred = teams.some((t) => t.id === defaultTeamId) ? defaultTeamId : teams[0].id;
    setSelectedTeamId(preferred);
  }, [teams, selectedTeamId, setSelectedTeamId, defaultTeamId]);

  const selectedTeam = teams.find((t) => t.id === selectedTeamId) ?? null;

  if (teams.length === 0) return null;

  return (
    <div className="flex items-center gap-2">
      <select
        className="thanos-input w-auto min-w-[10rem] px-2.5 py-1.5 text-xs leading-normal"
        value={selectedTeamId ?? ""}
        onChange={(e) => setSelectedTeamId(e.target.value ? Number(e.target.value) : null)}
        title="Application team - filters the Calendar and Release Trains"
      >
        {teams.map((team) => (
          <option key={team.id} value={team.id}>
            {team.name}
            {team.can_edit ? "" : " (view only)"}
          </option>
        ))}
      </select>
      {selectedTeam && !selectedTeam.can_edit && (
        <span
          className="rounded bg-thanos-panel-light px-1.5 py-0.5 text-[10px] uppercase tracking-wide text-thanos-text-dim"
          title="You can view this team's calendar but only its editors (or a site admin) can make changes"
        >
          View only
        </span>
      )}
    </div>
  );
}

/**
 * Memoised because it sits in TimezoneBar, which re-renders once a second
 * to advance its clocks. TeamSwitcher takes no props, so a memo boundary
 * here stops that tick from re-rendering the team list and its store
 * subscriptions sixty times a minute.
 */
export default memo(TeamSwitcher);
