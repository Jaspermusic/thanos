import { useState } from "react";
import { useNavigate } from "react-router-dom";
import toast from "react-hot-toast";
import { login } from "../api/hooks";
import { useAuthStore } from "../store/authStore";

export default function Login() {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const setSession = useAuthStore((s) => s.setSession);
  const navigate = useNavigate();

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    try {
      const res = await login(username, password);
      setSession(res.access_token, res.username, res.role);
      navigate("/");
    } catch {
      toast.error("Invalid username or password");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="flex h-screen w-full items-center justify-center bg-thanos-bg">
      <div
        className="pointer-events-none absolute inset-0 opacity-25"
        style={{
          background:
            "radial-gradient(circle at 50% 30%, rgba(107,140,175,0.10), transparent 55%)",
        }}
      />
      <form onSubmit={onSubmit} className="thanos-card relative z-10 w-full max-w-sm p-8 shadow-2xl">
        <div className="mb-8 flex flex-col items-center gap-3">
          <div className="text-center">
            <h1 className="text-xl font-semibold tracking-wide text-thanos-text">THANOS</h1>
            <p className="text-xs uppercase tracking-widest text-thanos-text-dim">
              Release Operations Console
            </p>
          </div>
        </div>

        <label className="mb-1 block text-xs font-medium text-thanos-text-dim">Username</label>
        <input
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          className="mb-4 w-full rounded-md border border-thanos-border bg-thanos-panel-light px-3 py-2 text-sm text-thanos-text outline-none focus:border-thanos-arc"
          autoFocus
        />
        <label className="mb-1 block text-xs font-medium text-thanos-text-dim">Password</label>
        <input
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          className="mb-6 w-full rounded-md border border-thanos-border bg-thanos-panel-light px-3 py-2 text-sm text-thanos-text outline-none focus:border-thanos-arc"
        />

        <button
          type="submit"
          disabled={loading}
          className="w-full rounded-md bg-thanos-arc py-2 text-sm font-semibold text-[#181a1e] transition hover:bg-thanos-arc/90 disabled:opacity-50"
        >
          {loading ? "Authenticating…" : "Engage"}
        </button>
      </form>
    </div>
  );
}
