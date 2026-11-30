import { useState } from "react";
import { Lock, Orbit } from "lucide-react";
import { api } from "../api/client";

interface LoginGateProps {
  onAuthenticated: () => void;
}

export function LoginGate({ onAuthenticated }: LoginGateProps) {
  const [passcode, setPasscode] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!passcode.trim()) return;
    setSubmitting(true);
    setError("");
    try {
      await api.login(passcode.trim());
      onAuthenticated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "验证失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 flex items-center justify-center bg-[#02040a] px-4">
      <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_30%_25%,rgba(56,189,248,0.16),transparent_45%),radial-gradient(circle_at_75%_75%,rgba(99,102,241,0.16),transparent_45%)]" />

      <form
        onSubmit={handleSubmit}
        className="relative w-full max-w-sm cosmic-glass rounded-3xl p-8 text-center"
      >
        <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl bg-gradient-to-tr from-sky-500 to-indigo-500 shadow-[0_0_28px_rgba(56,189,248,0.45)]">
          <Orbit className="h-6 w-6 text-white" />
        </div>
        <h1 className="mt-4 text-xl font-semibold tracking-wide text-white">NEWS PLANETS</h1>
        <p className="mt-1.5 text-xs text-slate-400">私人资讯星系 · 请输入访问口令</p>

        <div className="mt-6 relative">
          <Lock className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-500" />
          <input
            type="password"
            autoFocus
            value={passcode}
            onChange={(e) => setPasscode(e.target.value)}
            placeholder="输入访问口令"
            className="w-full rounded-xl bg-white/5 border border-white/12 pl-10 pr-4 py-2.5 text-sm text-white placeholder:text-slate-500 outline-none focus:border-sky-400/60 transition"
          />
        </div>

        {error && <p className="mt-2.5 text-xs text-rose-400">{error}</p>}

        <button
          type="submit"
          disabled={submitting}
          className="mt-5 w-full rounded-xl bg-gradient-to-r from-sky-500 to-indigo-500 py-2.5 text-sm font-medium text-white shadow-[0_8px_24px_rgba(56,189,248,0.3)] hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
        >
          {submitting ? "正在进入星系…" : "进入星系"}
        </button>
      </form>
    </div>
  );
}
