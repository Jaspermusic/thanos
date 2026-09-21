import { Navigate, Outlet } from "react-router-dom";
import { useIsOperator } from "../hooks/useIsOperator";
import { useAuthStore, hasRole } from "../store/authStore";
import type { Role } from "../types";

export default function ProtectedRoute({ minRole = "viewer" as Role }: { minRole?: Role }) {
  const { token, role } = useAuthStore();
  // Operator access can come from team memberships rather than the site
  // role, so it may still be resolving on a cold load - redirecting during
  // that window would bounce a legitimate editor straight back to /.
  const operator = useIsOperator();
  if (!token) return <Navigate to="/login" replace />;
  if (minRole === "operator") {
    if (operator.loading) return null;
    if (!operator.allowed) return <Navigate to="/" replace />;
    return <Outlet />;
  }
  if (!hasRole(role, minRole)) return <Navigate to="/" replace />;
  return <Outlet />;
}
