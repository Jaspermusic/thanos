import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import clsx from "clsx";
import { addDays, differenceInCalendarDays, format, isValid, parseISO } from "date-fns";
import toast from "react-hot-toast";
import {
  useCreateTodoFolder,
  useCreateTodoItem,
  useDeleteTodoFolder,
  useDeleteTodoItem,
  useReorderMyDayItems,
  useReorderTodoFolders,
  useReorderTodoItems,
  useTodoFolders,
  useTodoItems,
  useUpdateTodoFolder,
  useUpdateTodoItem,
} from "../api/todoHooks";
import type { TodoFolder, TodoFolderState, TodoItem, TodoItemUpdate } from "../types/todo";
import { deadlineDateKey, openTodayTodos } from "../utils/todoToday";
import { useDragSort, type DragSortResult } from "../hooks/useDragSort";
import {
  LAST_TODO_TASK_KEY,
  LAST_TODO_VIEW_KEY,
  readLastSelection,
  readLastSelectionId,
  writeLastSelection,
} from "../utils/lastSelection";

const MY_DAY_VIEW_ID = "my-day" as const;
const TASKS_VIEW_ID = "tasks" as const;

type TodoViewId = number | typeof MY_DAY_VIEW_ID | typeof TASKS_VIEW_ID;

function readLastTodoView(): TodoViewId | null {
  const raw = readLastSelection(LAST_TODO_VIEW_KEY);
  if (raw === MY_DAY_VIEW_ID || raw === TASKS_VIEW_ID) return raw;
  return readLastSelectionId(LAST_TODO_VIEW_KEY);
}

/** Name of the auto-provisioned inbox that backs quick-capture from the
 * Tasks tab. Ownership of a to-do is derived through its parent list, so
 * an item genuinely without a list would need its own user_id column;
 * this inbox gives the same "don't make me pick a list" experience while
 * keeping every existing ownership query, backup and count correct.
 *
 * It is created with `is_system: true`, which keeps it out of the sidebar
 * - a quick task should not conjure a list the user never asked for. The
 * name is only ever seen in exports, and is deliberately distinct from
 * "Quick tasks" so it can't be confused with a real list a user made. */
const QUICK_TASKS_FOLDER_NAME = "Tasks inbox";

/** Buckets for the Tasks tab, in the order they're shown. */
type DateBucketKey = "overdue" | "today" | "tomorrow" | "later" | "nodate";
const DATE_BUCKET_META: Array<{ key: DateBucketKey; label: string; className: string }> = [
  { key: "overdue", label: "Missed", className: "text-thanos-red" },
  { key: "today", label: "Today", className: "text-thanos-arc" },
  { key: "tomorrow", label: "Tomorrow", className: "text-thanos-text-dim" },
  { key: "later", label: "Later", className: "text-thanos-text-dim" },
  // Only ever holds quick tasks; a dated list task can never land here.
  { key: "nodate", label: "No date", className: "text-thanos-text-dim" },
];

// A single shared empty array, so "this list has no tasks" keeps a stable
// identity across renders and downstream useMemo actually memoises.
const EMPTY_ITEMS: TodoItem[] = [];

const SECTION_META: Array<{ key: TodoFolderState; label: string }> = [
  { key: "active", label: "Lists" },
  { key: "completed", label: "Completed" },
  { key: "archived", label: "Archived" },
];

type TaskDetailDraft = {
  title: string;
  notes: string;
  deadline: string;
};

type PendingItemAction = { id: number; kind: "toggle" | "delete" } | null;
type SaveStatus = "idle" | "pending" | "saving" | "saved" | "error";

/** A terse deadline label - lowercase, no chrome, so it reads like a
 * status flag rather than a decorated badge.
 *
 * `done` matters: once a task is finished its deadline is history, not a
 * warning. Leaving it as a red "overdue" is actively misleading - a list
 * of completed work would sit there permanently accusing you of being
 * late on things you already did. Completed tasks show the plain date,
 * dimmed like the rest of the struck-through row. */
function deadlineMeta(deadline: string | null, done = false) {
  if (!deadline) return null;

  const parsed = parseISO(deadline);
  if (!isValid(parsed)) {
    return { label: deadline, className: "text-thanos-text-dim" };
  }

  if (done) {
    return { label: format(parsed, "MMM d"), className: "text-thanos-text-dim" };
  }

  const daysUntil = differenceInCalendarDays(parsed, new Date());
  if (daysUntil < 0) {
    return { label: `overdue · ${format(parsed, "MMM d")}`, className: "text-thanos-red" };
  }
  if (daysUntil === 0) {
    return { label: "today", className: "text-thanos-arc" };
  }
  return {
    label: daysUntil === 1 ? "tomorrow" : format(parsed, "MMM d"),
    className: "text-thanos-text-dim",
  };
}

function isTypingTarget(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (!element) return false;
  const tag = element.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || element.isContentEditable;
}

function taskDraftFromItem(item: TodoItem): TaskDetailDraft {
  return { title: item.title, notes: item.notes, deadline: item.deadline ?? "" };
}

