import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type { Note, NoteCreate, NoteUpdate } from "../types/notes";

export function useNotes(q = "") {
  return useQuery({
    queryKey: ["notes", q],
    queryFn: async () => (await api.get<Note[]>("/notes", { params: q ? { q } : undefined })).data,
    // Team notes are collaborative, so a teammate's save should show up
    // without a manual refresh. The Notes page only adopts an incoming
    // version when the local editor has no unsaved changes (see Notes.tsx),
    // so this can never yank text out from under someone mid-sentence.
    //
    // The polling interval is the background safety net; the checks that
    // actually matter are the immediate ones - opening a note, and coming
    // back to the tab - which is why the focus/mount refetches are
    // "always". The 5s staleTime de-duplicates bursts of simultaneous
    // refetch triggers (e.g. a tab-switch that fires both focus and mount
    // within the same tick) while still guaranteeing a returning user sees
    // teammates' edits within 5 seconds — well within "instantly" for
    // collaborative note-taking.
    refetchInterval: 30_000,
    staleTime: 5_000,
    refetchOnWindowFocus: "always",
    refetchOnMount: "always",
  });
}

export function useCreateNote() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload: NoteCreate) => (await api.post<Note>("/notes", payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notes"] }),
  });
}

export function useUpdateNote() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, payload }: { id: number; payload: NoteUpdate }) =>
      (await api.patch<Note>(`/notes/${id}`, payload)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notes"] }),
  });
}

export function useDeleteNote() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => api.delete(`/notes/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notes"] }),
  });
}

export interface NoteReorderEntry {
  note_id: number;
  position: number;
}

export function useReorderNotes() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (entries: NoteReorderEntry[]) => (await api.put<Note[]>("/notes/reorder", entries)).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notes"] }),
  });
}
