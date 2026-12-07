import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import clsx from "clsx";
import { formatDistanceToNow } from "date-fns";
import toast from "react-hot-toast";
import { useCreateNote, useDeleteNote, useNotes, useReorderNotes, useUpdateNote } from "../api/notesHooks";
import { useTeams } from "../api/hooks";
import NotesHelp from "../components/NotesHelp";
import { parseServerDate } from "../utils/serverDate";
import { LAST_NOTE_KEY, readLastSelectionId, writeLastSelection } from "../utils/lastSelection";
import { useFeature } from "../hooks/useDeploymentConfig";
import { useDragSort, type DragSortResult } from "../hooks/useDragSort";
import {
  applyTextEdit,
  continueList,
  indentSelection,
  outdentSelection,
  toggleBullet,
  toggleChecked,
  toggleCheckbox,
  toggleNumbered,
} from "../utils/notepadEditing";
import type { Note, NoteUpdate } from "../types/notes";

const AUTOSAVE_DELAY_MS = 600;

interface Draft {
  title: string;
  content: string;
}

/** The last state we know the server has, and the stamp it carried. */
interface Baseline {
  draft: Draft;
  updatedAt: string;
}

function draftFromNote(note: Note): Draft {
  return {
    title: note.title,
    content: note.content,
  };
}

function sameDraft(a: Draft, b: Draft): boolean {
  return a.title === b.title && a.content === b.content;
}

/** Module scope so its identity is stable across renders - `useDragSort`
 * memoises on it. */
function getNoteId(note: Note): number {
  return note.id;
}

