// Mirrors backend/app/schemas/note.py exactly. Keep the caps in sync with
// the pydantic model - the UI disables its "add" affordances at these limits
// so the client never has to surface a 422 from the API.
export const MAX_TABLE_COLUMNS = 60;
export const MAX_TABLE_ROWS = 2000;
export const MAX_CELL_LENGTH = 10_000;
export const MIN_COLUMN_WIDTH = 48;
export const MAX_COLUMN_WIDTH = 1200;
export const MIN_ROW_HEIGHT = 24;
export const MAX_ROW_HEIGHT = 600;

export interface NoteTableColumn {
  id: string;
  label: string;
  width: number;
}

export interface NoteTableRow {
  id: string;
  height: number;
  cells: Record<string, string>;
}

export interface NoteTable {
  columns: NoteTableColumn[];
  rows: NoteTableRow[];
}

export interface Note {
  id: number;
  title: string;
  content: string;
  tags: string;
  is_pinned: boolean;
  /** Manual drag-sort rank within the note's list section. */
  position: number;
  table_data: NoteTable | null;
  /** null = a private personal note; set = shared with that team. */
  team_id: number | null;
  team_name: string | null;
  owner_username: string | null;
  /** Whether the signed-in user wrote it (only authors may unshare/delete). */
  is_owner: boolean;
  created_at: string;
  updated_at: string;
}

export interface NoteCreate {
  title?: string;
  content?: string;
  tags?: string;
  is_pinned?: boolean;
  team_id?: number | null;
}

export interface NoteUpdate {
  title?: string;
  content?: string;
  tags?: string;
  is_pinned?: boolean;
  // Absent leaves the table untouched; an explicit null deletes it.
  table_data?: NoteTable | null;
  // Absent leaves sharing untouched; an explicit null unshares the note.
  team_id?: number | null;
  /**
   * The `updated_at` this edit was based on. The API rejects the write with
   * 409 if someone else saved in the meantime, instead of overwriting them.
   * Omit to force the save through.
   */
  expected_updated_at?: string;
}