export default function TodoList() {
  const { data: folders = [], isLoading: foldersLoading } = useTodoFolders();
  const { data: items = [], isLoading: itemsLoading } = useTodoItems();
  const createFolder = useCreateTodoFolder();
  const updateFolder = useUpdateTodoFolder();
  const deleteFolder = useDeleteTodoFolder();
  const createItem = useCreateTodoItem();
  const updateItem = useUpdateTodoItem();
  // A second, independent mutation instance dedicated to the detail
  // panel's debounced autosave. It shares the same request and cache logic
  // but has its own `isPending`, which keeps background saves out of
  // `mutationBusy` below - otherwise simply typing in the detail panel
  // disabled every checkbox and the add-task box for the duration of each
  // save, which is most of the time while you are editing.
  const autosaveItem = useUpdateTodoItem();
  const deleteItem = useDeleteTodoItem();

  const [selectedListId, setSelectedListId] = useState<TodoViewId | null>(readLastTodoView);
  const [selectedTaskId, setSelectedTaskId] = useState<number | null>(() => readLastSelectionId(LAST_TODO_TASK_KEY));
  const [newTaskTitle, setNewTaskTitle] = useState("");
  const [newTaskDeadline, setNewTaskDeadline] = useState("");
  // The folder title is edited in place, directly in the header - like a
  // Notes title field - rather than through a separate rename mode. That
  // removes an entire class of "rename form got left open on the wrong
  // folder" staleness bugs, because there is no separate mode to get
  // stuck in.
  const [folderNameDraft, setFolderNameDraft] = useState("");
  const [focusFolderTitle, setFocusFolderTitle] = useState(false);
  const [detailDraft, setDetailDraft] = useState<TaskDetailDraft | null>(null);
  const [saveStatus, setSaveStatus] = useState<SaveStatus>("idle");
  const [folderMenuOpen, setFolderMenuOpen] = useState(false);
  const [expandedSections, setExpandedSections] = useState<Record<TodoFolderState, boolean>>({
    active: true,
    completed: false,
    archived: false,
  });
  const [showCompletedItems, setShowCompletedItems] = useState(false);
  const [pendingItemAction, setPendingItemAction] = useState<PendingItemAction>(null);
  const [refocusAddTask, setRefocusAddTask] = useState(false);

  const addTaskInputRef = useRef<HTMLInputElement | null>(null);
  const folderMenuRef = useRef<HTMLDivElement | null>(null);
  const folderTitleInputRef = useRef<HTMLInputElement | null>(null);
  // Monotonic ticket for autosave writes. Each scheduled save claims the
  // next number; when a response lands, anything but the newest ticket is
  // ignored. Without this, a slow save that started two keystrokes ago
  // could resolve *after* a newer one and flip the indicator back to
  // "saved" (or "error") for text that has since moved on.
  const autosaveTicket = useRef(0);
  // Mirrors the edit the debounced autosave is waiting to write. Closing the
  // panel cancels that timer, so without this the last <700ms of typing would
  // be silently thrown away - much more likely now that clicking away closes.
  const pendingDetailSave = useRef<{ id: number; payload: TodoItemUpdate } | null>(null);

  const todayDateKey = format(new Date(), "yyyy-MM-dd");
  const tomorrowDateKey = format(addDays(new Date(), 1), "yyyy-MM-dd");

  const sortedFolders = useMemo(() => [...folders].sort((a, b) => a.position - b.position || a.id - b.id), [folders]);
  const folderMap = useMemo(() => new Map(sortedFolders.map((folder) => [folder.id, folder])), [sortedFolders]);

  // The Tasks-tab inbox exists only because `folder_id` is NOT NULL - it is
  // storage, not a list the user made, so it never appears in the sidebar.
  // `folderMap` deliberately still contains it, so tasks living there can
  // resolve their context label.
  const quickTasksFolder = useMemo(() => sortedFolders.find((folder) => folder.is_system) ?? null, [sortedFolders]);
  const quickTasksFolderId = quickTasksFolder?.id ?? null;
  const visibleFolders = useMemo(() => sortedFolders.filter((folder) => !folder.is_system), [sortedFolders]);

  const foldersByState = useMemo(() => {
    return SECTION_META.reduce<Record<TodoFolderState, TodoFolder[]>>(
      (acc, section) => ({ ...acc, [section.key]: visibleFolders.filter((folder) => folder.state === section.key) }),
      { active: [], completed: [], archived: [] }
    );
  }, [visibleFolders]);

  const itemsByFolder = useMemo(() => {
    const grouped = new Map<number, TodoItem[]>();
    for (const item of items) {
      const folderItems = grouped.get(item.folder_id) ?? [];
      folderItems.push(item);
      grouped.set(item.folder_id, folderItems);
    }
    for (const [folderId, folderItems] of grouped) {
      grouped.set(folderId, [...folderItems].sort((a, b) => a.position - b.position || a.id - b.id));
    }
    return grouped;
  }, [items]);

  // "Due today" is defined once, in todoToday.ts, and reused here so the
  // in-page My Day badge can never disagree with the nav badge (which
  // goes through the same helper via useTodayTodoCount).
  const myDayItems = useMemo(() => items.filter((item) => deadlineDateKey(item.deadline) === todayDateKey), [items, todayDateKey]);
  // Ranked by the dedicated My Day order. Everything starts at 0, so the
  // id tiebreak keeps the view deterministic until you drag something.
  const myDayActiveItems = useMemo(
    () => openTodayTodos(items, todayDateKey).sort((a, b) => a.my_day_position - b.my_day_position || a.id - b.id),
    [items, todayDateKey]
  );
  const myDayCompletedItems = useMemo(() => myDayItems.filter((item) => item.done), [myDayItems]);

  const isMyDaySelected = selectedListId === MY_DAY_VIEW_ID;
  const isTasksSelected = selectedListId === TASKS_VIEW_ID;

  // --- Tasks tab: every *dated* to-do across every list ---------------
  // Undated tasks from real lists are deliberately excluded: this view
  // exists to answer "what is scheduled, and what did I miss", and an item
  // with no date can do neither.
  //
  // Quick tasks are the one exception. They live in the hidden inbox, so
  // this tab is the only place they are reachable - dropping an undated
  // one here would strand it with no way to get it back.
  const datedItems = useMemo(
    () =>
      items
        .filter((item) => deadlineDateKey(item.deadline) !== null || item.folder_id === quickTasksFolderId)
        .sort((a, b) => {
          // Undated quick tasks sort last, below every scheduled day.
          const left = deadlineDateKey(a.deadline) ?? "9999-99-99";
          const right = deadlineDateKey(b.deadline) ?? "9999-99-99";
          return left.localeCompare(right) || a.id - b.id;
        }),
    [items, quickTasksFolderId]
  );
  const datedActiveItems = useMemo(() => datedItems.filter((item) => !item.done), [datedItems]);
  const datedCompletedItems = useMemo(() => datedItems.filter((item) => item.done), [datedItems]);

  /** Open tasks split into Missed / Today / Tomorrow / Later, plus the
   * undated quick tasks that have nowhere else to appear.
   * Compared as `yyyy-MM-dd` strings, which sidesteps timezone drift
   * entirely - the keys are already normalised to a calendar day. */
  const datedBuckets = useMemo(() => {
    const buckets: Record<DateBucketKey, TodoItem[]> = { overdue: [], today: [], tomorrow: [], later: [], nodate: [] };
    for (const item of datedActiveItems) {
      const key = deadlineDateKey(item.deadline);
      if (!key) buckets.nodate.push(item);
      else if (key < todayDateKey) buckets.overdue.push(item);
      else if (key === todayDateKey) buckets.today.push(item);
      else if (key === tomorrowDateKey) buckets.tomorrow.push(item);
      else buckets.later.push(item);
    }
    return buckets;
  }, [datedActiveItems, todayDateKey, tomorrowDateKey]);

  const selectedFolder = typeof selectedListId === "number" ? folderMap.get(selectedListId) ?? null : null;
  const selectedFolderItems = useMemo(
    () => (selectedFolder ? itemsByFolder.get(selectedFolder.id) ?? EMPTY_ITEMS : EMPTY_ITEMS),
    [selectedFolder, itemsByFolder]
  );
  const activeItems = useMemo(() => selectedFolderItems.filter((item) => !item.done), [selectedFolderItems]);
  const completedItems = useMemo(() => selectedFolderItems.filter((item) => item.done), [selectedFolderItems]);
  const selectedTask = selectedTaskId !== null ? items.find((item) => item.id === selectedTaskId) ?? null : null;
  const selectedTaskFolderName = selectedTask ? folderMap.get(selectedTask.folder_id)?.name ?? "Unknown list" : null;

  // The flat, in-order list of rows currently on screen, for keyboard
  // cursor movement (ArrowUp/ArrowDown). Mirrors exactly what's rendered:
  // active rows, then completed rows only if that section is expanded.
  const visibleTasks = useMemo(() => {
    if (isTasksSelected) {
      return showCompletedItems ? [...datedActiveItems, ...datedCompletedItems] : datedActiveItems;
    }
    if (isMyDaySelected) {
      return showCompletedItems ? [...myDayActiveItems, ...myDayCompletedItems] : myDayActiveItems;
    }
    return showCompletedItems ? [...activeItems, ...completedItems] : activeItems;
  }, [
    isTasksSelected,
    datedActiveItems,
    datedCompletedItems,
    isMyDaySelected,
    showCompletedItems,
    myDayActiveItems,
    myDayCompletedItems,
    activeItems,
    completedItems,
  ]);

  /** Counts for the list header, split so completed work is reported
   * separately rather than inflating the headline number. */
  const headerCounts = useMemo(() => {
    if (isTasksSelected) return { open: datedActiveItems.length, done: datedCompletedItems.length };
    if (isMyDaySelected) return { open: myDayActiveItems.length, done: myDayCompletedItems.length };
    return { open: activeItems.length, done: completedItems.length };
  }, [
    isTasksSelected,
    datedActiveItems,
    datedCompletedItems,
    isMyDaySelected,
    myDayActiveItems,
    myDayCompletedItems,
    activeItems,
    completedItems,
  ]);

  // --- Drag to reorder -------------------------------------------------
  const reorderFolders = useReorderTodoFolders();
  const reorderItems = useReorderTodoItems();
  const reorderMyDay = useReorderMyDayItems();

  const commitFolderOrder = useCallback(
    async (orderedIds: number[]) => {
      try {
        await reorderFolders.mutateAsync(
          orderedIds.map((folder_id, position) => ({ folder_id, parent_id: null, position }))
        );
      } catch (error) {
        toast.error("Failed to reorder lists");
        throw error;
      }
    },
    [reorderFolders]
  );

  const commitTaskOrder = useCallback(
    async (orderedIds: number[]) => {
      if (!selectedFolder) return;
      try {
        await reorderItems.mutateAsync(
          orderedIds.map((item_id, position) => ({ item_id, folder_id: selectedFolder.id, position }))
        );
      } catch (error) {
        toast.error("Failed to reorder tasks");
        throw error;
      }
    },
    [reorderItems, selectedFolder]
  );

  const commitMyDayOrder = useCallback(
    async (orderedIds: number[]) => {
      try {
        await reorderMyDay.mutateAsync(orderedIds.map((item_id, my_day_position) => ({ item_id, my_day_position })));
      } catch (error) {
        toast.error("Failed to reorder My Day");
        throw error;
      }
    },
    [reorderMyDay]
  );

  const getFolderId = useCallback((folder: TodoFolder) => folder.id, []);
  const getItemId = useCallback((item: TodoItem) => item.id, []);

  // One hook per sidebar section. Hooks can't be called from inside a
  // .map(), and the three sections are a fixed set, so they're declared
  // explicitly and looked up by key at render time.
  const activeFolderDrag = useDragSort({ items: foldersByState.active, getId: getFolderId, onCommit: commitFolderOrder });
  const completedFolderDrag = useDragSort({
    items: foldersByState.completed,
    getId: getFolderId,
    onCommit: commitFolderOrder,
  });
  const archivedFolderDrag = useDragSort({
    items: foldersByState.archived,
    getId: getFolderId,
    onCommit: commitFolderOrder,
  });
  const folderDragByState: Record<TodoFolderState, DragSortResult<TodoFolder>> = {
    active: activeFolderDrag,
    completed: completedFolderDrag,
    archived: archivedFolderDrag,
  };

  const taskDrag = useDragSort({ items: activeItems, getId: getItemId, onCommit: commitTaskOrder });
  const myDayDrag = useDragSort({ items: myDayActiveItems, getId: getItemId, onCommit: commitMyDayOrder });

  const mutationBusy =
    createFolder.isPending ||
    createItem.isPending ||
    updateFolder.isPending ||
    updateItem.isPending ||
    deleteFolder.isPending ||
    deleteItem.isPending;

  useEffect(() => {
    if (foldersLoading) return;
    if (selectedListId === MY_DAY_VIEW_ID || selectedListId === TASKS_VIEW_ID) return;
    if (typeof selectedListId === "number" && folderMap.has(selectedListId)) return;
    setSelectedListId(foldersByState.active[0]?.id ?? visibleFolders[0]?.id ?? MY_DAY_VIEW_ID);
  }, [folderMap, foldersByState.active, foldersLoading, selectedListId, visibleFolders]);

  // Remember the open list and task so leaving To-Do and coming back
  // resumes here. A remembered task that no longer exists is dropped once
  // items have loaded (a remembered list is validated by the effect above).
  useEffect(() => {
    if (selectedListId !== null) writeLastSelection(LAST_TODO_VIEW_KEY, selectedListId);
  }, [selectedListId]);

  useEffect(() => {
    if (itemsLoading) return;
    if (selectedTaskId !== null && !items.some((item) => item.id === selectedTaskId)) {
      setSelectedTaskId(null);
      return;
    }
    writeLastSelection(LAST_TODO_TASK_KEY, selectedTaskId);
  }, [items, itemsLoading, selectedTaskId]);

  // Reset the completed-tasks toggle every time the visible list changes -
  // otherwise expanding "Completed" in one list (or My Day) left it open
  // when switching to the next, which reads as unrelated state leaking
  // across navigation.
  useEffect(() => {
    setShowCompletedItems(false);
  }, [selectedListId]);

  // Keep the in-place folder title field in sync with the selected folder,
  // and never with a folder that's no longer selected.
  useEffect(() => {
    setFolderNameDraft(selectedFolder?.name ?? "");
  }, [selectedFolder]);

  useEffect(() => {
    // Invalidate any autosave still in flight for the previous task, so
    // its response cannot land on this one's status indicator.
    autosaveTicket.current += 1;
    if (!selectedTask) {
      setDetailDraft(null);
      return;
    }
    setDetailDraft(taskDraftFromItem(selectedTask));
    setSaveStatus("idle");
    if (selectedTask.done) {
      setShowCompletedItems(true);
    }
    // Only reseed when switching to a *different* task - reseeding on every
    // field change (e.g. toggling "done" from the row while this task's
    // detail is open) would overwrite in-progress unsaved edits.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedTask?.id]);

  // Debounced autosave: any edit in the detail panel is written back a
  // moment after the user stops typing, so there is no manual "Save"
  // button to remember to click. The timeout is cleared and restarted on
  // every keystroke, and also cleared if the task is switched or closed
  // before it fires, so a stale draft can never be written to the wrong
  // task.
  useEffect(() => {
    if (!selectedTask || !detailDraft) return;

    const trimmedTitle = detailDraft.title.trim();
    const normalizedDeadline = detailDraft.deadline || null;
    const changed =
      trimmedTitle !== selectedTask.title ||
      detailDraft.notes.trim() !== selectedTask.notes ||
      normalizedDeadline !== selectedTask.deadline;

    if (!changed) {
      pendingDetailSave.current = null;
      setSaveStatus((current) => (current === "saved" || current === "idle" ? current : "idle"));
      return;
    }
    if (!trimmedTitle) {
      // A blank title can't be saved - wait for the user to type something
      // rather than nagging with an error toast mid-edit.
      pendingDetailSave.current = null;
      setSaveStatus("pending");
      return;
    }

    setSaveStatus("pending");
    const taskId = selectedTask.id;
    const payload = { title: trimmedTitle, notes: detailDraft.notes.trim(), deadline: normalizedDeadline };
    pendingDetailSave.current = { id: taskId, payload };
    const handle = window.setTimeout(() => {
      pendingDetailSave.current = null;
      const ticket = ++autosaveTicket.current;
      setSaveStatus("saving");
      autosaveItem
        .mutateAsync({ id: taskId, payload })
        .then(() => {
          if (ticket === autosaveTicket.current) setSaveStatus("saved");
        })
        .catch(() => {
          if (ticket !== autosaveTicket.current) return;
          setSaveStatus("error");
          toast.error("Failed to save task");
        });
    }, 700);

    return () => window.clearTimeout(handle);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detailDraft, selectedTask?.id]);

  /**
   * Close the detail panel, writing out any edit the debounced autosave had
   * not reached yet. Always use this instead of setSelectedTaskId(null) when
   * the user is dismissing the panel.
   */
  const closeDetail = useCallback(() => {
    const pending = pendingDetailSave.current;
    pendingDetailSave.current = null;
    if (pending) {
      autosaveTicket.current += 1;
      autosaveItem.mutateAsync(pending).catch(() => toast.error("Failed to save task"));
    }
    setSelectedTaskId(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * Click anywhere outside the detail panel dismisses it, so there is no need
   * to hunt for the close button. Task rows are exempt: they set their own
   * selection, and closing on their mousedown would fight the click that
   * opens the next task. Clicks outside the To-Do page itself (app nav,
   * header) are ignored too, so navigating away and back resumes with the
   * same task still open.
   */
  useEffect(() => {
    if (selectedTaskId === null) return;
    function handlePointerDown(event: MouseEvent) {
      const target = event.target as HTMLElement | null;
      if (!target || !target.isConnected) return;
      if (target.closest('[data-testid="todo-detail-panel"]')) return;
      if (target.closest("[data-todo-keep-detail-open]")) return;
      if (!target.closest('[data-testid="todo-page"]')) return;
      closeDetail();
    }
    document.addEventListener("mousedown", handlePointerDown);
    return () => document.removeEventListener("mousedown", handlePointerDown);
  }, [selectedTaskId, closeDetail]);


  useEffect(() => {
    if (!selectedTask || isMyDaySelected || isTasksSelected) return;
    if (selectedFolder && selectedFolder.id !== selectedTask.folder_id) {
      setSelectedTaskId(null);
    }
  }, [isMyDaySelected, isTasksSelected, selectedFolder, selectedTask]);

  useEffect(() => {
    if (!refocusAddTask) return;
    const handle = window.setTimeout(() => {
      addTaskInputRef.current?.focus();
      setRefocusAddTask(false);
    }, 0);
    return () => window.clearTimeout(handle);
    // `items.length` (not just the selected folder's) so the refocus also
    // fires for quick capture in the Tasks tab, which writes into the
    // inbox list rather than the selected one.
  }, [refocusAddTask, items.length, selectedFolderItems.length]);

  useEffect(() => {
    if (!focusFolderTitle) return;
    const handle = window.setTimeout(() => {
      folderTitleInputRef.current?.focus();
      folderTitleInputRef.current?.select();
      setFocusFolderTitle(false);
    }, 0);
    return () => window.clearTimeout(handle);
  }, [focusFolderTitle]);

  useEffect(() => {
    function handleOutsideClick(event: MouseEvent) {
      if (folderMenuRef.current && !folderMenuRef.current.contains(event.target as Node)) {
        setFolderMenuOpen(false);
      }
    }
    document.addEventListener("mousedown", handleOutsideClick);
    return () => document.removeEventListener("mousedown", handleOutsideClick);
  }, []);

  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      const typing = isTypingTarget(event.target);

      if (event.key.toLowerCase() === "n" && !event.metaKey && !event.ctrlKey && !event.altKey && !typing) {
        // My Day and Tasks have their own quick-capture box, so the
        // shortcut applies everywhere a composer is shown.
        if ((!selectedFolder && !isTasksSelected && !isMyDaySelected) || mutationBusy) return;
        event.preventDefault();
        addTaskInputRef.current?.focus();
        return;
      }

      if (event.key === "Escape") {
        setFolderMenuOpen(false);
        setSelectedTaskId(null);
        return;
      }

      // Arrow-key cursor movement through the currently visible tasks, and
      // Enter to check/uncheck whichever one is under the cursor.
      if (typing || visibleTasks.length === 0) return;

      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const currentIndex = visibleTasks.findIndex((task) => task.id === selectedTaskId);
        const delta = event.key === "ArrowDown" ? 1 : -1;
        const nextIndex =
          currentIndex === -1
            ? event.key === "ArrowDown"
              ? 0
              : visibleTasks.length - 1
            : Math.min(Math.max(currentIndex + delta, 0), visibleTasks.length - 1);
        setSelectedTaskId(visibleTasks[nextIndex].id);
      } else if (event.key === "Enter" && selectedTaskId !== null) {
        const current = visibleTasks.find((task) => task.id === selectedTaskId);
        if (current) {
          event.preventDefault();
          void toggleDone(current);
        }
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mutationBusy, selectedFolder, isTasksSelected, isMyDaySelected, selectedTaskId, visibleTasks]);

  /** Creates a list immediately (named "New list") and hands focus to its
   * title field, already selected - no separate "new list" form/dialog to
   * step through first. */
  async function createListInstant() {
    if (mutationBusy) return;
    try {
      const created = await createFolder.mutateAsync({ name: "New list", state: "active" });
      setExpandedSections((current) => ({ ...current, active: true }));
      setSelectedListId(created.id);
      setFolderMenuOpen(false);
      setFocusFolderTitle(true);
    } catch {
      toast.error("Failed to create list");
    }
  }

  /** Commits the in-place folder title on blur/Enter. Reverts to the saved
   * name instead of sending an empty one - the backend rejects blank names
   * outright, and silently snapping back is less jarring mid-edit than an
   * error toast for what's usually just an accidental blur. */
  async function commitFolderName() {
    if (!selectedFolder) return;
    const trimmed = folderNameDraft.trim();
    if (!trimmed) {
      setFolderNameDraft(selectedFolder.name);
      return;
    }
    if (trimmed === selectedFolder.name) return;
    try {
      await updateFolder.mutateAsync({ id: selectedFolder.id, payload: { name: trimmed } });
    } catch {
      toast.error("Failed to rename list");
      setFolderNameDraft(selectedFolder.name);
    }
  }

  async function moveFolderState(folder: TodoFolder, state: TodoFolderState) {
    try {
      await updateFolder.mutateAsync({ id: folder.id, payload: { state } });
      setExpandedSections((current) => ({ ...current, [state]: true }));
      setFolderMenuOpen(false);
      toast.success(state === "active" ? "List reactivated" : state === "completed" ? "List marked completed" : "List archived");
    } catch {
      toast.error("Failed to update list state");
    }
  }

  async function removeFolder(folder: TodoFolder) {
    if (!confirm(`Delete list "${folder.name}" and all of its tasks?`)) return;
    try {
      await deleteFolder.mutateAsync(folder.id);
      if (selectedListId === folder.id) {
        setSelectedListId(
          foldersByState.active.find((entry) => entry.id !== folder.id)?.id ??
            visibleFolders.find((entry) => entry.id !== folder.id)?.id ??
            MY_DAY_VIEW_ID
        );
      }
      if (selectedTask && selectedTask.folder_id === folder.id) {
        setSelectedTaskId(null);
      }
      setFolderMenuOpen(false);
      toast.success("List deleted");
    } catch {
      toast.error("Failed to delete list");
    }
  }

  /** Resolves the quick-capture inbox, creating it on first use so the
   * user never has to set it up. Matched by name, case-insensitively, and
   * only among active lists so an archived one isn't resurrected. */
  /** The folder that backs the Tasks tab. Matched on the `is_system` flag,
   * never on its name, so a list the user happens to call "Quick tasks"
   * is left completely alone. Created on first use. */
  async function resolveQuickTasksFolderId(): Promise<number> {
    if (quickTasksFolder) return quickTasksFolder.id;
    const created = await createFolder.mutateAsync({
      name: QUICK_TASKS_FOLDER_NAME,
      state: "active",
      is_system: true,
    });
    return created.id;
  }

  async function createTaskAtBottom(event: FormEvent) {
    event.preventDefault();
    if (!selectedFolder && !isTasksSelected && !isMyDaySelected) return;
    const title = newTaskTitle.trim();
    if (!title) {
      toast.error("Task title is required");
      return;
    }

    // The Tasks tab only shows dated work, so a quick task with no date
    // would be saved and then immediately vanish from the view that
    // created it. Default to today rather than silently hiding it. My Day
    // is literally "due today", so its quick tasks are always today.
    const deadline = isMyDaySelected ? todayDateKey : newTaskDeadline.trim() || (isTasksSelected ? todayDateKey : "");

    try {
      const folderId = selectedFolder ? selectedFolder.id : await resolveQuickTasksFolderId();
      await createItem.mutateAsync({
        folder_id: folderId,
        title,
        notes: "",
        deadline: deadline || null,
      });
      setNewTaskTitle("");
      setNewTaskDeadline("");
      setRefocusAddTask(true);
    } catch {
      toast.error("Failed to add task");
    }
  }

  async function toggleDone(item: TodoItem) {
    setPendingItemAction({ id: item.id, kind: "toggle" });
    try {
      await updateItem.mutateAsync({ id: item.id, payload: { done: !item.done } });
      if (!item.done) setShowCompletedItems(true);
    } catch {
      toast.error("Failed to update status");
    } finally {
      setPendingItemAction(null);
    }
  }

  async function removeItem(item: TodoItem) {
    if (!confirm(`Delete task "${item.title}"?`)) return;
    setPendingItemAction({ id: item.id, kind: "delete" });
    try {
      await deleteItem.mutateAsync(item.id);
      if (selectedTaskId === item.id) setSelectedTaskId(null);
      toast.success("Task deleted");
    } catch {
      toast.error("Failed to delete task");
    } finally {
      setPendingItemAction(null);
    }
  }

  function renderFolderRow(folder: TodoFolder, drag?: DragSortResult<TodoFolder>, index?: number) {
    const selected = selectedListId === folder.id;
    const dragProps = drag && index !== undefined ? drag.getItemProps(index) : null;
    const isBeingDragged = drag?.draggingId === folder.id;

    return (
      <li
        key={folder.id}
        className={clsx("px-2", isBeingDragged && "opacity-40")}
        data-testid={`todo-folder-row-${folder.id}`}
        {...dragProps}
      >
        <button
          type="button"
          className={clsx(
            "flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left transition-colors",
            dragProps && "cursor-grab active:cursor-grabbing",
            selected ? "bg-thanos-arc/12" : "hover:bg-thanos-panel-light"
          )}
          onClick={() => {
            setSelectedListId(folder.id);
            setFolderMenuOpen(false);
          }}
        >
          <span className={clsx("min-w-0 flex-1 truncate text-sm", selected ? "font-medium text-thanos-text" : "text-thanos-text")}>
            {folder.name}
          </span>
          <span className="shrink-0 rounded-full bg-thanos-panel px-2 py-0.5 text-xs text-thanos-text-dim">
            {folder.pending_item_count}
          </span>
        </button>
      </li>
    );
  }

  function renderTaskRow(
    item: TodoItem,
    options: { contextLabel?: string; drag?: DragSortResult<TodoItem>; index?: number }
  ) {
    const meta = deadlineMeta(item.deadline, item.done);
    const itemPending = pendingItemAction?.id === item.id;
    const selected = selectedTaskId === item.id;
    const dragProps = options.drag && options.index !== undefined ? options.drag.getItemProps(options.index) : null;
    const isBeingDragged = options.drag?.draggingId === item.id;

    return (
      <li
        key={item.id}
        data-task-title={item.title}
        data-testid={`todo-task-row-${item.id}`}
        data-todo-keep-detail-open=""
        className={clsx(isBeingDragged && "opacity-40")}
        {...dragProps}
      >
        <div
          className={clsx(
            "flex cursor-pointer items-center gap-3 rounded-md px-2 py-1.5 transition-colors",
            dragProps && "cursor-grab active:cursor-grabbing",
            selected ? "bg-thanos-arc/10" : "hover:bg-thanos-panel-light"
          )}
          onClick={() => setSelectedTaskId(item.id)}
        >
          <span onClick={(event) => event.stopPropagation()}>
            <Checkbox
              checked={item.done}
              disabled={mutationBusy || (itemPending && pendingItemAction?.kind === "toggle")}
              loading={itemPending && pendingItemAction?.kind === "toggle"}
              onClick={() => void toggleDone(item)}
            />
          </span>
          <div className="min-w-0 flex-1">
            <span className={clsx("block truncate text-sm", item.done ? "text-thanos-text-dim line-through" : "text-thanos-text")}>
              {item.title}
            </span>
            {item.notes ? <span className="mt-0.5 block truncate text-xs text-thanos-text-dim">{item.notes}</span> : null}
          </div>
          {options.contextLabel ? (
            <span className="shrink-0 rounded-full bg-thanos-panel px-2 py-0.5 text-xs text-thanos-text-dim">
              {options.contextLabel}
            </span>
          ) : null}
          {meta ? <span className={clsx("shrink-0 text-xs", meta.className)}>{meta.label}</span> : null}
        </div>
      </li>
    );
  }

  /** Active rows only. The "Nothing here yet." empty state lives here but
   * accounts for both lists, so a list holding only completed tasks shows
   * the completed section rather than claiming to be empty. */
  function renderActiveTasks(
    activeList: TodoItem[],
    completedList: TodoItem[],
    contextForRow?: (item: TodoItem) => string | undefined,
    drag?: DragSortResult<TodoItem>
  ) {
    if (activeList.length === 0 && completedList.length === 0) {
      return <p className="px-2 py-6 text-sm text-thanos-text-dim">Nothing here yet.</p>;
    }
    if (activeList.length === 0) {
      return <p className="px-2 py-3 text-xs text-thanos-text-dim">No active tasks.</p>;
    }
    // When dragging is enabled the hook owns the visible order (it holds
    // the live preview), so render its list rather than the raw one.
    const rows = drag ? drag.orderedItems : activeList;
    return (
      <ul className="space-y-0.5">
        {rows.map((item, index) => renderTaskRow(item, { contextLabel: contextForRow?.(item), drag, index }))}
      </ul>
    );
  }

  /** Tasks tab body: dated work grouped by urgency, with the group label
   * carrying the date context so individual rows stay terse. */
  /** The "which list is this from" chip shown in cross-list views.
   * Quick tasks belong to no list the user can see, so they get no chip
   * rather than one naming the hidden inbox. */
  function contextLabelFor(item: TodoItem): string | undefined {
    if (item.folder_id === quickTasksFolderId) return undefined;
    return folderMap.get(item.folder_id)?.name ?? "?";
  }

  function renderDatedTasks() {
    const contextForRow = (item: TodoItem) => contextLabelFor(item);
    const anyOpen = datedActiveItems.length > 0;
    if (!anyOpen && datedCompletedItems.length === 0) {
      return <p className="px-2 py-6 text-sm text-thanos-text-dim">No scheduled tasks. Add one below.</p>;
    }
    if (!anyOpen) {
      return <p className="px-2 py-3 text-xs text-thanos-text-dim">Nothing scheduled — all caught up.</p>;
    }
    return (
      <div className="space-y-4">
        {DATE_BUCKET_META.map(({ key, label, className }) => {
          const bucket = datedBuckets[key];
          if (bucket.length === 0) return null;
          return (
            <div key={key} data-testid={`todo-tasks-bucket-${key}`}>
              <div className="mb-1 flex items-baseline gap-2 px-2">
                <span className={clsx("text-xs font-medium uppercase tracking-wider", className)}>{label}</span>
                <span className="text-xs text-thanos-text-dim">{bucket.length}</span>
              </div>
              <ul className="space-y-0.5">{bucket.map((item) => renderTaskRow(item, { contextLabel: contextForRow(item) }))}</ul>
            </div>
          );
        })}
      </div>
    );
  }

  /** The collapsible "Completed (n)" block. Rendered *below* the add-task
   * box so finished work never sits between you and the input you use
   * most - the composer stays put right under the live list instead of
   * being pushed down the page as tasks get ticked off. */
  function renderCompletedTasks(completedList: TodoItem[], contextForRow?: (item: TodoItem) => string | undefined) {
    if (completedList.length === 0) return null;
    return (
      <div className="mt-3">
        <button
          type="button"
          className="rounded px-2 py-1 text-xs text-thanos-text-dim transition-colors hover:bg-thanos-panel-light hover:text-thanos-text"
          onClick={() => setShowCompletedItems((current) => !current)}
          data-testid="todo-completed-toggle"
        >
          {showCompletedItems ? "▾" : "▸"} Completed ({completedList.length})
        </button>
        {showCompletedItems ? (
          <ul className="thanos-anim-fade-in mt-1 space-y-0.5">
            {completedList.map((item) => renderTaskRow(item, { contextLabel: contextForRow?.(item) }))}
          </ul>
        ) : null}
      </div>
    );
  }

  if (foldersLoading || itemsLoading) {
    return (
      <div className="flex h-full items-center justify-center px-6 py-6">
        <div className="flex items-center gap-3 text-sm text-thanos-text-dim">
          <Spinner />
          Loading…
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0" data-testid="todo-page">
      {/* --- Lists sidebar --- */}
      <aside className="flex w-72 shrink-0 flex-col border-r border-thanos-border bg-thanos-panel">
        <div className="flex items-center justify-between gap-2 border-b border-thanos-border px-4 py-4">
          <h1 className="text-base font-semibold text-thanos-text">To-Do</h1>
          <button
            onClick={() => void createListInstant()}
            title="New list"
            disabled={mutationBusy}
            className="thanos-btn thanos-btn-icon thanos-btn-primary"
            data-testid="todo-new-folder-button"
          >
            +
          </button>
        </div>

        <div className="flex-1 overflow-y-auto py-2">
          <button
            type="button"
            className={clsx(
              "mx-2 flex w-[calc(100%-1rem)] items-center justify-between gap-2 rounded-md px-2.5 py-2 text-left transition-colors",
              isMyDaySelected ? "bg-thanos-arc/12" : "hover:bg-thanos-panel-light"
            )}
            onClick={() => {
              setSelectedListId(MY_DAY_VIEW_ID);
              setFolderMenuOpen(false);
            }}
            data-testid="todo-my-day-button"
          >
            <span className={clsx("text-sm", isMyDaySelected ? "font-medium text-thanos-text" : "text-thanos-text")}>My Day</span>
            {/* Open items only, matching the folder badges below (which use
                the backend's `pending_item_count`) and the nav badge.
                Counting completed work here made My Day claim tasks that
                were already struck through. */}
            <span className="rounded-full bg-thanos-panel px-1.5 py-0.5 text-xs text-thanos-text-dim">{myDayActiveItems.length}</span>
          </button>

          <button
            type="button"
            className={clsx(
              "mx-2 mt-0.5 flex w-[calc(100%-1rem)] items-center justify-between gap-2 rounded-md px-2.5 py-2 text-left transition-colors",
              isTasksSelected ? "bg-thanos-arc/12" : "hover:bg-thanos-panel-light"
            )}
            onClick={() => {
              setSelectedListId(TASKS_VIEW_ID);
              setFolderMenuOpen(false);
            }}
            data-testid="todo-tasks-button"
          >
            <span className={clsx("text-sm", isTasksSelected ? "font-medium text-thanos-text" : "text-thanos-text")}>Tasks</span>
            <span className="flex shrink-0 items-center gap-1">
              {/* Missed work is the reason to open this tab, so surface it
                  in the sidebar instead of making the user go look. */}
              {datedBuckets.overdue.length > 0 ? (
                <span
                  className="rounded-full bg-thanos-red/15 px-1.5 py-0.5 text-xs text-thanos-red"
                  title={`${datedBuckets.overdue.length} missed`}
                >
                  {datedBuckets.overdue.length}
                </span>
              ) : null}
              <span className="rounded-full bg-thanos-panel px-1.5 py-0.5 text-xs text-thanos-text-dim">{datedActiveItems.length}</span>
            </span>
          </button>

          {SECTION_META.map((section) => {
            const sectionFolders = foldersByState[section.key];
            if (sectionFolders.length === 0) return null;
            const expanded = expandedSections[section.key];

            return (
              <div key={section.key} className="mt-2">
                <button
                  type="button"
                  className="flex w-full items-baseline gap-2 px-4 py-1.5 text-left"
                  onClick={() => setExpandedSections((current) => ({ ...current, [section.key]: !current[section.key] }))}
                  data-testid={`todo-section-toggle-${section.key}`}
                >
                  <span className="text-[10px] font-semibold uppercase tracking-wider text-thanos-text-dim">{section.label}</span>
                  <span className="text-xs text-thanos-text-dim/70">{sectionFolders.length}</span>
                </button>

                {expanded ? (
                  <ul className="space-y-0.5">
                    {folderDragByState[section.key].orderedItems.map((folder, index) =>
                      renderFolderRow(folder, folderDragByState[section.key], index)
                    )}
                  </ul>
                ) : null}
              </div>
            );
          })}
        </div>
      </aside>

      {/* --- List / My Day pane --- */}
      <div className="flex flex-1 flex-col overflow-hidden">
        {!isMyDaySelected && !isTasksSelected && !selectedFolder ? (
          <div className="flex flex-1 items-center justify-center text-thanos-text-dim">
            <div className="text-center">
              <p className="mb-3">Select a list, or create a new one to get started.</p>
              <button onClick={() => void createListInstant()} className="thanos-btn thanos-btn-primary">
                + New list
              </button>
            </div>
          </div>
        ) : (
          <div className={clsx("grid h-full min-h-0 grid-cols-1", selectedTask ? "xl:grid-cols-[minmax(0,1fr)_360px]" : null)}>
            <div className="flex min-h-0 flex-col">
              <div className="flex items-center justify-between gap-3 border-b border-thanos-border px-6 py-3">
                {isMyDaySelected || isTasksSelected ? (
                  <h2 className="text-xl font-semibold text-thanos-text">{isTasksSelected ? "Tasks" : "My Day"}</h2>
                ) : (
                  <input
                    ref={folderTitleInputRef}
                    value={folderNameDraft}
                    onChange={(event) => setFolderNameDraft(event.target.value)}
                    onBlur={() => void commitFolderName()}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        (event.target as HTMLInputElement).blur();
                      }
                    }}
                    disabled={mutationBusy}
                    className="min-w-0 flex-1 rounded-md bg-transparent px-1 text-xl font-semibold text-thanos-text outline-none transition-colors hover:bg-thanos-panel-light focus:bg-thanos-panel-light"
                    data-testid="todo-folder-name-input"
                  />
                )}

                {/* Open count first, done count only when there is one.
                    Previously this was the raw total, so a list with the
                    "Completed" section collapsed announced "12 tasks"
                    above 4 visible rows. */}
                <span className="shrink-0 text-xs text-thanos-text-dim">
                  {headerCounts.open} task{headerCounts.open === 1 ? "" : "s"}
                  {headerCounts.done > 0 ? ` · ${headerCounts.done} done` : ""}
                </span>

                {!isMyDaySelected && !isTasksSelected && selectedFolder ? (
                  <div ref={folderMenuRef} className="relative shrink-0">
                    <button
                      type="button"
                      className="thanos-btn thanos-btn-icon thanos-btn-ghost"
                      disabled={mutationBusy}
                      onClick={() => setFolderMenuOpen((current) => !current)}
                      aria-label={`Open list menu for ${selectedFolder.name}`}
                    >
                      ⋯
                    </button>
                    {folderMenuOpen ? (
                      <div className="thanos-anim-pop-in absolute right-0 top-full z-20 mt-1 w-48 rounded-lg border border-thanos-border bg-thanos-panel py-1 shadow-lg">
                        {selectedFolder.state !== "active" ? (
                          <button
                            type="button"
                            className="flex w-full px-3 py-1.5 text-left text-sm text-thanos-text transition-colors hover:bg-thanos-panel-light"
                            onClick={() => void moveFolderState(selectedFolder, "active")}
                          >
                            Reactivate list
                          </button>
                        ) : null}
                        {selectedFolder.state !== "completed" ? (
                          <button
                            type="button"
                            className="flex w-full px-3 py-1.5 text-left text-sm text-thanos-text transition-colors hover:bg-thanos-panel-light"
                            onClick={() => void moveFolderState(selectedFolder, "completed")}
                          >
                            Mark list completed
                          </button>
                        ) : null}
                        {selectedFolder.state !== "archived" ? (
                          <button
                            type="button"
                            className="flex w-full px-3 py-1.5 text-left text-sm text-thanos-text transition-colors hover:bg-thanos-panel-light"
                            onClick={() => void moveFolderState(selectedFolder, "archived")}
                          >
                            Archive list
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="flex w-full px-3 py-1.5 text-left text-sm text-thanos-red transition-colors hover:bg-thanos-red/10"
                          onClick={() => void removeFolder(selectedFolder)}
                        >
                          Delete list
                        </button>
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>

              <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">
                {isTasksSelected
                  ? renderDatedTasks()
                  : isMyDaySelected
                    ? renderActiveTasks(
                        myDayActiveItems,
                        myDayCompletedItems,
                        (item) => contextLabelFor(item),
                        myDayDrag
                      )
                    : renderActiveTasks(activeItems, completedItems, undefined, taskDrag)}

                {isTasksSelected || isMyDaySelected || selectedFolder ? (
                  <form
                    onSubmit={createTaskAtBottom}
                    className="mt-3 flex items-center gap-2 rounded-lg border border-thanos-border bg-thanos-panel-light/60 px-3 py-2"
                  >
                    <button
                      type="submit"
                      disabled={mutationBusy}
                      aria-label="Add task"
                      className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-base leading-none text-thanos-arc transition-colors hover:bg-thanos-arc/12"
                    >
                      +
                    </button>
                    <input
                      ref={addTaskInputRef}
                      value={newTaskTitle}
                      onChange={(event) => setNewTaskTitle(event.target.value)}
                      className="min-w-0 flex-1 bg-transparent text-sm text-thanos-text outline-none placeholder:text-thanos-text-dim"
                      placeholder={isMyDaySelected ? "Add a task for today" : isTasksSelected ? "Add a quick task" : "Add a task"}
                      disabled={mutationBusy}
                      data-testid="todo-add-task-input"
                    />
                    {isMyDaySelected ? null : (
                      <>
                        <button
                          type="button"
                          className={clsx(
                            "shrink-0 rounded-full border px-2 py-0.5 text-[11px] transition-colors",
                            newTaskDeadline === todayDateKey
                              ? "border-thanos-arc/50 bg-thanos-arc/12 text-thanos-arc"
                              : "border-thanos-border text-thanos-text-dim hover:text-thanos-text"
                          )}
                          onClick={() => setNewTaskDeadline((current) => (current === todayDateKey ? "" : todayDateKey))}
                          disabled={mutationBusy}
                        >
                          today
                        </button>
                        <button
                          type="button"
                          className={clsx(
                            "shrink-0 rounded-full border px-2 py-0.5 text-[11px] transition-colors",
                            newTaskDeadline === tomorrowDateKey
                              ? "border-thanos-arc/50 bg-thanos-arc/12 text-thanos-arc"
                              : "border-thanos-border text-thanos-text-dim hover:text-thanos-text"
                          )}
                          onClick={() => setNewTaskDeadline((current) => (current === tomorrowDateKey ? "" : tomorrowDateKey))}
                          disabled={mutationBusy}
                        >
                          tmrw
                        </button>
                        <label
                          className={clsx(
                            "relative shrink-0 cursor-pointer rounded-full border px-2 py-0.5 text-[11px] transition-colors",
                            newTaskDeadline && newTaskDeadline !== todayDateKey && newTaskDeadline !== tomorrowDateKey
                              ? "border-thanos-arc/50 bg-thanos-arc/12 text-thanos-arc"
                              : "border-thanos-border text-thanos-text-dim hover:text-thanos-text"
                          )}
                        >
                          {newTaskDeadline && newTaskDeadline !== todayDateKey && newTaskDeadline !== tomorrowDateKey
                            ? format(parseISO(newTaskDeadline), "MMM d")
                            : "date"}
                          <input
                            type="date"
                            value={newTaskDeadline}
                            onChange={(event) => setNewTaskDeadline(event.target.value)}
                            className="absolute inset-0 h-full w-full cursor-pointer opacity-0"
                            disabled={mutationBusy}
                            data-testid="todo-add-task-deadline-input"
                          />
                        </label>
                      </>
                    )}
                  </form>
                ) : null}

                {isTasksSelected
                  ? renderCompletedTasks(datedCompletedItems, contextLabelFor)
                  : isMyDaySelected
                    ? renderCompletedTasks(myDayCompletedItems, contextLabelFor)
                    : renderCompletedTasks(completedItems)}
              </div>
            </div>

            {selectedTask && detailDraft ? (
              <TodoDetailPanel
                task={selectedTask}
                draft={detailDraft}
                sourceListName={selectedTaskFolderName}
                disabled={mutationBusy}
                saveStatus={saveStatus}
                deleteLoading={pendingItemAction?.id === selectedTask.id && pendingItemAction.kind === "delete"}
                onChange={setDetailDraft}
                onClose={closeDetail}
                onDelete={() => void removeItem(selectedTask)}
              />
            ) : null}
          </div>
        )}
      </div>
    </div>
  );
}

function TodoDetailPanel({
  task,
  draft,
  sourceListName,
  disabled,
  saveStatus,
  deleteLoading,
  onChange,
  onClose,
  onDelete,
}: {
  task: TodoItem;
  draft: TaskDetailDraft;
  sourceListName: string | null;
  disabled: boolean;
  saveStatus: SaveStatus;
  deleteLoading: boolean;
  onChange: (draft: TaskDetailDraft) => void;
  onClose: () => void;
  onDelete: () => void;
}) {
  const meta = deadlineMeta(draft.deadline || null, task.done);

  return (
    <aside className="thanos-anim-slide-in-right flex h-full min-h-0 flex-col border-l border-thanos-border bg-thanos-panel/95" data-testid="todo-detail-panel">
      <div className="flex items-center justify-between gap-3 border-b border-thanos-border px-5 py-3">
        <span className="text-xs text-thanos-text-dim">{sourceListName ? `List · ${sourceListName}` : "Task"}</span>
        <div className="flex items-center gap-3">
          <SaveStatusIndicator status={saveStatus} />
          <button type="button" className="text-sm text-thanos-text-dim transition-colors hover:text-thanos-text" onClick={onClose} aria-label="Close task details">
            ✕
          </button>
        </div>
      </div>


      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
        <div className="space-y-4">
          <div className="rounded-lg bg-thanos-panel-light/50 p-3">
            <div className="flex items-center gap-2.5">
              <Checkbox checked={task.done} disabled={disabled} onClick={() => {}} readOnly />
              <input
                value={draft.title}
                onChange={(event) => onChange({ ...draft, title: event.target.value })}
                className="w-full min-w-0 flex-1 bg-transparent text-base font-medium text-thanos-text outline-none placeholder:text-thanos-text-dim"
                placeholder="Task title"
                disabled={disabled}
                data-testid="todo-detail-title-input"
              />
            </div>
            {meta ? <span className={clsx("mt-2 inline-block pl-7 text-xs", meta.className)}>{meta.label}</span> : null}
          </div>

          <div className="rounded-lg bg-thanos-panel-light/50 p-3">
            <div className="text-[10px] uppercase tracking-wider text-thanos-text-dim">Due date</div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="rounded-full border border-thanos-border px-2.5 py-1 text-xs text-thanos-text-dim transition-colors hover:border-thanos-arc/50 hover:text-thanos-text"
                disabled={disabled}
                onClick={() => onChange({ ...draft, deadline: format(new Date(), "yyyy-MM-dd") })}
              >
                today
              </button>
              <button
                type="button"
                className="rounded-full border border-thanos-border px-2.5 py-1 text-xs text-thanos-text-dim transition-colors hover:border-thanos-arc/50 hover:text-thanos-text"
                disabled={disabled}
                onClick={() => onChange({ ...draft, deadline: format(addDays(new Date(), 1), "yyyy-MM-dd") })}
              >
                tomorrow
              </button>
              <button
                type="button"
                className="rounded-full border border-thanos-border px-2.5 py-1 text-xs text-thanos-text-dim transition-colors hover:border-thanos-arc/50 hover:text-thanos-text"
                disabled={disabled}
                onClick={() => onChange({ ...draft, deadline: "" })}
              >
                clear
              </button>
              <input
                type="date"
                value={draft.deadline}
                onChange={(event) => onChange({ ...draft, deadline: event.target.value })}
                className="thanos-input !w-auto !py-1 text-xs"
                disabled={disabled}
                data-testid="todo-detail-deadline-input"
              />
            </div>
          </div>

          <div className="rounded-lg bg-thanos-panel-light/50 p-3">
            <div className="text-[10px] uppercase tracking-wider text-thanos-text-dim">Notes</div>
            <textarea
              value={draft.notes}
              onChange={(event) => onChange({ ...draft, notes: event.target.value })}
              className="mt-2 min-h-40 w-full resize-y rounded-md border border-thanos-border bg-thanos-bg px-3 py-2 font-mono text-sm text-thanos-text outline-none placeholder:text-thanos-text-dim"
              placeholder="Add notes"
              disabled={disabled}
              data-testid="todo-detail-notes-input"
            />
          </div>
        </div>
      </div>

      <div className="flex items-center justify-between gap-2 border-t border-thanos-border px-5 py-3">
        <button type="button" className="thanos-btn thanos-btn-sm thanos-btn-danger" disabled={disabled} onClick={onDelete}>
          {deleteLoading ? <Spinner /> : "Delete"}
        </button>
        <button type="button" className="thanos-btn thanos-btn-sm thanos-btn-primary" disabled={disabled} onClick={onClose}>
          Close
        </button>
      </div>
    </aside>
  );
}

function SaveStatusIndicator({ status }: { status: SaveStatus }) {
  if (status === "saving") {
    return (
      <span className="flex items-center gap-1.5 text-xs text-thanos-text-dim">
        <Spinner /> Saving…
      </span>
    );
  }
  if (status === "saved") {
    return <span className="text-xs text-thanos-arc">Saved</span>;
  }
  if (status === "error") {
    return <span className="text-xs text-thanos-red">Save failed</span>;
  }
  return null;
}

/** A small, modern checkbox control - rounded square, filled + checkmark
 * when done, subtle border otherwise. Replaces the old ASCII "[x]"/"[ ]"
 * bracket style, which read as dated rather than minimal. */
function Checkbox({
  checked,
  disabled,
  loading,
  onClick,
  readOnly = false,
}: {
  checked: boolean;
  disabled?: boolean;
  loading?: boolean;
  onClick: () => void;
  readOnly?: boolean;
}) {
  const shared = clsx(
    "flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[5px] border transition-colors",
    checked ? "border-thanos-arc bg-thanos-arc" : "border-thanos-border bg-transparent"
  );
  if (readOnly) {
    return (
      <span className={shared} aria-hidden="true">
        {checked ? <CheckIcon /> : null}
      </span>
    );
  }
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      aria-label={checked ? "Mark task as not done" : "Mark task as done"}
      className={clsx(shared, "hover:border-thanos-arc/70")}
    >
      {loading ? <Spinner /> : checked ? <CheckIcon /> : null}
    </button>
  );
}

function CheckIcon() {
  return (
    <svg viewBox="0 0 16 16" className="h-3 w-3 text-[#181a1e]" fill="none" aria-hidden="true">
      <path d="M3 8.5L6.2 11.5L13 4.5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function Spinner() {
  return <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-r-transparent" aria-hidden="true" />;
}
