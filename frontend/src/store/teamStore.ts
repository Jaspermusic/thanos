import { create } from "zustand";
import { persist } from "zustand/middleware";

interface TeamState {
  /** The currently selected team id for the Calendar/Recurring pages.
   * `null` only ever means "no team chosen yet" (e.g. before the team list
   * has loaded, or the persisted id no longer exists) - callers should
   * auto-resolve it to a real team as soon as the team list is available.
   * There is no "All Teams" aggregate view; every page always shows a
   * single team's calendar. Persisted so a user's last choice survives a
   * page reload. */
  selectedTeamId: number | null;
  setSelectedTeamId: (id: number | null) => void;
}

export const useTeamStore = create<TeamState>()(
  persist(
    (set) => ({
      selectedTeamId: null,
      setSelectedTeamId: (id) => set({ selectedTeamId: id }),
    }),
    { name: "thanos-selected-team" }
  )
);

