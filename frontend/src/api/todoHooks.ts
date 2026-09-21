import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type {
  TodoFolder,
  TodoFolderCreate,
  TodoFolderReorderEntry,
  TodoFolderState,
  TodoFolderUpdate,
  TodoItem,
  TodoItemCreate,
  TodoItemUpdate,
} from "../types/todo";
import { openTodayTodos } from "../utils/todoToday";
import { useFeature } from "../hooks/useDeploymentConfig";

export function useTodoFolders(state?: TodoFolderState) {
  return useQuery({
    queryKey: ["todo-folders", state ?? "all"],
    queryFn: async () =>
      (await api.get<TodoFolder[]>("/todo/folders", { params: state ? { state } : undefined })).data,
  });
}

export function useTodoItems(folderId?: number, enabled = true) {
  return useQuery({
    queryKey: ["todo-items", folderId ?? "all"],
    queryFn: async () =>
      (await api.get<TodoItem[]>("/todo/items", { params: folderId ? { folder_id: folderId } : undefined })).data,
    enabled,
  });
}

/**
 * How many of the current user's to-dos are due today and still open.
 *
 * Shares the `["todo-items", "all"]` query key with the To-Do page, so
 * rendering this in the sidebar on every route costs no extra request -
 * TanStack Query serves both from one cache entry, and any mutation on
 * the To-Do page already invalidates it, which keeps the badge live.
 */
export function useTodayTodoCount(): number {
  // Skipped entirely when the To-Do section is switched off - the endpoint
  // 404s in that case, and firing it from the sidebar on every route would
  // mean a failed request on every page load for a feature the operator
  // has deliberately turned off.
  const enabled = useFeature("todo");
  const { data: items = [] } = useTodoItems(undefined, enabled);
  return openTodayTodos(items).length;
}

export function useCreateTodoFolder() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TodoFolderCreate) => (await api.post<TodoFolder>("/todo/folders", payload)).data,
    onSuccess: (created) => {
      // Publish the new folder into the cache *synchronously* before the
      // refetch that `invalidateQueries` kicks off.
      //
      // `invalidateQueries` only schedules a refetch, so when the caller's
      // `await mutateAsync(...)` resolves the folder list still does not
      // contain this folder. A caller that immediately selects it (the
      // "create a list and focus its title" flow) therefore pointed at an
      // id that was not in the list yet, and TodoList's "selected folder
      // no longer exists" guard bounced the selection to the *first*
      // folder - so the rename landed on the wrong list.
      //
      // Only the two caches this folder actually belongs to are touched:
      // the unfiltered list, and the one for its own state.
      for (const key of [["todo-folders", "all"], ["todo-folders", created.state]]) {
        qc.setQueryData<TodoFolder[]>(key, (current) =>
          current && !current.some((folder) => folder.id === created.id) ? [...current, created] : current
        );
      }
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export function useUpdateTodoFolder() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: TodoFolderUpdate }) =>
      (await api.patch<TodoFolder>(`/todo/folders/${id}`, payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export function useDeleteTodoFolder() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/todo/folders/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export function useReorderTodoFolders() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TodoFolderReorderEntry[]) =>
      (await api.put<TodoFolder[]>("/todo/folders/reorder", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export interface TodoItemReorderEntry {
  item_id: number;
  folder_id: number;
  position: number;
}

/** Applies an entire task drag in one atomic request - see the matching
 * endpoint's docstring for why this replaced a loop of PATCHes. */
export function useReorderTodoItems() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TodoItemReorderEntry[]) =>
      (await api.put<TodoItem[]>("/todo/items/reorder", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export interface TodoMyDayReorderEntry {
  item_id: number;
  my_day_position: number;
}

/** Re-ranks the cross-list My Day view. Writes only `my_day_position`, so
 * the order of tasks inside their own lists is untouched. */
export function useReorderMyDayItems() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TodoMyDayReorderEntry[]) =>
      (await api.put<TodoItem[]>("/todo/items/my-day/reorder", payload)).data,
    onSuccess: () => {
      // Only items move; folder counts are unaffected, so the folder
      // query is deliberately left alone.
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export function useCreateTodoItem() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: TodoItemCreate) => (await api.post<TodoItem>("/todo/items", payload)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}

export function useUpdateTodoItem() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: TodoItemUpdate }) =>
      (await api.patch<TodoItem>(`/todo/items/${id}`, payload)).data,
    onSuccess: (updated, { payload }) => {
      // Patch the returned row straight into the cache instead of
      // refetching the whole list.
      //
      // This mutation backs the detail panel's debounced autosave, so it
      // fires repeatedly while typing. Invalidating both lists on every
      // save meant two full refetches per keystroke-burst, each replacing
      // every item object and re-rendering the entire page - which is what
      // made editing feel laggy.
      qc.setQueriesData<TodoItem[]>({ queryKey: ["todo-items"] }, (current) =>
        current?.map((item) => (item.id === updated.id ? updated : item))
      );

      // Folder rows show a pending count, and moving an item changes which
      // folder owns it - both only need a refetch when those fields
      // actually changed, not on every title/notes/deadline edit.
      if (payload.done !== undefined || payload.folder_id !== undefined) {
        qc.invalidateQueries({ queryKey: ["todo-folders"] });
        qc.invalidateQueries({ queryKey: ["todo-items"] });
      }
    },
  });
}

export function useDeleteTodoItem() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/todo/items/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["todo-folders"] });
      qc.invalidateQueries({ queryKey: ["todo-items"] });
    },
  });
}
