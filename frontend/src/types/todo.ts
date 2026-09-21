export type TodoFolderState = "active" | "completed" | "archived";

export interface TodoFolder {
  id: number;
  parent_id: number | null;
  name: string;
  color: string;
  state: TodoFolderState;
  /** Thanos-managed folder (the Tasks-tab inbox). Hidden from the sidebar. */
  is_system: boolean;
  position: number;
  created_at: string;
  item_count: number;
  direct_item_count: number;
  pending_item_count: number;
}

export interface TodoFolderCreate {
  name: string;
  color?: string;
  state?: TodoFolderState;
  parent_id?: number | null;
  is_system?: boolean;
}

export interface TodoFolderUpdate {
  name?: string;
  color?: string;
  state?: TodoFolderState;
  parent_id?: number | null;
  position?: number;
}

export interface TodoFolderReorderEntry {
  folder_id: number;
  parent_id: number | null;
  position: number;
}

export interface TodoItem {
  id: number;
  folder_id: number;
  title: string;
  notes: string;
  deadline: string | null;
  done: boolean;
  is_favorite: boolean;
  position: number;
  /** Rank within the cross-list My Day view. Independent of `position`
   * so prioritising the day never reshuffles the source lists. */
  my_day_position: number;
  created_at: string;
  updated_at: string;
}

export interface TodoItemCreate {
  folder_id: number;
  title: string;
  notes?: string;
  deadline?: string | null;
  is_favorite?: boolean;
}

export interface TodoItemUpdate {
  folder_id?: number;
  title?: string;
  notes?: string;
  deadline?: string | null;
  done?: boolean;
  is_favorite?: boolean;
  position?: number;
}
