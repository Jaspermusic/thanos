import { lazy, Suspense } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Toaster } from "react-hot-toast";
import ErrorBoundary from "./components/ErrorBoundary";
import AppLayout from "./layout/AppLayout";
import ProtectedRoute from "./components/ProtectedRoute";
import Login from "./pages/Login";
import { useUiPreferencesStore } from "./store/uiPreferencesStore";
import { useDeploymentConfig, type Feature } from "./hooks/useDeploymentConfig";

// Every other page is code-split into its own lazily-loaded chunk instead
// of being bundled into the initial download. Login (needed before anyone
// is even authenticated) and the always-present layout/shell stay eager -
// everything behind it, especially the calendar's ~500KB FullCalendar
// dependency, only downloads once a signed-in user actually navigates
// there. This meaningfully shrinks the first-paint bundle for the common
// case of opening the app straight to Dashboard or Calendar, not both.
const Audit = lazy(() => import("./pages/Audit"));
const Admin = lazy(() => import("./pages/Admin"));
const CalendarConfig = lazy(() => import("./pages/CalendarConfig"));
const CalendarPage = lazy(() => import("./pages/CalendarPage"));
const Dashboard = lazy(() => import("./pages/Dashboard"));
const Freezes = lazy(() => import("./pages/Freezes"));
const Notes = lazy(() => import("./pages/Notes"));
const Recurring = lazy(() => import("./pages/Recurring"));
const Runner = lazy(() => import("./pages/Runner"));
const Settings = lazy(() => import("./pages/Settings"));
const TodoList = lazy(() => import("./pages/TodoList"));
const Users = lazy(() => import("./pages/Users"));

function RouteFallback() {
  return (
    <div className="flex h-64 items-center justify-center text-sm text-thanos-text-dim">
      Loading…
    </div>
  );
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // Refetch on focus so that if an admin changes something (team edit
      // access, environment tags, etc.) while you had another tab focused,
      // switching back to Thanos picks it up immediately rather than
      // leaving stale permissions/data displayed indefinitely.
      refetchOnWindowFocus: true,
      retry: 1,
      staleTime: 15_000,
    },
  },
});

/** The "/" route: renders the Dashboard directly, unless the user picked a
 * different default landing page in Settings > Calendar, in which case it
 * redirects there instead. Kept as a tiny wrapper (rather than baking this
 * into Dashboard) so Dashboard itself stays a normal, landing-page-agnostic
 * route that's still reachable at "/" for anyone who wants it back. */
function HomeRedirect() {
  const landingPage = useUiPreferencesStore((s) => s.landingPage);
  if (landingPage !== "/") return <Navigate to={landingPage} replace />;
  return <Dashboard />;
}

/** Renders children only when `feature` is enabled; otherwise redirects to
 * the dashboard. While the config is still loading, renders nothing (the
 * Suspense fallback from the parent will show) to avoid a false redirect
 * in server mode where the feature IS enabled but we don't know yet. */
function FeatureGate({ feature, children }: { feature: Feature; children: React.ReactNode }) {
  const { data, isLoading } = useDeploymentConfig();
  if (isLoading) return <RouteFallback />;
  const enabled = data?.features.includes(feature) ?? false;
  if (!enabled) return <Navigate to="/" replace />;
  return <>{children}</>;
}

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <Toaster
        position="top-right"
        toastOptions={{
          style: {
            background: "var(--color-thanos-panel-light)",
            color: "var(--color-thanos-text)",
            border: "1px solid var(--color-thanos-border)",
            fontFamily: "var(--font-mono)",
            fontSize: "0.82rem",
          },
        }}
      />
      <BrowserRouter>
        {/* Outermost net: catches anything thrown outside the authenticated
            layout too (the login screen, a failed lazy-route import), so
            there is no path through the app that can end in a blank page. */}
        <ErrorBoundary>
          <Suspense fallback={<RouteFallback />}>
            <Routes>
              <Route path="/login" element={<Login />} />

              <Route element={<ProtectedRoute minRole="viewer" />}>
                <Route element={<AppLayout />}>
                  <Route path="/" element={<HomeRedirect />} />
                  <Route path="/dashboard" element={<Dashboard />} />
                  <Route path="/calendar" element={<CalendarPage />} />
                  <Route path="/freezes" element={<FeatureGate feature="freezes"><Freezes /></FeatureGate>} />
                  <Route path="/recurring" element={<FeatureGate feature="release_trains"><Recurring /></FeatureGate>} />
                  <Route path="/runner" element={<FeatureGate feature="runner"><Runner /></FeatureGate>} />
                  {/* Backward compat: old bookmarks / stored landing page.
                      Scripts (the built-in registry) was decommissioned in
                      favour of Runner, which is strictly more capable. */}
                  <Route path="/repo-scripts" element={<Navigate to="/runner" replace />} />
                  <Route path="/scripts" element={<Navigate to="/runner" replace />} />
                  <Route path="/todo" element={<FeatureGate feature="todo"><TodoList /></FeatureGate>} />
                  <Route path="/notes" element={<FeatureGate feature="notes"><Notes /></FeatureGate>} />
                  <Route path="/settings" element={<Settings />} />
                </Route>
              </Route>

              <Route element={<ProtectedRoute minRole="operator" />}>
                <Route element={<AppLayout />}>
                  <Route path="/calendar/config" element={<CalendarConfig />} />
                  <Route path="/audit" element={<FeatureGate feature="audit_log"><Audit /></FeatureGate>} />
                </Route>
              </Route>

              <Route element={<ProtectedRoute minRole="admin" />}>
                <Route element={<AppLayout />}>
                  <Route path="/users" element={<FeatureGate feature="user_management"><Users /></FeatureGate>} />
                  <Route path="/admin" element={<Admin />} />
                </Route>
              </Route>

              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </Suspense>
        </ErrorBoundary>
      </BrowserRouter>
    </QueryClientProvider>
  );
}

export default App;
