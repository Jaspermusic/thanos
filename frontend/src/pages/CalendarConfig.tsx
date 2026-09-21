import { useMemo, useState, type DragEvent } from "react";
import toast from "react-hot-toast";
import {
  useCreateEnvironmentTag,
  useDeleteEnvironmentTag,
  useEnvironmentTags,
  useReorderEnvironmentTags,
  useUpdateEnvironmentTag,
} from "../api/hooks";
import type { EnvironmentTag } from "../types";
import { useAuthStore } from "../store/authStore";
import { environmentTextColor } from "../utils/environmentTags";

const TAG_SWATCHES = [
  "#4f9e7a",
  "#4d8bab",
  "#c9973f",
  "#8b7bc4",
  "#8f6bb0",
  "#b25560",
  "#bd7a45",
  "#5f92a8",
  "#6f9d63",
  "#b581cb",
  "#d09258",
  "#c56d79",
] as const;

export default function CalendarConfig() {
  // Environment tags are a single global taxonomy and a rename rewrites
  // task rows across every team, so the API restricts mutations to
  // admins. Mirror that here rather than rendering buttons that 403.
  const canEdit = useAuthStore((s) => s.role) === "admin";
  const { data: tags = [], isLoading } = useEnvironmentTags();
  const createTag = useCreateEnvironmentTag();
  const updateTag = useUpdateEnvironmentTag();
  const reorderTags = useReorderEnvironmentTags();
  const deleteTag = useDeleteEnvironmentTag();
  const [newTag, setNewTag] = useState<{ name: string; color: string }>({ name: "", color: TAG_SWATCHES[0] });
  const [editing, setEditing] = useState<Record<number, { name: string; color: string }>>({});
  const [draggingId, setDraggingId] = useState<number | null>(null);
  const [dropIndex, setDropIndex] = useState<number | null>(null);

  const orderedTags = useMemo(() => [...tags].sort((a, b) => a.position - b.position || a.id - b.id), [tags]);

  function draftFor(tag: EnvironmentTag) {
    return editing[tag.id] ?? { name: tag.name, color: tag.color };
  }

  async function submitNewTag(e: React.FormEvent) {
    e.preventDefault();
    if (!newTag.name.trim()) {
      toast.error("Tag name is required");
      return;
    }
    try {
      await createTag.mutateAsync({ name: newTag.name.trim(), color: newTag.color });
      toast.success("Environment tag added");
      setNewTag({ name: "", color: TAG_SWATCHES[0] });
    } catch {
      toast.error("Failed to add environment tag");
    }
  }

  async function saveTag(tag: EnvironmentTag) {
    const draft = draftFor(tag);
    if (!draft.name.trim()) {
      toast.error("Tag name is required");
      return;
    }
    try {
      await updateTag.mutateAsync({ id: tag.id, payload: { name: draft.name.trim(), color: draft.color } });
      toast.success(`Saved ${draft.name.trim()}`);
      setEditing((prev) => {
        const next = { ...prev };
        delete next[tag.id];
        return next;
      });
    } catch {
      toast.error("Failed to save environment tag");
    }
  }

  async function removeTag(tag: EnvironmentTag) {
    if (!window.confirm(`Delete environment tag "${tag.name}"?`)) return;
    try {
      await deleteTag.mutateAsync(tag.id);
      toast.success(`Deleted ${tag.name}`);
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      toast.error(detail || "Failed to delete environment tag");
    }
  }

  function onDragStart(tagId: number) {
    setDraggingId(tagId);
  }

  function onDragOver(event: DragEvent<HTMLDivElement>, index: number) {
    event.preventDefault();
    setDropIndex(index);
  }

  async function onDrop(index: number) {
    if (draggingId === null) return;
    const currentIndex = orderedTags.findIndex((tag) => tag.id === draggingId);
    if (currentIndex === -1 || currentIndex === index) {
      setDraggingId(null);
      setDropIndex(null);
      return;
    }
    const reordered = [...orderedTags];
    const [moved] = reordered.splice(currentIndex, 1);
    reordered.splice(index, 0, moved);
    try {
      await reorderTags.mutateAsync(reordered.map((tag, position) => ({ id: tag.id, position })));
      toast.success("Environment order updated");
    } catch {
      toast.error("Failed to reorder environment tags");
    } finally {
      setDraggingId(null);
      setDropIndex(null);
    }
  }

  return (
    <div className="mx-auto max-w-5xl px-8 py-8">
      <header className="mb-6">
        <h1 className="text-2xl font-semibold text-thanos-text">Calendar Config</h1>
        <p className="text-sm text-thanos-text-dim">
          Manage the environment tags and colors used across the calendar, release trains, and task chips.
        </p>
      </header>

      {!canEdit && (
        <p className="thanos-card mb-6 p-5 text-sm text-thanos-text-dim">
          Environment tags apply to every team, so only an administrator can add, rename, recolour or remove
          them. They are shown below for reference.
        </p>
      )}

      {canEdit && (
      <form onSubmit={submitNewTag} className="thanos-card mb-6 space-y-4 p-5">
        <div className="flex items-center justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-thanos-text">Add environment tag</h2>
            <p className="text-xs text-thanos-text-dim">Choose a quick swatch or enter any hex color.</p>
          </div>
          <button type="submit" disabled={createTag.isPending} className="thanos-btn thanos-btn-primary">
            + Add tag
          </button>
        </div>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-[minmax(0,1fr)_220px]">
          <label className="text-xs text-thanos-text-dim">
            Name
            <input
              value={newTag.name}
              onChange={(e) => setNewTag((prev) => ({ ...prev, name: e.target.value }))}
              className="thanos-input mt-1"
              placeholder="perf"
            />
          </label>
          <label className="text-xs text-thanos-text-dim">
            Hex color
            <input
              value={newTag.color}
              onChange={(e) => setNewTag((prev) => ({ ...prev, color: e.target.value }))}
              className="thanos-input mt-1"
              placeholder="#4f9e7a"
            />
          </label>
        </div>
        <ColorSwatches value={newTag.color} onChange={(color) => setNewTag((prev) => ({ ...prev, color }))} />
      </form>
      )}

      <div className="thanos-card p-5">
        <div className="mb-4 flex items-center justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-thanos-text">Current tags</h2>
            <p className="text-xs text-thanos-text-dim">
              {canEdit ? "Drag rows to reorder. Changes apply everywhere immediately." : "Read-only - administrators manage these."}
            </p>
          </div>
        </div>

        {isLoading ? (
          <p className="text-sm text-thanos-text-dim">Loading…</p>
        ) : (
          <div className="space-y-3">
            {orderedTags.map((tag, index) => {
              const draft = draftFor(tag);
              const activeDrop = dropIndex === index && draggingId !== null && draggingId !== tag.id;
              return (
                <div
                  key={tag.id}
                  draggable={canEdit}
                  onDragStart={() => canEdit && onDragStart(tag.id)}
                  onDragOver={(event) => canEdit && onDragOver(event, index)}
                  onDrop={() => canEdit && void onDrop(index)}
                  onDragEnd={() => {
                    setDraggingId(null);
                    setDropIndex(null);
                  }}
                  className={`rounded-xl border p-4 transition ${
                    activeDrop ? "border-thanos-arc bg-thanos-arc/10" : "border-thanos-border bg-thanos-panel-light/50"
                  } ${draggingId === tag.id ? "opacity-70" : "opacity-100"}`}
                >
                  <div className="grid grid-cols-1 gap-3 md:grid-cols-[28px_minmax(0,1fr)_220px_auto] md:items-start">
                    <div className="pt-2 text-center text-lg text-thanos-text-dim" title={canEdit ? "Drag to reorder" : undefined}>
                      {canEdit ? "☰" : ""}
                    </div>
                    <label className="text-xs text-thanos-text-dim">
                      Name
                      <input
                        value={draft.name}
                        onChange={(e) =>
                          setEditing((prev) => ({ ...prev, [tag.id]: { ...draft, name: e.target.value } }))
                        }
                        disabled={!canEdit}
                        className="thanos-input mt-1"
                      />
                    </label>
                    <div className="space-y-2">
                      <label className="text-xs text-thanos-text-dim">
                        Color
                        <input
                          value={draft.color}
                          onChange={(e) =>
                            setEditing((prev) => ({ ...prev, [tag.id]: { ...draft, color: e.target.value } }))
                          }
                          disabled={!canEdit}
                          className="thanos-input mt-1"
                        />
                      </label>
                      {canEdit && (
                        <ColorSwatches
                          value={draft.color}
                          onChange={(color) => setEditing((prev) => ({ ...prev, [tag.id]: { ...draft, color } }))}
                          compact
                        />
                      )}
                    </div>
                    <div className="flex flex-col items-end gap-2">
                      <span
                        className="inline-flex min-w-24 items-center justify-center rounded-full border px-3 py-1 text-xs font-semibold uppercase"
                        style={{ backgroundColor: draft.color, borderColor: draft.color, color: environmentTextColor(draft.color) }}
                      >
                        {draft.name || "preview"}
                      </span>
                      {canEdit && (
                        <div className="flex gap-2">
                          <button type="button" onClick={() => void saveTag(tag)} className="thanos-btn thanos-btn-primary thanos-btn-sm">
                            Save
                          </button>
                          <button type="button" onClick={() => void removeTag(tag)} className="thanos-btn thanos-btn-danger thanos-btn-sm">
                            Delete
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

function ColorSwatches({
  value,
  onChange,
  compact = false,
}: {
  value: string;
  onChange: (color: string) => void;
  compact?: boolean;
}) {
  return (
    <div className={`flex flex-wrap ${compact ? "gap-2" : "gap-3"}`}>
      {TAG_SWATCHES.map((color) => {
        const active = value.toLowerCase() === color.toLowerCase();
        return (
          <button
            key={color}
            type="button"
            onClick={() => onChange(color)}
            className={`thanos-btn thanos-btn-ghost rounded-full border-2 p-0 ${compact ? "h-8 w-8" : "h-10 w-10"} ${
              active ? "border-white" : "border-transparent"
            }`}
            style={{ backgroundColor: color }}
            aria-label={`Select ${color}`}
          >
            <span className={`text-sm font-semibold ${active ? "text-thanos-text" : "text-transparent"}`}>✓</span>
          </button>
        );
      })}
    </div>
  );
}