export default function Notes() {
  const [search, setSearch] = useState("");
  const { data: notes = [], isLoading, refetch: refetchNotes } = useNotes(search);
  const sharingEnabled = useFeature("sharing");
  const { data: teams = [] } = useTeams();
  const createNote = useCreateNote();
  const updateNote = useUpdateNote();
  const deleteNote = useDeleteNote();

  const [selectedId, setSelectedId] = useState<number | null>(() => readLastSelectionId(LAST_NOTE_KEY));
  const [draft, setDraft] = useState<Draft>({ title: "", content: "" });
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Tracks the most recent not-yet-committed edit (id + payload) so it can
  // be flushed immediately when the user switches notes before the normal
  // debounce fires - otherwise those edits are silently dropped (see
  // flushPendingSave below).
  const pendingSaveRef = useRef<{ id: number; payload: NoteUpdate } | null>(null);
  // What the server last confirmed. Local edits are measured against THIS
  // rather than against the query cache, so a teammate's incoming change
  // can never be mistaken for something this user typed.
  const baselineRef = useRef<Baseline | null>(null);
  // Monotonic id for autosaves. Two PATCHes for the same note can be in
  // flight at once (type, pause, type again on a slow link) and nothing
  // guarantees they come back in order. Without this, a slow *earlier*
  // save landing last would install its stale content as the baseline,
  // and the next keystroke would "helpfully" re-save the older text over
  // the newer one. Only the newest save is allowed to move the baseline.
  const saveSeqRef = useRef(0);
  // The note actually on screen right now, read inside async .then()/catch()
  // callbacks that closed over an older render. Without this, a save for
  // note A that resolves just after the user switches to note B (no newer
  // save in flight, so the seq check above doesn't catch it) would still
  // overwrite B's freshly-loaded baseline with A's content and timestamp -
  // corrupting the concurrency token used for B's own next autosave.
  const currentNoteIdRef = useRef<number | null>(null);
  const [saveState, setSaveState] = useState<"idle" | "pending" | "saved">("idle");
  const [conflict, setConflict] = useState(false);

  const selected = useMemo(() => notes.find((n) => n.id === selectedId) ?? null, [notes, selectedId]);

  /** Teams this user may share notes with - the same editor rights the calendar uses.
   * Empty when sharing is disabled so all team-related UI disappears. */
  const editableTeams = useMemo(() => (sharingEnabled ? teams.filter((t) => t.can_edit) : []), [teams, sharingEnabled]);

  const personalNotes = useMemo(() => notes.filter((n) => n.team_id === null), [notes]);
  const teamNotes = useMemo(() => (sharingEnabled ? notes.filter((n) => n.team_id !== null) : []), [notes, sharingEnabled]);

  // --- Manual drag ordering -------------------------------------------
  // Pinned notes are a fixed group at the top of each section, so each
  // section drags as two independent runs. Splitting the server list
  // preserves its ordering within each run, and ranks are numbered per
  // run - safe because the server sorts by `is_pinned` and `team_id`
  // before `position`, so equal ranks in different runs cannot interleave.
  const personalPinned = useMemo(() => personalNotes.filter((n) => n.is_pinned), [personalNotes]);
  const personalUnpinned = useMemo(() => personalNotes.filter((n) => !n.is_pinned), [personalNotes]);
  const teamPinned = useMemo(() => teamNotes.filter((n) => n.is_pinned), [teamNotes]);
  const teamUnpinned = useMemo(() => teamNotes.filter((n) => !n.is_pinned), [teamNotes]);

  const reorderNotes = useReorderNotes();
  const commitNoteOrder = useCallback(
    async (orderedIds: number[]) => {
      await reorderNotes.mutateAsync(orderedIds.map((id, index) => ({ note_id: id, position: index })));
    },
    [reorderNotes]
  );

  // While a search is active the list is a filtered subset, so renumbering
  // it 0..n-1 would silently reshuffle the notes that are hidden. Dragging
  // is only meaningful against the full list.
  const dragDisabled = search.trim().length > 0;
  const dragOpts = { getId: getNoteId, onCommit: commitNoteOrder, disabled: dragDisabled };
  const personalPinnedDrag = useDragSort({ items: personalPinned, ...dragOpts });
  const personalUnpinnedDrag = useDragSort({ items: personalUnpinned, ...dragOpts });
  const teamPinnedDrag = useDragSort({ items: teamPinned, ...dragOpts });
  const teamUnpinnedDrag = useDragSort({ items: teamUnpinned, ...dragOpts });

  // A team note is editable by anyone who can see it; only the author may
  // unshare or delete it.
  const canDelete = selected ? selected.team_id === null || selected.is_owner : false;
  const canUnshare = canDelete;

  function buildPayload(next: Draft, expectedUpdatedAt?: string): NoteUpdate {
    return expectedUpdatedAt ? { ...next, expected_updated_at: expectedUpdatedAt } : { ...next };
  }

  function flushPendingSave() {
    if (saveTimer.current) {
      clearTimeout(saveTimer.current);
      saveTimer.current = null;
    }
    const pending = pendingSaveRef.current;
    pendingSaveRef.current = null;
    if (pending) {
      const seq = ++saveSeqRef.current;
      const flushed: Draft = {
        title: pending.payload.title ?? "",
        content: pending.payload.content ?? "",
      };
      updateNote
        .mutateAsync({ id: pending.id, payload: pending.payload })
        .then((saved) => {
          if (seq !== saveSeqRef.current) return;
          if (pending.id !== currentNoteIdRef.current) return;
          baselineRef.current = { draft: flushed, updatedAt: saved.updated_at };
        })
        .catch(() => {
          toast.error("Failed to save note");
        });
    }
  }

  function loadNote(note: Note) {
    const next = draftFromNote(note);
    setDraft(next);
    baselineRef.current = { draft: next, updatedAt: note.updated_at };
    currentNoteIdRef.current = note.id;
    setConflict(false);
    setSaveState("idle");
  }

  // Pick a note automatically once the list loads, and keep the draft in
  // sync whenever the user switches notes (but not on every server refetch
  // while they're mid-typing - see the sync effect below).
  // A remembered note that no longer exists (deleted, or another account
  // on this browser) falls back to the first one - but only on the full,
  // unfiltered list, since a search legitimately hides the open note.
  useEffect(() => {
    if (isLoading || notes.length === 0) return;
    const missing = selectedId !== null && !search.trim() && !notes.some((n) => n.id === selectedId);
    if (selectedId === null || missing) setSelectedId(notes[0].id);
  }, [isLoading, notes, search, selectedId]);

  useEffect(() => {
    if (selectedId !== null) writeLastSelection(LAST_NOTE_KEY, selectedId);
  }, [selectedId]);

  useEffect(() => {
    flushPendingSave();
    if (selected) loadNote(selected);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected?.id]);

  /**
   * Freshness check the moment a note is opened, and every time the user
   * comes back to this tab.
   *
   * A shared note may have been edited by a teammate seconds ago. The 30s
   * background poll would eventually notice, but "eventually" is exactly
   * the window in which someone reads an outdated note, starts typing on
   * top of it, and ends up in a conflict. Asking the server the instant
   * attention lands on a note closes that window: by the time the first
   * keystroke arrives, the editor is already showing the latest version
   * (the adopt-incoming-edit effect below does the swap, and only ever
   * when there is nothing unsaved to lose).
   */
  useEffect(() => {
    if (selectedId !== null) void refetchNotes();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId]);

  useEffect(() => {
    function checkForRemoteChanges() {
      if (document.visibilityState === "visible") void refetchNotes();
    }
    document.addEventListener("visibilitychange", checkForRemoteChanges);
    return () => document.removeEventListener("visibilitychange", checkForRemoteChanges);
  }, [refetchNotes]);

  /**
   * Last line of defence for unsaved text: the browser asks "leave site?"
   * if a save is still queued when the tab is closed or reloaded. The
   * unmount flush below covers navigating *within* Thanos, but nothing can
   * complete an HTTP request once the tab is gone - so the only honest
   * option is to give the user the chance not to go.
   */
  useEffect(() => {
    function warnIfUnsaved(event: BeforeUnloadEvent) {
      if (!pendingSaveRef.current) return;
      event.preventDefault();
      event.returnValue = "";
    }
    window.addEventListener("beforeunload", warnIfUnsaved);
    return () => window.removeEventListener("beforeunload", warnIfUnsaved);
  }, []);

  /**
   * Adopt a teammate's edit to the note that's currently open.
   *
   * Only ever runs when the local editor is clean (draft === baseline). If
   * the user has unsaved changes we deliberately leave their text alone -
   * their save will come back 409 and they get an explicit choice instead
   * of having characters vanish while they type.
   */
  useEffect(() => {
    const baseline = baselineRef.current;
    if (!selected || !baseline) return;
    if (selected.updated_at === baseline.updatedAt) return;
    if (!sameDraft(draft, baseline.draft)) return;
    loadNote(selected);
    // Silent for personal notes (that "change" is just this user's own
    // save coming back), but on a shared note it means somebody else's
    // work just appeared on screen - worth one quiet line so nobody
    // wonders why the text moved.
    if (selected.team_id !== null && !selected.is_owner) {
      toast(`Updated with ${selected.owner_username ?? "a teammate"}'s latest changes`, { icon: "🔄" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected?.updated_at]);

  // Flush any pending edit if the user navigates away from the Notes page
  // entirely (component unmount) rather than losing it.
  useEffect(() => {
    return () => flushPendingSave();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Debounced autosave: any edit to title/content schedules a PATCH
  // a short beat after the user stops typing, so notes save themselves - no
  // explicit "Save" button to remember to click.
  useEffect(() => {
    const baseline = baselineRef.current;
    if (!selected || !baseline) return;
    if (sameDraft(draft, baseline.draft)) {
      pendingSaveRef.current = null;
      return;
    }

    const noteId = selected.id;
    // Shared notes carry a concurrency token; personal notes have exactly one
    // possible writer, so they don't need one.
    const payload = buildPayload(draft, selected.team_id !== null ? baseline.updatedAt : undefined);
    pendingSaveRef.current = { id: noteId, payload };
    setSaveState("pending");
    if (saveTimer.current) clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(async () => {
      pendingSaveRef.current = null;
      const seq = ++saveSeqRef.current;
      try {
        const saved = await updateNote.mutateAsync({ id: noteId, payload });
        // A newer save started while this one was in flight - it owns the
        // baseline now, and overwriting it here would resurrect older text.
        if (seq !== saveSeqRef.current) return;
        // The user has since switched to a different note - this save's
        // result belongs to the note that's no longer on screen.
        if (noteId !== currentNoteIdRef.current) return;
        baselineRef.current = { draft, updatedAt: saved.updated_at };
        setConflict(false);
        setSaveState("saved");
      } catch (err) {
        if (seq !== saveSeqRef.current) return;
        if ((err as { response?: { status?: number } })?.response?.status === 409) {
          setConflict(true);
          setSaveState("idle");
        } else {
          toast.error("Failed to save note");
          setSaveState("idle");
        }
      }
    }, AUTOSAVE_DELAY_MS);

    return () => {
      if (saveTimer.current) clearTimeout(saveTimer.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft]);

  /** Conflict resolution: overwrite the other person's version with ours. */
  async function keepMine() {
    if (!selected) return;
    const seq = ++saveSeqRef.current;
    const noteId = selected.id;
    try {
      const saved = await updateNote.mutateAsync({ id: noteId, payload: buildPayload(draft) });
      if (seq !== saveSeqRef.current) return;
      if (noteId !== currentNoteIdRef.current) return;
      baselineRef.current = { draft, updatedAt: saved.updated_at };
      setConflict(false);
      setSaveState("saved");
    } catch {
      toast.error("Failed to save note");
    }
  }

  /** Conflict resolution: throw our version away and take theirs. */
  function takeTheirs() {
    if (selected) loadNote(selected);
  }

  async function createAndSelect(teamId: number | null = null) {
    try {
      const note = await createNote.mutateAsync({ title: "Untitled", team_id: teamId });
      setSelectedId(note.id);
      toast.success(teamId === null ? "Note created" : "Team note created");
    } catch {
      toast.error("Failed to create note");
    }
  }

  async function togglePin(note: Note) {
    try {
      await updateNote.mutateAsync({ id: note.id, payload: { is_pinned: !note.is_pinned } });
    } catch {
      toast.error("Failed to update note");
    }
  }

  /** Move a note between personal space and a team's shared space. */
  async function changeSharing(note: Note, teamId: number | null) {
    if (teamId === note.team_id) return;
    // Land any in-flight text edit first, so switching scope can't race the
    // debounced autosave and drop the last few keystrokes.
    flushPendingSave();
    try {
      const saved = await updateNote.mutateAsync({ id: note.id, payload: { team_id: teamId } });
      baselineRef.current = { draft, updatedAt: saved.updated_at };
      toast.success(
        teamId === null ? "Moved to your personal notes" : `Shared with ${saved.team_name ?? "the team"}`
      );
    } catch {
      toast.error("Failed to change who this note is shared with");
    }
  }

  /**
   * Notepad shortcuts. Every branch routes through applyTextEdit, which edits
   * the textarea via execCommand so Ctrl+Z still undoes shortcut-driven
   * changes exactly like ordinary typing.
   */
  function handleContentKeyDown(event: React.KeyboardEvent<HTMLTextAreaElement>) {
    const el = event.currentTarget;
    const { value, selectionStart, selectionEnd } = el;
    const mod = event.ctrlKey || event.metaKey;

    if (event.key === "Tab") {
      event.preventDefault();
      applyTextEdit(
        el,
        event.shiftKey
          ? outdentSelection(value, selectionStart, selectionEnd)
          : indentSelection(value, selectionStart, selectionEnd)
      );
      return;
    }

    if (event.key === "Enter" && mod) {
      const edit = toggleChecked(value, selectionStart, selectionEnd);
      if (edit) {
        event.preventDefault();
        applyTextEdit(el, edit);
      }
      return;
    }

    if (event.key === "Enter" && !event.shiftKey && !mod) {
      const edit = continueList(value, selectionStart, selectionEnd);
      if (edit) {
        event.preventDefault();
        applyTextEdit(el, edit);
      }
      return;
    }

    if (!mod) return;

    if (event.key === "." || event.key === ">") {
      event.preventDefault();
      applyTextEdit(
        el,
        event.shiftKey
          ? toggleNumbered(value, selectionStart, selectionEnd)
          : toggleBullet(value, selectionStart, selectionEnd)
      );
      return;
    }

    if (event.shiftKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      applyTextEdit(el, toggleCheckbox(value, selectionStart, selectionEnd));
      return;
    }

    if (event.key.toLowerCase() === "s") {
      event.preventDefault();
      flushPendingSave();
      toast.success("Saved");
    }
  }

  async function remove(note: Note) {
    const what = note.team_id === null ? `Delete "${note.title}"?` : `Delete the team note "${note.title}"?`;
    if (!window.confirm(`${what} This can't be undone.`)) return;
    // Discard any pending autosave for this note - it's about to be
    // deleted server-side, so flushing it afterwards would just error out.
    if (pendingSaveRef.current?.id === note.id) {
      if (saveTimer.current) clearTimeout(saveTimer.current);
      saveTimer.current = null;
      pendingSaveRef.current = null;
    }
    try {
      await deleteNote.mutateAsync(note.id);
      if (selectedId === note.id) setSelectedId(null);
      toast.success("Note deleted");
    } catch {
      toast.error("Failed to delete note");
    }
  }

  function renderNoteButton(note: Note, drag?: DragSortResult<Note>, index?: number) {
    const dragProps = drag && index !== undefined ? drag.getItemProps(index) : null;
    const isBeingDragged = drag?.draggingId === note.id;
    return (
      <li key={note.id} className={clsx(isBeingDragged && "opacity-40")} data-testid={`note-row-${note.id}`} {...dragProps}>
        <button
          onClick={() => setSelectedId(note.id)}
          className={clsx(
            "thanos-anim-fade-in flex w-full flex-col items-start gap-1 border-b border-thanos-border/60 px-4 py-2.5 text-left transition-colors",
            dragProps && "cursor-grab active:cursor-grabbing",
            note.id === selectedId ? "bg-thanos-panel-light" : "hover:bg-thanos-panel-light/60"
          )}
        >
          <div className="flex w-full items-center gap-1.5">
            {note.is_pinned && <span className="shrink-0 text-thanos-gold">📌</span>}
            <span className="min-w-0 flex-1 truncate text-sm font-medium text-thanos-text">{note.title}</span>
            <span className="shrink-0 text-[10px] text-thanos-text-dim">
              {formatDistanceToNow(parseServerDate(note.updated_at), { addSuffix: true })}
            </span>
          </div>
          {/* Only shown in the Team section, where several teams can mix. */}
          {note.team_id !== null && (
            <div className="flex flex-wrap items-center gap-1">
              <span className="rounded bg-thanos-arc/15 px-1.5 py-0.5 text-[10px] text-thanos-arc">
                {note.team_name}
                {!note.is_owner && note.owner_username ? ` · ${note.owner_username}` : ""}
              </span>
            </div>
          )}
        </button>
      </li>
    );
  }

  function renderSection(
    label: string,
    pinnedDrag: DragSortResult<Note>,
    unpinnedDrag: DragSortResult<Note>,
    hint?: string
  ) {
    const pinned = pinnedDrag.orderedItems;
    const unpinned = unpinnedDrag.orderedItems;
    const total = pinned.length + unpinned.length;
    if (total === 0) return null;
    return (
      <div>
        <div className="sticky top-0 z-10 flex items-baseline gap-2 border-b border-thanos-border bg-thanos-panel px-4 py-1.5">
          <span className="text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">{label}</span>
          <span className="text-[10px] text-thanos-text-dim/70">{total}</span>
          {hint && <span className="ml-auto text-[10px] text-thanos-text-dim/70">{hint}</span>}
        </div>
        {/* Pinned and unpinned are separate drag runs but one visual list,
            so each row's index is relative to its own run. */}
        <ul>
          {pinned.map((note, index) => renderNoteButton(note, pinnedDrag, index))}
          {unpinned.map((note, index) => renderNoteButton(note, unpinnedDrag, index))}
        </ul>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0">
      {/* --- Notes list sidebar --- */}
      <aside className="flex w-72 shrink-0 flex-col border-r border-thanos-border bg-thanos-panel">
        <div className="flex items-center justify-between gap-2 border-b border-thanos-border px-4 py-4">
          <div className="flex items-center gap-1.5">
            <h1 className="text-base font-semibold text-thanos-text">Notes</h1>
            <NotesHelp canShare={editableTeams.length > 0} />
          </div>
          <button
            onClick={() => void createAndSelect()}
            title="New personal note"
            className="thanos-btn thanos-btn-icon thanos-btn-primary"
          >
            +
          </button>
        </div>

        <div className="border-b border-thanos-border px-3 py-3">
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search notes, content…"
            className="thanos-input"
          />
        </div>

        <div className="flex-1 overflow-y-auto">
          {isLoading ? (
            <p className="px-4 py-6 text-sm text-thanos-text-dim">Loading…</p>
          ) : notes.length === 0 ? (
            <div className="px-4 py-8 text-center text-sm text-thanos-text-dim">
              {search ? "No notes match your search." : "No notes yet — create your first one."}
            </div>
          ) : (
            <>
              {renderSection("Personal", personalPinnedDrag, personalUnpinnedDrag)}
              {sharingEnabled &&
                renderSection("Team", teamPinnedDrag, teamUnpinnedDrag, teamNotes.length > 0 ? "shared" : undefined)}
            </>
          )}
        </div>
      </aside>

      {/* --- Editor --- */}
      <div className="flex flex-1 flex-col overflow-hidden">
        {!selected ? (
          <div className="flex flex-1 items-center justify-center text-thanos-text-dim">
            <div className="text-center">
              <p className="mb-3">Select a note, or create a new one to get started.</p>
              <button onClick={() => void createAndSelect()} className="thanos-btn thanos-btn-primary">
                + New note
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="flex items-center justify-between gap-3 border-b border-thanos-border px-6 py-3">
              <input
                value={draft.title}
                onChange={(e) => setDraft((d) => ({ ...d, title: e.target.value }))}
                className="min-w-0 flex-1 bg-transparent text-xl font-semibold text-thanos-text outline-none"
                placeholder="Untitled"
              />
              <span className="shrink-0 text-xs text-thanos-text-dim">
                {saveState === "pending" ? "Saving…" : saveState === "saved" ? "Saved" : ""}
              </span>

              {/* Sharing control - the whole personal/team split in one select. */}
              {editableTeams.length > 0 && (
                <select
                  value={selected.team_id ?? ""}
                  onChange={(e) => void changeSharing(selected, e.target.value ? Number(e.target.value) : null)}
                  title="Who can see this note"
                  className="thanos-input shrink-0 !w-auto !py-1 text-xs"
                >
                  <option value="" disabled={!canUnshare}>
                    Personal
                  </option>
                  {editableTeams.map((team) => (
                    <option key={team.id} value={team.id}>
                      {team.name}
                    </option>
                  ))}
                </select>
              )}

              <button
                onClick={() => void togglePin(selected)}
                title="Pin note"
                className="thanos-btn thanos-btn-icon thanos-btn-ghost"
              >
                {selected.is_pinned ? "📌" : "📍"}
              </button>
              <button
                onClick={() => void remove(selected)}
                disabled={!canDelete}
                title={canDelete ? "Delete note" : `Only ${selected.owner_username} can delete this team note`}
                className="thanos-btn thanos-btn-icon thanos-btn-danger"
              >
                🗑
              </button>
            </div>

            {selected.team_id !== null && !selected.is_owner && (
              <div className="border-b border-thanos-border bg-thanos-panel/40 px-6 py-1.5 text-[11px] text-thanos-text-dim">
                Shared {selected.team_name} note by {selected.owner_username} — your edits are visible to the whole team.
              </div>
            )}

            {conflict && (
              <div className="flex flex-wrap items-center gap-3 border-b border-thanos-border bg-thanos-red/10 px-6 py-2 text-xs text-thanos-text">
                <span>A teammate saved this note while you were editing. Your text hasn&apos;t been saved yet.</span>
                <button onClick={() => void keepMine()} className="thanos-btn thanos-btn-sm thanos-btn-primary">
                  Keep mine
                </button>
                <button onClick={takeTheirs} className="thanos-btn thanos-btn-sm">
                  Use theirs
                </button>
              </div>
            )}

            <div className="flex min-h-0 flex-1 flex-col">
              <textarea
                value={draft.content}
                onChange={(e) => setDraft((d) => ({ ...d, content: e.target.value }))}
                onKeyDown={handleContentKeyDown}
                placeholder="Start typing…"
                spellCheck={false}
                className="min-h-0 flex-1 resize-none overflow-y-auto bg-thanos-bg px-6 py-4 font-mono text-sm text-thanos-text outline-none"
              />
            </div>
          </>
        )}
      </div>
    </div>
  );
}
