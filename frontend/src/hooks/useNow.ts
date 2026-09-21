import { useEffect, useState } from "react";

/**
 * One shared interval per tick period, however many components subscribe.
 *
 * These hooks are used from list rows (every team, every user, every
 * runner entry), so a naive `setInterval` per component would put dozens
 * of timers on the page all firing for the same reason. Subscribers are
 * pooled by period and the timer is torn down when the last one leaves,
 * so nothing keeps ticking behind an unmounted page.
 */
const tickers = new Map<number, { id: number; subscribers: Set<(now: number) => void> }>();

function subscribe(period: number, notify: (now: number) => void): () => void {
  let ticker = tickers.get(period);
  if (!ticker) {
    const subscribers = new Set<(now: number) => void>();
    const id = window.setInterval(() => {
      const now = Date.now();
      // Copy first: a subscriber that unsubscribes in response to the tick
      // would otherwise mutate the Set we are iterating.
      for (const fn of [...subscribers]) fn(now);
    }, period);
    ticker = { id, subscribers };
    tickers.set(period, ticker);
  }
  ticker.subscribers.add(notify);

  return () => {
    const current = tickers.get(period);
    if (!current) return;
    current.subscribers.delete(notify);
    if (current.subscribers.size === 0) {
      window.clearInterval(current.id);
      tickers.delete(period);
    }
  };
}

/** A wall-clock value that actually advances.
 *
 * Reading `Date.now()` directly during render looks like it works, but it
 * has two failure modes that both show up on the long-lived tabs this app
 * is designed for (a dashboard left open all day):
 *
 *  - Nothing re-renders on its own, so "3m ago" stays "3m ago" for hours
 *    and an in-progress freeze window is still listed as "upcoming".
 *  - It returns a different value on every render, so any `useMemo` that
 *    closes over it has a dependency that never compares equal and the
 *    memoisation silently does nothing.
 *
 * Returning state that a shared interval updates fixes both: the value is
 * stable between ticks (so it is a sound `useMemo` dependency) and it
 * refreshes without the user touching anything.
 *
 * @param intervalMs How often to tick. Default 30s - fine for "Xm ago"
 *   style labels, and cheap enough to leave running.
 */
export function useNow(intervalMs = 30_000): number {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    // Guard against 0/NaN, which would otherwise spin the event loop as
    // fast as the browser will schedule it.
    const period = Number.isFinite(intervalMs) && intervalMs > 0 ? intervalMs : 30_000;
    // Re-read on (re)subscribe so a component mounting between ticks does
    // not display a value captured when the module first loaded.
    setNow(Date.now());
    return subscribe(period, setNow);
  }, [intervalMs]);

  return now;
}
