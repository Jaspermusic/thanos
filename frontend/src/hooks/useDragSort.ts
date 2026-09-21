/**
 * Reorder-a-list-by-dragging, built on native HTML5 drag events.
 *
 * Deliberately dependency-free. The previous drag-and-drop here came from
 * a library and was removed for being sluggish; the cost was never the
 * dragging itself but the per-frame re-render storm around it. This hook
 * keeps drag state in three cheap values and only ever re-renders when
 * the *target index* actually changes - moving the pointer within a row
 * costs nothing.
 *
 * Behaviour notes:
 *  - The list previews the new order live while you drag, so what you see
 *    is exactly what gets saved.
 *  - The preview is held after drop until the server's data agrees with
 *    it, which avoids the row visibly snapping back to the old order for
 *    one frame while the refetch is in flight.
 *  - If the save fails the preview is dropped immediately, so the list
 *    reverts to the truth rather than lying about a move that didn't
 *    persist.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { DragEvent } from "react";

export interface DragSortOptions<T> {
  /** Items in their current, server-ordered sequence. */
  items: T[];
  getId: (item: T) => number;
  /** Persist the new order. Rejecting reverts the preview. */
  onCommit: (orderedIds: number[]) => Promise<unknown>;
  disabled?: boolean;
}

export interface DragSortResult<T> {
  /** `items`, reordered to reflect the in-progress or just-committed drag. */
  orderedItems: T[];
  draggingId: number | null;
  isDragging: boolean;
  /** Props to spread onto each row, in `orderedItems` order. */
  getItemProps: (index: number) => {
    draggable: boolean;
    onDragStart: (event: DragEvent) => void;
    onDragEnter: (event: DragEvent) => void;
    onDragOver: (event: DragEvent) => void;
    onDrop: (event: DragEvent) => void;
    onDragEnd: () => void;
  };
}

/** Moves one element within an array, returning a new array. */
function moveItem<T>(list: T[], from: number, to: number): T[] {
  if (from === to || from < 0 || to < 0 || from >= list.length || to >= list.length) return list;
  const next = list.slice();
  const [moved] = next.splice(from, 1);
  next.splice(to, 0, moved);
  return next;
}

