interface Shortcut {
  keys: string;
  what: string;
}

const SHORTCUTS: Shortcut[] = [
  { keys: "Tab / Shift+Tab", what: "Indent or outdent the current line" },
  { keys: "Ctrl + .", what: "Toggle bullet list" },
  { keys: "Ctrl + Shift + .", what: "Toggle numbered list" },
  { keys: "Ctrl + Shift + K", what: "Toggle checkbox" },
  { keys: "Ctrl + Enter", what: "Tick / untick the checkbox" },
  { keys: "Enter", what: "Continues the list you're in" },
  { keys: "Ctrl + S", what: "Save right now" },
  { keys: "Ctrl + Z", what: "Undo — uses the browser's native undo" },
];

/**
 * Hover-only help bubble next to the Notes heading. Deliberately hover/focus
 * driven with no click state: it's a reference card, not a dialog.
 */
interface Props {
  /** Whether this user is an editor on any team (i.e. can share at all). */
  canShare?: boolean;
}

export default function NotesHelp({ canShare = false }: Props) {
  return (
    <span className="group relative inline-flex">
      <button
        type="button"
        aria-label="How to use Notes"
        className="flex h-4 w-4 items-center justify-center rounded-full border border-thanos-border text-[10px] leading-none text-thanos-text-dim transition-colors hover:border-thanos-arc hover:text-thanos-arc"
      >
        i
      </button>

      <span className="pointer-events-none absolute left-0 top-6 z-50 hidden w-72 rounded border border-thanos-border bg-thanos-panel-light p-3 text-xs shadow-lg group-hover:block group-focus-within:block">
        <span className="mb-2 block font-semibold text-thanos-text">Using Notes</span>
        <span className="mb-2 block leading-relaxed text-thanos-text-dim">
          Plain-text notes that save themselves as you type.
        </span>
        <span className="mb-2 block leading-relaxed text-thanos-text-dim">
          <b className="text-thanos-text">Personal</b> notes are private to you.{" "}
          {canShare ? (
            <>
              Use the dropdown beside a note&apos;s title to share it with a team — everyone with edit access to that
              team can then read and change it, and it appears under <b className="text-thanos-text">Team</b>.
            </>
          ) : (
            <>
              <b className="text-thanos-text">Team</b> notes are shared with everyone who has edit access to that team.
            </>
          )}
        </span>
        <span className="mb-1 block font-semibold text-thanos-text">Shortcuts</span>
        <span className="block space-y-1">
          {SHORTCUTS.map((s) => (
            <span key={s.keys} className="flex items-baseline justify-between gap-3">
              <span className="shrink-0 font-mono text-[10px] text-thanos-arc">{s.keys}</span>
              <span className="text-right text-[11px] text-thanos-text-dim">{s.what}</span>
            </span>
          ))}
        </span>
      </span>
    </span>
  );
}
