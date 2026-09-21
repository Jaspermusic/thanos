import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
  /** Changing this resets the boundary - the router passes the current
   * path, so navigating away from a page that crashed gives it a clean
   * slate instead of showing the error forever. */
  resetKey?: string;
}

interface State {
  error: Error | null;
  /** The resetKey the current error belongs to, so a change can be
   * detected during render rather than in a post-update effect. */
  errorKey?: string;
}

/**
 * Catches render-time exceptions so one broken page doesn't take the whole
 * app down.
 *
 * Without this, any unhandled error anywhere in the tree - a malformed API
 * response, an edge case in a calendar plugin, a null where an object was
 * expected - unmounts everything and leaves a blank white page with no
 * explanation and no way back except knowing to reload. For 40-50 people
 * relying on this daily, "the app is just white" is the worst possible
 * failure mode: it looks like a total outage and produces no useful bug
 * report. A contained error at least keeps the navigation working, shows
 * what went wrong, and offers a way out.
 */
export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    if (!state.error) return { errorKey: props.resetKey };
    // Navigated somewhere else since the crash - clear it during render so
    // the new page gets a clean slate without an extra render pass.
    if (state.errorKey !== props.resetKey) return { error: null, errorKey: props.resetKey };
    return null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // Nothing ships these to a server today, but the browser console is
    // where anyone debugging a report will look first, and React's own
    // message alone omits the component stack.
    console.error("Thanos UI error:", error, info.componentStack);
  }

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <div className="flex h-full items-center justify-center p-8">
        <div className="thanos-card max-w-lg space-y-4 p-6">
          <div>
            <h1 className="text-lg font-semibold text-thanos-text">This page hit an error</h1>
            <p className="mt-1 text-sm text-thanos-text-dim">
              The rest of Thanos is still running - use the sidebar to go somewhere else, or reload to start fresh.
              Nothing you had saved is affected.
            </p>
          </div>
          <pre className="max-h-40 overflow-auto rounded border border-thanos-border bg-thanos-panel p-3 text-xs text-thanos-red">
            {error.message || String(error)}
          </pre>
          <div className="flex gap-2">
            <button onClick={() => this.setState({ error: null })} className="thanos-btn thanos-btn-sm">
              Try again
            </button>
            <button onClick={() => window.location.reload()} className="thanos-btn thanos-btn-primary thanos-btn-sm">
              Reload Thanos
            </button>
          </div>
          <p className="text-[11px] text-thanos-text-dim">
            If it keeps happening, send this message to{" "}
            <a className="text-thanos-arc hover:underline" href="mailto:jasper.p@sabre.com">
              jasper.p@sabre.com
            </a>
            .
          </p>
        </div>
      </div>
    );
  }
}
