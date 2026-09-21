import axios, { type AxiosInstance } from "axios";
import { useAuthStore } from "../store/authStore";

/** Default ceiling for ordinary CRUD calls.
 *
 * Without any timeout, axios waits forever: if the backend accepts the
 * socket but never answers (a wedged worker, a proxy that black-holes the
 * connection, a laptop resuming from sleep) the mutation stays `isPending`
 * for the lifetime of the tab, so the button spins and TanStack Query
 * never runs onError. 30s is far longer than any normal request here. */
export const REQUEST_TIMEOUT_MS = 30_000;

/** Ceiling for calls that legitimately take minutes.
 *
 * Anything that shells out to `gcloud storage` or copies the database
 * inherits the backend's own cloud_backup_timeout_seconds (900s default),
 * so the client must stay above that or it would abort a transfer that was
 * about to succeed - and, worse, leave the user unsure whether it landed.
 * Sized to the server ceiling plus headroom for the HTTP round trip. */
export const SLOW_REQUEST_TIMEOUT_MS = 960_000;

export const api: AxiosInstance = axios.create({
  baseURL: "/api",
  timeout: REQUEST_TIMEOUT_MS,
});

api.interceptors.request.use((config) => {
  const token = useAuthStore.getState().token;
  if (token) {
    config.headers = config.headers ?? {};
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      useAuthStore.getState().logout();
    }
    return Promise.reject(error);
  }
);

/** Build an absolute ws(s):// URL for a backend WebSocket route, carrying
 * the session token.
 *
 * The browser's WebSocket API has no way to set an Authorization header,
 * so the token travels as a query parameter - the standard workaround.
 * It is not logged anywhere on the way (the backend's request log covers
 * HTTP only) and rides the same TLS connection as every other request. */
export function wsUrl(path: string): string {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  const host = window.location.host;
  const token = useAuthStore.getState().token;
  const separator = path.includes("?") ? "&" : "?";
  const auth = token ? `${separator}token=${encodeURIComponent(token)}` : "";
  return `${proto}://${host}${path}${auth}`;
}
