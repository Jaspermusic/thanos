import { useEffect, useState } from "react";
import toast from "react-hot-toast";
import {
  useAddTeamMember,
  useCreateTeam,
  useCreateUser,
  useDeleteTeam,
  useDeleteUser,
  useTeamMembers,
  useTeams,
  useUpdateTeam,
  useUpdateTeamMember,
  useUpdateUser,
  useUsers,
} from "../api/hooks";
import { useAuthStore } from "../store/authStore";
import { getErrorMessage } from "../utils/errorMessage";
import type { Team, UserOut } from "../types";

export default function Users() {
  const { data: users = [], isLoading } = useUsers();
  const createUser = useCreateUser();
  const currentUsername = useAuthStore((s) => s.username);
  const [form, setForm] = useState({ username: "", password: "" });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form.username || !form.password) {
      toast.error("Username and password required");
      return;
    }
    try {
      // Accounts have no site role to choose: everyone is a viewer, and
      // edit access is granted per application below (TeamMembersPanel).
      await createUser.mutateAsync(form);
      toast.success("User created");
      setForm({ username: "", password: "" });
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to create user"));
    }
  }

  return (
    <div className="mx-auto max-w-3xl px-8 py-8">
      <header className="mb-6">
        <h1 className="text-2xl font-semibold text-thanos-text">Team Access</h1>
        <p className="text-sm text-thanos-text-dim">Manage who can view, operate, or administer Thanos.</p>
      </header>

      <form onSubmit={submit} className="thanos-card mb-6 grid grid-cols-3 gap-3 p-5">
        <input
          placeholder="username"
          value={form.username}
          onChange={(e) => setForm((f) => ({ ...f, username: e.target.value }))}
          className="thanos-input"
        />
        <input
          type="password"
          placeholder="password"
          value={form.password}
          onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
          className="thanos-input"
        />
        <button
          type="submit"
          className="rounded-md bg-thanos-arc px-4 py-2 text-sm font-semibold text-[#181a1e] hover:bg-thanos-arc/90"
        >
          + Add User
        </button>
      </form>

      {isLoading ? (
        <p className="text-thanos-text-dim">Loading…</p>
      ) : (
        <div className="thanos-card divide-y divide-thanos-border">
          {users.map((u) => (
            <UserRow key={u.id} user={u} isSelf={u.username === currentUsername} />
          ))}
        </div>
      )}

      <TeamsSection />
    </div>
  );
}

