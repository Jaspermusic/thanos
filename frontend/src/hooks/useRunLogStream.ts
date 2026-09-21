import { useEffect, useRef, useState } from "react";
import { wsUrl } from "../api/client";

interface RunStatus {
  running: boolean;
  success?: boolean | null;
  returncode?: number | null;
}

interface LogState {
  lines: string[];
  done: boolean;
  connecting: boolean;
  status: RunStatus | null;
}

/** Hard ceiling on retained log lines. A runaway script (an accidental
 * `yes`, a build in a loop) would otherwise grow the tab's memory until it
 * crashes. We keep the tail, which is where failures live. */
const MAX_LINES = 20_000;

/** Trimming the buffer down to exactly MAX_LINES on every line past the cap
 * would be O(n) per line - the very cost this module exists to avoid. We let
 * it overshoot to this slack watermark and trim in one batch instead, which
 * amortises to O(1) per line. */
const TRIM_WATERMARK = Math.floor(MAX_LINES * 1.5);

const TRUNCATION_NOTICE = "... earlier output trimmed to keep this page responsive ...";

/** Appends a batch of lines, enforcing the retention cap. */
function appendCapped(existing: string[], incoming: string[]): string[] {
  if (incoming.length === 0) return existing;
  const merged = existing.concat(incoming);
  if (merged.length <= MAX_LINES) return merged;
  // Keep the newest MAX_LINES and mark that the head was dropped. The notice
  // is deliberately not formatted like a stage header, so it can never be
  // mistaken for one by the stage-grouping logic in Runner.tsx.
  return [TRUNCATION_NOTICE, ...merged.slice(merged.length - MAX_LINES)];
}

/** Reconnect attempts after an unexpected drop (proxy idle timeout, wifi
 * blip, laptop sleep) before giving up and leaving the stream stalled
 * rather than wrongly reporting the run as finished. Backend resends the
 * full backlog on every (re)connect (see routers/scripts.py), so each
 * retry rebuilds an accurate, gap-free line list rather than resuming mid
 * stream. */
const MAX_RECONNECT_ATTEMPTS = 6;
const RECONNECT_BASE_DELAY_MS = 1000;
const RECONNECT_MAX_DELAY_MS = 10_000;

/** Subscribes to the live WebSocket log stream for a script run_id and
 * accumulates output lines as they arrive. The backend sends JSON frames:
 * {type:"log", line} while running, then {type:"done", status} once the
 * run finishes (or immediately if it had already finished before connect).
 *
 * Lines are buffered in a ref and flushed to React state once per animation
 * frame. Committing every frame individually meant one full array copy plus
 * one re-render of the (large) Runner page per line - O(n^2) work that made
 * the tab stutter badly on chatty builds. Batching collapses a burst of
 * hundreds of lines into a single render while looking identical to the
 * user. */
export function useRunLogStream(runId: string | null) {
  const [state, setState] = useState<LogState>({ lines: [], done: false, connecting: false, status: null });
  const wsRef = useRef<WebSocket | null>(null);
  const pendingRef = useRef<string[]>([]);
  const rafRef = useRef<number | null>(null);

  useEffect(() => {
    if (!runId) return;
    setState({ lines: [], done: false, connecting: true, status: null });
    pendingRef.current = [];
    let active = true;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;

    const cancelFlush = () => {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
    };

    function connect() {
      if (!active) return;
      const ws = new WebSocket(wsUrl(`/api/scripts/ws/runs/${runId}`));
      wsRef.current = ws;
      // Whether a real {type:"done"} frame arrived on *this* connection -
      // the only thing allowed to mark the run finished. Reset per attempt
      // so a reconnect doesn't inherit a stale answer from a prior socket.
      let receivedDone = false;

      const isCurrentSocket = () => active && wsRef.current === ws;

      /** Drains the buffer into state. Returns the batch so callers that are
       * already updating state can fold it into a single atomic update. */
      const takePending = () => {
        cancelFlush();
        const batch = pendingRef.current;
        pendingRef.current = [];
        return batch;
      };

      const scheduleFlush = () => {
        if (rafRef.current !== null) return;
        rafRef.current = requestAnimationFrame(() => {
          rafRef.current = null;
          if (!isCurrentSocket()) return;
          const batch = takePending();
          if (batch.length === 0) return;
          setState((s) => ({ ...s, lines: appendCapped(s.lines, batch) }));
        });
      };

      ws.onopen = () => {
        if (!isCurrentSocket()) return;
        attempt = 0;
        setState((s) => ({ ...s, connecting: false }));
      };
      ws.onmessage = (evt) => {
        if (!isCurrentSocket()) return;
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === "log") {
            pendingRef.current.push(msg.line as string);
            // A hidden tab gets no animation frames, so the buffer would grow
            // unbounded while the user is away. Bound it here too.
            if (pendingRef.current.length > TRIM_WATERMARK) {
              pendingRef.current.splice(0, pendingRef.current.length - MAX_LINES);
            }
            scheduleFlush();
          } else if (msg.type === "done") {
            receivedDone = true;
            // Fold any buffered lines into the same update, so the final lines
            // of a run can never be lost to a cancelled frame.
            const batch = takePending();
            setState((s) => ({
              ...s,
              lines: appendCapped(s.lines, batch),
              done: true,
              status: msg.status ?? null,
            }));
          }
        } catch {
          // ignore malformed frames
        }
      };
      ws.onerror = () => {
        if (!isCurrentSocket()) return;
        setState((s) => ({ ...s, connecting: false }));
      };
      ws.onclose = () => {
        if (!isCurrentSocket()) return;
        const batch = takePending();
        if (receivedDone) {
          // A clean, expected close following a real "done" frame.
          setState((s) => ({ ...s, lines: appendCapped(s.lines, batch), connecting: false }));
          return;
        }
        // Unexpected disconnect - the run is very likely still going
        // server-side. Marking this "done" would wrongly re-enable the Run
        // button and could let a user launch a second concurrent instance
        // of something that isn't safe to run twice. Try to resume the
        // stream instead; only a real "done" frame is allowed to finish it.
        if (attempt < MAX_RECONNECT_ATTEMPTS) {
          attempt += 1;
          const delay = Math.min(RECONNECT_BASE_DELAY_MS * 2 ** (attempt - 1), RECONNECT_MAX_DELAY_MS);
          setState((s) => ({ ...s, lines: appendCapped(s.lines, batch), connecting: true }));
          reconnectTimer = setTimeout(() => {
            reconnectTimer = null;
            // The backend resends the full backlog on reconnect - start the
            // visible log clean so it isn't duplicated on top of itself.
            setState((s) => ({ ...s, lines: [] }));
            connect();
          }, delay);
        } else {
          // Out of retries. Leave the run neither "done" nor actively
          // streaming - a manual refresh re-checks the real status via the
          // REST endpoint rather than this hook guessing at one.
          setState((s) => ({ ...s, lines: appendCapped(s.lines, batch), connecting: false }));
        }
      };
    }

    connect();

    return () => {
      active = false;
      cancelFlush();
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      pendingRef.current = [];
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, [runId]);

  return state;
}