function sameOrder(a: number[], b: number[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

export function useDragSort<T>({ items, getId, onCommit, disabled = false }: DragSortOptions<T>): DragSortResult<T> {
  const [draggingId, setDraggingId] = useState<number | null>(null);
  // The order being previewed: during a drag, and afterwards until the
  // server data catches up.
  const [previewIds, setPreviewIds] = useState<number[] | null>(null);
  // A drop fires `onDrop` *and then* `onDragEnd`, and a drag cancelled
  // outside the list fires only `onDragEnd`. Both must end the
  // interaction, so this flag makes committing idempotent - without it a
  // single drag issued two identical save requests.
  const dragActiveRef = useRef(false);

  // Drag state is mirrored into refs and written *synchronously* in
  // dragstart. React state updates are async, but `dragover` can fire
  // before the re-render lands - and a dragover that reads stale null
  // state skips `preventDefault()`, at which point the browser refuses
  // the drop for the whole interaction. The refs are the source of truth
  // during a drag; the state exists only to trigger re-renders.
  const draggingIdRef = useRef<number | null>(null);
  const previewRef = useRef<number[] | null>(null);

  // Read inside drag handlers without making them change identity on
  // every render (which would re-attach handlers mid-drag).
  const itemsRef = useRef(items);
  itemsRef.current = items;

  const setPreview = useCallback((ids: number[] | null) => {
    previewRef.current = ids;
    setPreviewIds(ids);
  }, []);

  const serverIds = useMemo(() => items.map(getId), [items, getId]);

  const orderedItems = useMemo(() => {
    if (!previewIds) return items;
    const byId = new Map(items.map((item) => [getId(item), item]));
    const ordered: T[] = [];
    for (const id of previewIds) {
      const match = byId.get(id);
      if (match) {
        ordered.push(match);
        byId.delete(id);
      }
    }
    // Anything created (or newly visible) since the drag started is not in
    // the preview; keep it rather than making it disappear.
    for (const item of items) {
      if (byId.has(getId(item))) ordered.push(item);
    }
    return ordered;
  }, [items, previewIds, getId]);

  // Retire the preview once the server agrees with it. Comparing instead
  // of clearing on mutation-settle is what prevents the post-save flash.
  useEffect(() => {
    // Never retire mid-drag. The preview is seeded with the *current*
    // order on dragstart, which trivially matches the server - clearing
    // it here would blank `previewRef` before the first dragover could
    // read it, leaving the drag with no order to reorder or commit.
    if (dragActiveRef.current) return;
    if (previewIds && sameOrder(previewIds, serverIds)) {
      previewRef.current = null;
      setPreviewIds(null);
    }
  }, [previewIds, serverIds]);

  const currentIds = useCallback(() => previewRef.current ?? itemsRef.current.map((item) => getId(item)), [getId]);

  const handleDragStart = useCallback(
    (index: number) => (event: DragEvent) => {
      if (disabled) return;
      const ids = currentIds();
      const id = ids[index];
      if (id === undefined) return;
      dragActiveRef.current = true;
      // Written synchronously so the first dragover already sees them.
      draggingIdRef.current = id;
      setDraggingId(id);
      setPreview(ids);
      event.dataTransfer.effectAllowed = "move";
      // Firefox refuses to start a drag unless some data is set.
      try {
        event.dataTransfer.setData("text/plain", String(id));
      } catch {
        // Some browsers throw on a locked dataTransfer; dragging still works.
      }
    },
    [currentIds, disabled, setPreview]
  );

  const handleDragOver = useCallback(
    (index: number) => (event: DragEvent) => {
      if (disabled || draggingIdRef.current === null) return;
      // Must happen on every dragover, before any other logic: skipping
      // it even once tells the browser this is not a drop target.
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";

      const ids = previewRef.current;
      if (!ids) return;
      const from = ids.indexOf(draggingIdRef.current);
      if (from === -1 || from === index) return;

      // Only move once the pointer has actually crossed the midpoint of
      // the hovered row, and only in the direction of travel. Without
      // this the dragged row oscillates between two slots as the pointer
      // jitters along their shared boundary.
      const rect = event.currentTarget.getBoundingClientRect();
      const isAfterMidpoint = event.clientY > rect.top + rect.height / 2;
      if (from < index && !isAfterMidpoint) return; // dragging down, not far enough yet
      if (from > index && isAfterMidpoint) return; // dragging up, not far enough yet

      const next = moveItem(ids, from, index);
      if (!sameOrder(next, ids)) setPreview(next);
    },
    [disabled, setPreview]
  );

  /** Some browsers only treat an element as a drop target once dragenter
   * has also been default-prevented. */
  const handleDragEnter = useCallback(
    (event: DragEvent) => {
      if (disabled || draggingIdRef.current === null) return;
      event.preventDefault();
    },
    [disabled]
  );

  const commit = useCallback(() => {
    // Idempotent: only the first of the drop/dragend pair does the work.
    if (!dragActiveRef.current) return;
    dragActiveRef.current = false;
    draggingIdRef.current = null;

    const ids = previewRef.current;
    setDraggingId(null);
    if (!ids) return;
    if (
      sameOrder(
        ids,
        itemsRef.current.map((item) => getId(item))
      )
    ) {
      // Dropped exactly where it started - nothing to save.
      setPreview(null);
      return;
    }
    void onCommit(ids).catch(() => {
      // Revert to server truth; the caller surfaces the error.
      setPreview(null);
    });
  }, [getId, onCommit, setPreview]);

  const handleDrop = useCallback(
    (event: DragEvent) => {
      // Stops the browser treating the drop as a navigation/text drop.
      event.preventDefault();
      event.stopPropagation();
      commit();
    },
    [commit]
  );

  const getItemProps = useCallback(
    (index: number) => ({
      draggable: !disabled,
      onDragStart: handleDragStart(index),
      onDragEnter: handleDragEnter,
      onDragOver: handleDragOver(index),
      onDrop: handleDrop,
      // Fires even when the drop lands outside the list, so this is the
      // reliable place to end the interaction.
      onDragEnd: commit,
    }),
    [disabled, handleDragStart, handleDragEnter, handleDragOver, handleDrop, commit]
  );

  return { orderedItems, draggingId, isDragging: draggingId !== null, getItemProps };
}