function UserRow({ user, isSelf }: { user: UserOut; isSelf: boolean }) {
  const updateUser = useUpdateUser();
  const deleteUser = useDeleteUser();
  const [changingPassword, setChangingPassword] = useState(false);
  const [newPassword, setNewPassword] = useState("");
  const [editingName, setEditingName] = useState(false);
  const [newUsername, setNewUsername] = useState(user.username);

  async function savePassword(e: React.FormEvent) {
    e.preventDefault();
    if (newPassword.length < 8) {
      toast.error("Password must be at least 8 characters");
      return;
    }
    try {
      await updateUser.mutateAsync({ id: user.id, payload: { password: newPassword } });
      toast.success(`Password reset for ${user.username}`);
      setNewPassword("");
      setChangingPassword(false);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to reset password"));
    }
  }

  async function saveUsername(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = newUsername.trim();
    if (!trimmed) {
      toast.error("Username cannot be empty");
      return;
    }
    if (trimmed === user.username) {
      setEditingName(false);
      return;
    }
    try {
      await updateUser.mutateAsync({ id: user.id, payload: { username: trimmed } });
      toast.success(
        isSelf ? `Username updated to "${trimmed}" - you'll need to log in again` : `Username updated to "${trimmed}"`
      );
      setEditingName(false);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to rename user"));
    }
  }

  async function toggleActive() {
    try {
      await updateUser.mutateAsync({ id: user.id, payload: { is_active: !user.is_active } });
      toast.success(user.is_active ? `${user.username} deactivated` : `${user.username} activated`);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to update user"));
    }
  }

  async function remove() {
    if (!window.confirm(`Delete user "${user.username}"? This cannot be undone.`)) return;
    try {
      await deleteUser.mutateAsync(user.id);
      toast.success("User deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete user"));
    }
  }

  return (
    <div className="px-5 py-3 text-sm">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          {editingName ? (
            <form onSubmit={saveUsername} className="flex items-center gap-1">
              <input
                value={newUsername}
                onChange={(e) => setNewUsername(e.target.value)}
                className="thanos-input w-40"
                autoFocus
              />
              <button type="submit" className="thanos-btn thanos-btn-sm">
                Save
              </button>
              <button
                type="button"
                onClick={() => {
                  setNewUsername(user.username);
                  setEditingName(false);
                }}
                className="thanos-btn thanos-btn-sm"
              >
                Cancel
              </button>
            </form>
          ) : (
            <span className={user.is_active ? "text-thanos-text" : "text-thanos-text-dim line-through"}>{user.username}</span>
          )}
          {user.role === "admin" && (
            <span className="rounded bg-thanos-panel-light px-2 py-0.5 text-[10px] uppercase text-thanos-arc">admin</span>
          )}
          {!user.is_active && (
            <span className="rounded bg-thanos-panel-light px-2 py-0.5 text-[10px] uppercase text-thanos-text-dim">disabled</span>
          )}
          {isSelf && <span className="text-[10px] text-thanos-text-dim">(you)</span>}
        </div>
        <div className="flex items-center gap-2">
          {!editingName && (
            <button onClick={() => setEditingName(true)} className="thanos-btn thanos-btn-sm">
              Rename
            </button>
          )}
          <button onClick={() => setChangingPassword((v) => !v)} className="thanos-btn thanos-btn-sm">
            {changingPassword ? "Cancel" : "Reset password"}
          </button>
          {!isSelf && (
            <button onClick={() => void toggleActive()} className="thanos-btn thanos-btn-sm">
              {user.is_active ? "Deactivate" : "Activate"}
            </button>
          )}
          {!isSelf && (
            <button onClick={() => void remove()} className="thanos-btn thanos-btn-danger thanos-btn-sm">
              Delete
            </button>
          )}
        </div>
      </div>
      {changingPassword && (
        <form onSubmit={savePassword} className="mt-2 flex items-center gap-2">
          <input
            type="password"
            placeholder="new password"
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
            className="thanos-input"
            autoFocus
          />
          <button type="submit" className="thanos-btn thanos-btn-sm">
            Save
          </button>
        </form>
      )}
    </div>
  );
}

function TeamsSection() {
  const { data: teams = [], isLoading } = useTeams();
  const createTeam = useCreateTeam();
  const [showForm, setShowForm] = useState(false);
  const [managing, setManaging] = useState<number | null>(null);
  const [form, setForm] = useState({ name: "", description: "" });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form.name.trim()) {
      toast.error("Name is required");
      return;
    }
    try {
      await createTeam.mutateAsync(form);
      toast.success("Team created");
      setForm({ name: "", description: "" });
      setShowForm(false);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to create team — a team with this name may already exist"));
    }
  }

  return (
    <div className="mt-10">
      <header className="mb-4 flex items-center justify-between">
        <div>
          <h2 className="text-xl font-semibold text-thanos-text">Application Teams</h2>
          <p className="text-sm text-thanos-text-dim">
            Each team owns its own Calendar and Release Trains. Anyone can view any team's calendar, but only that
            team's editors (or a site admin) can make changes.
          </p>
        </div>
        <button onClick={() => setShowForm((s) => !s)} className="thanos-btn thanos-btn-primary">
          {showForm ? "Cancel" : "+ New Team"}
        </button>
      </header>

      {showForm && (
        <form onSubmit={submit} className="thanos-card mb-6 grid gap-3 p-5 md:grid-cols-2">
          <label className="text-xs text-thanos-text-dim">
            Display name
            <input
              className="thanos-input mt-1"
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
              placeholder="ATSEv2"
            />
          </label>
          <label className="text-xs text-thanos-text-dim">
            Description (optional)
            <input
              className="thanos-input mt-1"
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
            />
          </label>
          <div className="flex items-end justify-end md:col-span-2">
            <button type="submit" className="thanos-btn thanos-btn-primary">
              Create Team
            </button>
          </div>
        </form>
      )}

      {isLoading ? (
        <p className="text-thanos-text-dim">Loading…</p>
      ) : teams.length === 0 ? (
        <p className="thanos-card p-6 text-center text-thanos-text-dim">No teams configured yet.</p>
      ) : (
        <div className="space-y-3">
          {teams.map((team) => (
            <TeamCard key={team.id} team={team} expanded={managing === team.id} onToggle={() => setManaging(managing === team.id ? null : team.id)} />
          ))}
        </div>
      )}
    </div>
  );
}

