import { create } from "zustand";
import { persist } from "zustand/middleware";
import type { Role } from "../types";

interface AuthState {
  token: string | null;
  username: string | null;
  role: Role | null;
  setSession: (token: string, username: string, role: Role) => void;
  logout: () => void;
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set) => ({
      token: null,
      username: null,
      role: null,
      setSession: (token, username, role) => set({ token, username, role }),
      logout: () => set({ token: null, username: null, role: null }),
    }),
    { name: "thanos-auth" }
  )
);

export function hasRole(role: Role | null, minimum: Role): boolean {
  const rank: Record<Role, number> = { viewer: 0, operator: 1, admin: 2 };
  if (!role) return false;
  return rank[role] >= rank[minimum];
}
