import { useEffect, useState } from "react";
import { ArrowUpRight, Flame, Search, X } from "lucide-react";
import { api } from "../api/client";
import type { NewsItem } from "../types";
import { handleExternalLinkClick, resolveExternalHref } from "../utils/externalUrl";

interface SearchModalProps {
  open: boolean;
  onClose: () => void;
}

export function SearchModal({ open, onClose }: SearchModalProps) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<NewsItem[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!open) return;
    const trimmed = query.trim();
    if (!trimmed) {
      setResults([]);
      return;
    }
    const timer = setTimeout(async () => {
      setLoading(true);
      try {
        const data = await api.searchNews(trimmed);
        setResults(data);
      } catch {
        setResults([]);
      } finally {
        setLoading(false);
      }
    }, 220);

    return () => clearTimeout(timer);
  }, [query, open]);

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/65 backdrop-blur-sm pt-[12vh] px-4"
      onClick={onClose}
    >
      <div
        className="w-full max-w-2xl cosmic-glass rounded-3xl overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-3 px-5 py-4 border-b border-white/10">
          <Search className="h-4 w-4 text-sky-400 shrink-0" />
          <input
            autoFocus
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索全星系历史与今日热点，例如 AI、开源、Agent、Rust..."
            className="flex-1 bg-transparent text-sm text-white placeholder:text-slate-500 outline-none"
          />
          <button
            type="button"
            onClick={onClose}
            className="rounded-full p-1 text-slate-400 hover:bg-white/10 hover:text-white cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="max-h-[58vh] overflow-y-auto p-3 space-y-2 custom-scrollbar">
          {loading ? (
            <div className="py-10 text-center text-xs text-slate-400">正在星系中检索…</div>
          ) : !query.trim() ? (
            <div className="py-10 text-center text-xs text-slate-500">
              输入关键词即可跨 5 颗星球和所有历史日期检索热点
            </div>
          ) : results.length === 0 ? (
            <div className="py-10 text-center text-xs text-slate-400">
              未找到与「{query}」相关的热点
            </div>
          ) : (
            results.map((item) => (
              <a
                key={item.id}
                href={resolveExternalHref(item.url, item.title_zh)}
                target="_blank"
                rel="noopener noreferrer"
                onClick={(e) => handleExternalLinkClick(e, item.url, item.title_zh)}
                className="group block rounded-2xl bg-white/[0.03] hover:bg-white/[0.08] border border-white/6 hover:border-sky-400/30 p-3.5 transition"
              >
                <div className="flex items-center justify-between gap-2 text-[11px] text-slate-400">
                  <div className="flex items-center gap-2">
                    <span className="rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-300">
                      {item.planet_name}
                    </span>
                    <span>{item.source_name}</span>
                    <span className="font-mono text-slate-500">{item.digest_date}</span>
                  </div>
                  <span className="inline-flex items-center gap-1 font-mono text-amber-300">
                    <Flame className="h-3 w-3" />
                    {item.hot_score}
                  </span>
                </div>
                <div className="mt-1.5 flex items-start justify-between gap-2 text-sm font-medium text-slate-100 group-hover:text-sky-200">
                  <span>{item.title_zh}</span>
                  <ArrowUpRight className="h-4 w-4 shrink-0 text-slate-500 group-hover:text-sky-300" />
                </div>
                {item.summary_zh && (
                  <p className="mt-1 text-xs text-slate-400 line-clamp-2">{item.summary_zh}</p>
                )}
              </a>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