function TeamCard({ team, expanded, onToggle }: { team: Team; expanded: boolean; onToggle: () => void }) {
  const updateTeam = useUpdateTeam();
  const deleteTeam = useDeleteTeam();
  const [editing, setEditing] = useState(false);
  const [editForm, setEditForm] = useState({ name: team.name, description: team.description });

  useEffect(() => {
    if (editing) return;
    setEditForm({ name: team.name, description: team.description });
  }, [editing, team.description, team.name]);

  async function saveEdit(e: React.FormEvent) {
    e.preventDefault();
    try {
      await updateTeam.mutateAsync({ id: team.id, payload: editForm });
      toast.success("Team updated");
      setEditing(false);
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to update team"));
    }
  }

  async function remove() {
    if (!window.confirm(`Delete team "${team.name}"? This only works if it owns no tasks or release trains.`)) return;
    try {
      await deleteTeam.mutateAsync(team.id);
      toast.success("Team deleted");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to delete team — reassign or delete its tasks/release trains first"));
    }
  }

  return (
    <div className="thanos-card p-5">
      <div className="flex items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div>
            <div className="text-sm font-semibold text-thanos-text">{team.name}</div>
            <div className="text-xs text-thanos-text-dim">
              key: {team.key}
              {team.description && <> · {team.description}</>}
            </div>
          </div>
        </div>
        <div className="flex gap-2">
          <button onClick={() => setEditing((v) => !v)} className="thanos-btn thanos-btn-sm">
            {editing ? "Close" : "Edit"}
          </button>
          <button onClick={onToggle} className="thanos-btn thanos-btn-sm">
            {expanded ? "Hide Editors" : "Manage Editors"}
          </button>
          <button onClick={() => void remove()} className="thanos-btn thanos-btn-danger thanos-btn-sm">
            Delete
          </button>
        </div>
      </div>

      {editing && (
        <form onSubmit={saveEdit} className="mt-4 grid gap-3 border-t border-thanos-border pt-4 md:grid-cols-2">
          <label className="text-xs text-thanos-text-dim">
            Display name
            <input
              className="thanos-input mt-1"
              value={editForm.name}
              onChange={(e) => setEditForm((f) => ({ ...f, name: e.target.value }))}
            />
          </label>
          <label className="text-xs text-thanos-text-dim">
            Description
            <input
              className="thanos-input mt-1"
              value={editForm.description}
              onChange={(e) => setEditForm((f) => ({ ...f, description: e.target.value }))}
            />
          </label>
          <div className="flex items-end justify-end md:col-span-2">
            <button type="submit" className="thanos-btn thanos-btn-primary">
              Save Changes
            </button>
          </div>
        </form>
      )}

      {expanded && <TeamMembersPanel teamId={team.id} />}
    </div>
  );
}

