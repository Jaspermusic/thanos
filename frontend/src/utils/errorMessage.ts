import { isAxiosError } from "axios";

/**
 * Pull the real, specific reason out of a failed API call (FastAPI's
 * `{"detail": "..."}` error body) instead of a generic "something went
 * wrong" - e.g. "Username already exists" or "Password must be at least 8
 * characters" rather than just "Failed to create user". Falls back to a
 * caller-supplied default only when the server didn't send a usable
 * message (network error, unexpected shape, etc.).
 */
export function getErrorMessage(error: unknown, fallback: string): string {
  if (isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    if (typeof detail === "string" && detail.trim()) {
      return detail;
    }
    if (Array.isArray(detail) && detail.length > 0) {
      // FastAPI/Pydantic validation errors come back as a list of
      // {loc, msg, type} objects rather than a plain string.
      const first = detail[0];
      if (first && typeof first.msg === "string") {
        return first.msg;
      }
    }
    if (error.response?.status === 0 || error.code === "ERR_NETWORK") {
      return "Could not reach the server - check your connection and try again.";
    }
  }
  return fallback;
}