function TeamMembersPanel({ teamId }: { teamId: number }) {
  const { data: members = [], isLoading } = useTeamMembers(teamId);
  const { data: users = [] } = useUsers();
  const addMember = useAddTeamMember();
  const updateMember = useUpdateTeamMember();
  const [newMemberUserId, setNewMemberUserId] = useState("");

  // Everyone already has view access by default, and admins already have
  // edit access to every team automatically - neither is worth managing
  // here. This panel only cares about explicitly granting/revoking
  // "editor" access for regular (non-admin) users.
  const editorMembers = members.filter(
    (m) => m.role === "editor" && users.find((u) => u.id === m.user_id)?.role !== "admin"
  );
  const addableUsers = users.filter(
    (u) => u.role !== "admin" && !editorMembers.some((m) => m.user_id === u.id)
  );

  async function addSelected(e: React.FormEvent) {
    e.preventDefault();
    if (!newMemberUserId) {
      toast.error("Pick a user to grant edit access to");
      return;
    }
    const userId = Number(newMemberUserId);
    try {
      // Every user already has a default 'viewer' membership row on every
      // team (see backend seed.ensure_default_viewer_memberships), so
      // granting edit access almost always means promoting that existing
      // row rather than creating a new one.
      const existing = members.find((m) => m.user_id === userId);
      if (existing) {
        await updateMember.mutateAsync({ teamId, memberId: existing.id, payload: { role: "editor" } });
      } else {
        await addMember.mutateAsync({ teamId, payload: { user_id: userId, role: "editor" } });
      }
      toast.success("Edit access granted");
      setNewMemberUserId("");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to grant edit access"));
    }
  }

  async function revoke(memberId: number, username: string) {
    if (!window.confirm(`Remove ${username}'s edit access to this team? They'll keep view access like everyone else.`)) return;
    try {
      // Demote back to 'viewer' rather than deleting the row outright, so
      // the "everyone can always view" default stays intact.
      await updateMember.mutateAsync({ teamId, memberId, payload: { role: "viewer" } });
      toast.success("Edit access removed");
    } catch (err) {
      toast.error(getErrorMessage(err, "Failed to remove edit access"));
    }
  }

  return (
    <div className="mt-4 border-t border-thanos-border pt-4">
      <div className="mb-2 text-xs uppercase tracking-wider text-thanos-text-dim">
        Editors <span className="normal-case text-thanos-text-dim/70">— everyone else already has view access</span>
      </div>
      {isLoading ? (
        <p className="text-thanos-text-dim">Loading…</p>
      ) : editorMembers.length === 0 ? (
        <p className="text-sm text-thanos-text-dim">No editors added yet — grant edit access below.</p>
      ) : (
        <div className="mb-4 divide-y divide-thanos-border rounded border border-thanos-border">
          {editorMembers.map((member) => (
            <div key={member.id} className="flex items-center justify-between px-3 py-2 text-sm">
              <span className="text-thanos-text">{member.username}</span>
              <button onClick={() => void revoke(member.id, member.username)} className="text-xs text-thanos-text-dim hover:text-thanos-red">
                remove edit access
              </button>
            </div>
          ))}
        </div>
      )}

      {addableUsers.length > 0 && (
        <form onSubmit={addSelected} className="flex flex-wrap items-end gap-3">
          <label className="text-xs text-thanos-text-dim">
            Grant edit access to
            <select
              value={newMemberUserId}
              onChange={(e) => setNewMemberUserId(e.target.value)}
              className="thanos-input mt-1"
            >
              <option value="">— select —</option>
              {addableUsers.map((u) => (
                <option key={u.id} value={u.id}>
                  {u.username}
                </option>
              ))}
            </select>
          </label>
          <button type="submit" className="thanos-btn thanos-btn-sm">
            Add Editor
          </button>
        </form>
      )}
    </div>
  );
}
