import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowUpRight,
  CheckCircle2,
  FileText,
  Flame,
  FolderArchive,
  PlayCircle,
  RefreshCw,
  Sparkles,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type { CookieAlert, NewsDetail, NewsItem, Planet } from "../types";
import { MarkdownView } from "./MarkdownView";
import { handleExternalLinkClick, resolveExternalHref } from "../utils/externalUrl";

interface PlanetNewsFeedProps {
  open: boolean;
  activePlanet: Planet | null;
  items: NewsItem[];
  loading: boolean;
  refreshing?: boolean;
  activeDate: string;
  cookieAlerts?: CookieAlert[];
  onClose: () => void;
  onRefresh: () => void;
  onMarkRead?: (itemId: number) => void;
}

const DETAIL_CACHE_MAX = 100;
const COOKIE_ALERT_DISMISS_STORAGE_KEY = "news_planets_dismissed_cookie_alerts_sig";
const detailCache = new Map<number, NewsDetail>();

function readDismissedCookieAlertSig(): string {
  try {
    return window.localStorage.getItem(COOKIE_ALERT_DISMISS_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

function writeDismissedCookieAlertSig(sig: string): void {
  try {
    window.localStorage.setItem(COOKIE_ALERT_DISMISS_STORAGE_KEY, sig);
  } catch {
    // Ignore storage failures in private browsing or restricted environments
  }
}

function getCachedDetail(id: number): NewsDetail | undefined {
  const entry = detailCache.get(id);
  if (!entry) return undefined;
  detailCache.delete(id);
  detailCache.set(id, entry);
  return entry;
}

function setCachedDetail(id: number, detail: NewsDetail): void {
  if (detailCache.has(id)) {
    detailCache.delete(id);
  } else if (detailCache.size >= DETAIL_CACHE_MAX) {
    const oldestKey = detailCache.keys().next().value;
    if (oldestKey !== undefined) {
      detailCache.delete(oldestKey);
    }
  }
  detailCache.set(id, detail);
}

export function PlanetNewsFeed({
  open,
  activePlanet,
  items,
  loading,
  refreshing = false,
  activeDate,
  cookieAlerts = [],
  onClose,
  onRefresh,
  onMarkRead,
}: PlanetNewsFeedProps) {
  const [selectedItem, setSelectedItem] = useState<NewsItem | null>(null);
  const [detail, setDetail] = useState<NewsDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [selectedSource, setSelectedSource] = useState<string | null>(null);
  const [localReadIds, setLocalReadIds] = useState<Set<number>>(() => new Set());
  const [dismissedCookieAlertSig, setDismissedCookieAlertSig] = useState<string>(() =>
    readDismissedCookieAlertSig()
  );
  const detailReqIdRef = useRef(0);

  // Reset detail view and source filter whenever planet or date changes or panel closes
  useEffect(() => {
    detailReqIdRef.current += 1;
    setSelectedItem(null);
    setDetail(null);
    setDetailError("");
    setLoadingDetail(false);
    setSelectedSource(null);
  }, [activePlanet?.slug, activeDate, open]);

  // Silent prefetching: first 4 items with has_detail_md not yet in cache (concurrency 2)
  useEffect(() => {
    if (!open || selectedItem || items.length === 0) return;

    const targets = items
      .filter((item) => item.has_detail_md && !detailCache.has(item.id))
      .slice(0, 4);

    if (targets.length === 0) return;

    let cancelled = false;
    let cursor = 0;

    const worker = async () => {
      while (!cancelled) {
        const idx = cursor++;
        if (idx >= targets.length) return;
        const item = targets[idx];
        if (detailCache.has(item.id)) continue;
        try {
          const res = await api.getNewsDetail(item.id, false);
          if (!cancelled) {
            setCachedDetail(res.id, res);
          }
        } catch {
          // Silent prefetch failure is non-fatal
        }
      }
    };

    const workers = Array.from(
      { length: Math.min(2, targets.length) },
      () => worker()
    );
    void Promise.all(workers);

    return () => {
      cancelled = true;
    };
  }, [open, selectedItem, items, activePlanet?.slug, activeDate]);

  // Auto-poll when video is still downloading in the background
  useEffect(() => {
    if (
      !open ||
      !selectedItem ||
      !detail ||
      detail.content_type !== "video" ||
      detail.video_url ||
      detail.video_status !== "downloading"
    ) {
      return;
    }

    const itemId = selectedItem.id;
    let cancelled = false;
    let pollCount = 0;
    const maxPolls = 45;

    const timer = window.setInterval(async () => {
      if (cancelled) return;
      pollCount += 1;
      if (pollCount > maxPolls) {
        window.clearInterval(timer);
        return;
      }
      try {
        const res = await api.getNewsDetail(itemId, false);
        if (cancelled) return;
        setCachedDetail(res.id, res);
        if (res.video_url || res.video_status !== "downloading") {
          setDetail(res);
          window.clearInterval(timer);
        }
      } catch {
        // Ignore transient poll errors
      }
    }, 4000);

    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [open, selectedItem, detail?.content_type, detail?.video_url, detail?.video_status]);

  // Reset local read fallback set when planet or date changes
  useEffect(() => {
    setLocalReadIds(new Set());
  }, [activePlanet?.slug, activeDate]);

  const { sourceOptions, sourceCounts } = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of items) {
      counts.set(item.source_name, (counts.get(item.source_name) ?? 0) + 1);
    }
    const base = activePlanet?.source_names ?? [];
    const seen = new Set<string>(base);
    const options = [...base];
    for (const item of items) {
      if (item.source_name && !seen.has(item.source_name)) {
        seen.add(item.source_name);
        options.push(item.source_name);
      }
    }
    return { sourceOptions: options, sourceCounts: counts };
  }, [activePlanet?.source_names, items]);

  const displayedItems = useMemo(() => {
    const filtered = selectedSource
      ? items.filter((item) => item.source_name === selectedSource)
      : items;
    const unread: NewsItem[] = [];
    const read: NewsItem[] = [];
    for (const item of filtered) {
      if (item.is_read || localReadIds.has(item.id)) {
        read.push(item);
      } else {
        unread.push(item);
      }
    }
    return [...unread, ...read];
  }, [items, selectedSource, localReadIds]);

  const cookieAlertsSignature = useMemo(() => {
    if (cookieAlerts.length === 0) return "";
    return cookieAlerts
      .map((alert) =>
        [
          alert.platform ?? "",
          alert.reason ?? "",
          alert.updated_at ?? "",
          alert.source_name ?? "",
          alert.message ?? "",
        ].join(":")
      )
      .sort()
      .join("|");
  }, [cookieAlerts]);

  const handleDismissCookieAlerts = () => {
    setDismissedCookieAlertSig(cookieAlertsSignature);
    writeDismissedCookieAlertSig(cookieAlertsSignature);
  };

  const showCookieAlerts =
    activePlanet?.slug === "subscriptions" &&
    !selectedItem &&
    cookieAlerts.length > 0 &&
    cookieAlertsSignature !== dismissedCookieAlertSig;

  const openDetail = async (item: NewsItem, regenerate = false) => {
    setLocalReadIds((prev) => {
      if (prev.has(item.id)) return prev;
      const next = new Set(prev);
      next.add(item.id);
      return next;
    });
    onMarkRead?.(item.id);

    const reqId = ++detailReqIdRef.current;
    setSelectedItem(item);
    setDetailError("");

    if (!regenerate) {
      const cached = getCachedDetail(item.id);
      if (cached) {
        setDetail(cached);
        setLoadingDetail(false);
        return;
      }
    }

    setDetail(null);
    setLoadingDetail(true);

    try {
      const res = await api.getNewsDetail(item.id, regenerate);
      setCachedDetail(res.id, res);
      if (detailReqIdRef.current === reqId) {
        setDetail(res);
      }
    } catch (err) {
      if (detailReqIdRef.current === reqId) {
        setDetailError(err instanceof Error ? err.message : "生成详细总结失败");
      }
    } finally {
      if (detailReqIdRef.current === reqId) {
        setLoadingDetail(false);
      }
    }
  };

  if (!open || !activePlanet) return null;

  return (
    <section
      aria-label={`${activePlanet.name} 今日热点`}
      className="pointer-events-none fixed inset-x-1.5 top-[56px] bottom-[72px] sm:inset-x-0 sm:top-[calc(96*var(--u))] sm:bottom-[88px] z-20 flex items-start justify-center sm:px-6 pt-1 sm:pt-2"
    >
      <div className="pointer-events-auto glass-news-card w-full max-w-[990px] h-full max-h-none sm:h-auto sm:max-h-[min(70vh,700px)] flex flex-col rounded-2xl sm:rounded-3xl overflow-hidden">
        {/* Compact frosted header */}
        <div className="flex items-start justify-between gap-4 px-4 sm:px-6 py-3.5 sm:py-4 border-b border-white/12">
          {selectedItem ? (
            <div className="min-w-0 flex items-center gap-3">
              <button
                type="button"
                onClick={() => {
                  detailReqIdRef.current += 1;
                  setSelectedItem(null);
                  setDetail(null);
                  setDetailError("");
                  setLoadingDetail(false);
                }}
                className="inline-flex items-center gap-1.5 rounded-full bg-white/10 hover:bg-white/18 px-3 py-1.5 text-xs font-medium text-white transition cursor-pointer shrink-0"
              >
                <ArrowLeft className="h-3.5 w-3.5" />
                <span>返回列表</span>
              </button>
              <div className="min-w-0">
                <div className="flex items-center gap-2 text-xs text-slate-300">
                  <span className="font-medium text-[#a6eef7]">{selectedItem.source_name}</span>
                  <span className="text-slate-500">·</span>
                  <span className="font-mono text-slate-400">{selectedItem.digest_date}</span>
                  {detail?.cached && (
                    <span className="rounded-full bg-emerald-400/15 px-2 py-0.5 text-[10px] text-emerald-200">
                      已归档缓存
                    </span>
                  )}
                </div>
              </div>
            </div>
          ) : (
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2.5">
                <h2 className="font-planet-serif text-xl sm:text-2xl tracking-wider text-white leading-none">
                  {activePlanet.name}
                </h2>
                <span className="h-[2px] w-6 rounded-full bg-[#79dce8]" />
                <span className="rounded-full bg-white/10 px-2.5 py-0.5 text-[11px] font-mono text-[#a6eef7]">
                  {activeDate}
                </span>
                <span className="text-xs text-slate-300/80">
                  {selectedSource
                    ? `已筛选「${selectedSource}」共 ${displayedItems.length} 条 / 全部 ${items.length} 条`
                    : `共 ${items.length} 条热点 · 点击任意新闻展开详细中文总结`}
                </span>
              </div>
              <div className="mt-2 flex flex-nowrap overflow-x-auto no-scrollbar sm:flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setSelectedSource(null)}
                  className={`shrink-0 rounded-full border px-2.5 py-0.5 text-[10px] transition cursor-pointer ${
                    selectedSource === null
                      ? "border-[#79dce8]/60 bg-[#79dce8]/20 text-[#a6eef7]"
                      : "border-white/10 bg-white/[0.04] text-slate-300 hover:bg-white/[0.09] hover:text-white"
                  }`}
                >
                  全部 ({items.length})
                </button>
                {sourceOptions.map((src) => {
                  const count = sourceCounts.get(src) ?? 0;
                  const isSelected = selectedSource === src;
                  return (
                    <button
                      key={src}
                      type="button"
                      onClick={() => setSelectedSource((prev) => (prev === src ? null : src))}
                      className={`shrink-0 rounded-full border px-2.5 py-0.5 text-[10px] transition cursor-pointer ${
                        isSelected
                          ? "border-[#79dce8]/60 bg-[#79dce8]/20 text-[#a6eef7]"
                          : count === 0
                            ? "border-white/10 bg-white/[0.03] text-slate-400/65 hover:bg-white/[0.08] hover:text-slate-200"
                            : "border-white/10 bg-white/[0.04] text-slate-300 hover:bg-white/[0.09] hover:text-white"
                      }`}
                    >
                      {src} ({count})
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          <div className="flex items-center gap-2 shrink-0">
            {selectedItem ? (
              <button
                type="button"
                disabled={loadingDetail}
                onClick={() => openDetail(selectedItem, true)}
                className="inline-flex items-center gap-1.5 rounded-full bg-white/8 hover:bg-white/16 px-3 py-1.5 text-xs text-slate-200 transition cursor-pointer disabled:opacity-50"
                title="重新抓取原文并生成详细中文 Markdown 总结"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${loadingDetail ? "animate-spin" : ""}`} />
                <span className="hidden sm:inline">重新总结</span>
              </button>
            ) : (
              <button
                type="button"
                disabled={Boolean(refreshing)}
                onClick={onRefresh}
                className="inline-flex items-center gap-1.5 rounded-full bg-white/8 hover:bg-white/16 px-3 py-1.5 text-xs text-slate-200 transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                title="采集当前类目最新内容"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} />
                <span className="hidden sm:inline">{refreshing ? "采集中…" : "采集更新"}</span>
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-white/8 text-slate-300 hover:bg-white/16 hover:text-white transition cursor-pointer"
              title="收起热点框 (Esc)"
              aria-label="收起热点框"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Body: either Detailed Markdown Reader OR News List */}
        {showCookieAlerts && (
            <div className="mx-4 sm:mx-5 mt-3 shrink-0 rounded-2xl border border-amber-400/25 bg-amber-500/12 px-4 py-3 text-amber-100 backdrop-blur-md">
              <div className="flex items-start gap-2.5">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" />
                <div className="min-w-0 flex-1 space-y-1.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-amber-200">
                      部分订阅平台登录凭证需要更新
                    </span>
                    <span className="text-[11px] text-amber-200/80">
                      请重新导出 Cookie 文件后点击「采集更新」
                    </span>
                  </div>
                  <div className="space-y-1">
                    {cookieAlerts.map((alert, idx) => (
                      <div
                        key={`${alert.platform}-${alert.source_name}-${idx}`}
                        className="text-xs leading-relaxed text-amber-100/90"
                      >
                        <span className="font-medium text-amber-200">
                          {alert.platform_label}
                        </span>
                        <span className="mx-1.5 text-amber-300/60">·</span>
                        <span>{alert.message}</span>
                        {alert.cookie_path && (
                          <div
                            className="mt-0.5 truncate font-mono text-[11px] text-amber-200/75"
                            title={alert.cookie_path}
                          >
                            Cookie 路径：{alert.cookie_path}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={handleDismissCookieAlerts}
                  aria-label="关闭登录凭证提醒"
                  title="关闭提醒"
                  className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-amber-200/80 hover:bg-amber-400/20 hover:text-amber-100 transition cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          )}

        {selectedItem ? (
          <div className="flex-1 overflow-y-auto overscroll-contain px-4 sm:px-7 py-4 sm:py-5 custom-scrollbar">
            {loadingDetail && !detail ? (
              <div>
                <div className="mb-4 flex items-center gap-2.5 rounded-xl border border-[#79dce8]/25 bg-[#79dce8]/10 px-3.5 py-2.5 text-xs text-[#a6eef7]">
                  <div className="h-3.5 w-3.5 shrink-0 rounded-full border-2 border-[#79dce8]/30 border-t-[#79dce8] animate-spin" />
                  <span>
                    {selectedItem.content_type === "video"
                      ? "正在获取视频总结…"
                      : "正在生成详细中文总结…"}
                  </span>
                </div>

                <h1 className="text-lg sm:text-xl font-semibold text-white leading-snug">
                  {selectedItem.title_zh}
                </h1>

                {selectedItem.summary_zh && (
                  <p className="mt-3 text-xs sm:text-sm text-slate-200/90 leading-relaxed">
                    {selectedItem.summary_zh}
                  </p>
                )}

                {selectedItem.tags.length > 0 && (
                  <div className="mt-3.5 flex flex-wrap gap-1.5">
                    {selectedItem.tags.map((tag) => (
                      <span
                        key={tag}
                        className="rounded-md bg-white/8 px-2 py-0.5 text-[11px] text-slate-200/90"
                      >
                        {tag}
                      </span>
                    ))}
                  </div>
                )}

                <div className="mt-5 pt-4 border-t border-white/12 flex flex-wrap items-center justify-end gap-3">
                  <a
                    href={resolveExternalHref(selectedItem.url, selectedItem.title_zh)}
                    target="_blank"
                    rel="noopener noreferrer"
                    onClick={(e) =>
                      handleExternalLinkClick(e, selectedItem.url, selectedItem.title_zh)
                    }
                    className="inline-flex items-center gap-1.5 rounded-full bg-white px-4 py-2 text-xs font-semibold text-[#071227] shadow-[0_0_20px_rgba(255,255,255,0.3)] hover:brightness-105 transition shrink-0"
                  >
                    <span>在新窗口阅读原文</span>
                    <ArrowUpRight className="h-3.5 w-3.5" />
                  </a>
                </div>
              </div>
            ) : detailError ? (
              <div className="py-10 text-center">
                <p className="text-sm text-rose-300">{detailError}</p>
                <div className="mt-4 flex items-center justify-center gap-3">
                  <button
                    type="button"
                    onClick={() => openDetail(selectedItem, true)}
                    className="rounded-full bg-white/12 hover:bg-white/20 px-4 py-2 text-xs text-white transition cursor-pointer"
                  >
                    重试生成
                  </button>
                  <a
                    href={resolveExternalHref(selectedItem.url, selectedItem.title_zh)}
                    target="_blank"
                    rel="noopener noreferrer"
                    onClick={(e) =>
                      handleExternalLinkClick(e, selectedItem.url, selectedItem.title_zh)
                    }
                    className="inline-flex items-center gap-1 rounded-full bg-white px-4 py-2 text-xs font-semibold text-[#071227]"
                  >
                    <span>直接阅读原文</span>
                    <ArrowUpRight className="h-3.5 w-3.5" />
                  </a>
                </div>
              </div>
            ) : detail ? (
              <div>
                {detail.content_type === "video" && detail.video_url && (
                  <div className="mb-5 overflow-hidden rounded-2xl border border-white/15 bg-black/50 shadow-lg">
                    <video
                      controls
                      playsInline
                      preload="metadata"
                      src={detail.video_url}
                      className="w-full max-h-[420px] bg-black"
                    />
                  </div>
                )}

                {detail.content_type === "video" &&
                  !detail.video_url &&
                  detail.video_status === "downloading" && (
                    <div className="mb-4 flex items-center gap-2.5 rounded-xl border border-amber-400/25 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-200">
                      <div className="h-3.5 w-3.5 shrink-0 rounded-full border-2 border-amber-300/30 border-t-amber-300 animate-spin" />
                      <span>
                        视频正在后台缓存中，可先阅读下方文字总结，就绪后自动加载播放器…
                      </span>
                    </div>
                  )}

                <MarkdownView content={detail.detail_md} />

                {/* Bottom archive path & external original link bar */}
                <div className="mt-6 pt-4 border-t border-white/12 flex flex-wrap items-center justify-between gap-3">
                  {detail.md_path && (
                    <div
                      className="inline-flex items-center gap-1.5 text-[11px] font-mono text-slate-400 truncate max-w-full sm:max-w-[68%]"
                      title={detail.md_path}
                    >
                      <FolderArchive className="h-3.5 w-3.5 text-[#79dce8] shrink-0" />
                      <span className="truncate">已保存：{detail.md_path}</span>
                    </div>
                  )}

                  <a
                    href={resolveExternalHref(detail.url, detail.title_zh)}
                    target="_blank"
                    rel="noopener noreferrer"
                    onClick={(e) =>
                      handleExternalLinkClick(e, detail.url, detail.title_zh)
                    }
                    className="inline-flex items-center gap-1.5 rounded-full bg-white px-4 py-2 text-xs font-semibold text-[#071227] shadow-[0_0_20px_rgba(255,255,255,0.3)] hover:brightness-105 transition shrink-0"
                  >
                    <span>在新窗口阅读原文</span>
                    <ArrowUpRight className="h-3.5 w-3.5" />
                  </a>
                </div>
              </div>
            ) : null}
          </div>
        ) : (
          <div className="flex-1 overflow-y-auto overscroll-contain px-3.5 sm:px-5 py-3 sm:py-3.5 space-y-2.5 custom-scrollbar">
            {loading ? (
              [1, 2, 3].map((i) => (
                <div
                  key={i}
                  className="h-24 rounded-2xl bg-white/[0.06] border border-white/10 animate-pulse"
                />
              ))
            ) : items.length === 0 ? (
              <div className="py-10 text-center px-4">
                <p className="text-sm text-slate-200">
                  {activePlanet.name} 在 {activeDate} 暂无热点数据。
                </p>
                <p className="mt-1 text-xs text-slate-300/75">
                  点击下方按钮立即采集当前类目热点并运行本地 agy AI 精选。
                </p>
                <button
                  type="button"
                  disabled={Boolean(refreshing)}
                  onClick={onRefresh}
                  className="mt-4 rounded-full bg-white px-5 py-2 text-xs font-semibold text-[#071227] shadow-[0_0_24px_rgba(255,255,255,0.4)] hover:brightness-105 transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  {refreshing ? "正在采集…" : "立即采集当前类目"}
                </button>
              </div>
            ) : selectedSource !== null && displayedItems.length === 0 ? (
              <div className="py-10 text-center px-4">
                <p className="text-sm text-slate-200">
                  来源「{selectedSource}」在 {activeDate} 暂无热点。
                </p>
                <button
                  type="button"
                  onClick={() => setSelectedSource(null)}
                  className="mt-4 rounded-full bg-white/12 hover:bg-white/20 px-4 py-2 text-xs font-medium text-white transition cursor-pointer"
                >
                  查看全部来源
                </button>
              </div>
            ) : (
              displayedItems.map((item, idx) => {
                const isRead = Boolean(item.is_read || localReadIds.has(item.id));
                return (
                <div
                  key={item.id}
                  role="button"
                  tabIndex={0}
                  onClick={() => openDetail(item)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      openDetail(item);
                    }
                  }}
                  className={`group block w-full text-left rounded-2xl border border-white/10 bg-white/[0.05] hover:bg-white/[0.11] hover:border-[#79dce8]/45 px-4 py-3.5 transition duration-200 cursor-pointer ${
                    isRead ? "opacity-70 hover:opacity-100" : ""
                  }`}
                >
                  <div className="flex items-center justify-between gap-3">
                    <div className="flex items-center gap-2 text-[11px] text-slate-300/80">
                      <span className="font-mono text-slate-400">
                        {String(idx + 1).padStart(2, "0")}
                      </span>
                      <span className="font-medium text-slate-200">{item.source_name}</span>
                      {item.content_type === "video" && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-emerald-400/20 border border-emerald-300/30 px-2 py-0.5 text-[10px] font-medium text-emerald-200">
                          <PlayCircle className="h-2.5 w-2.5" />
                          视频
                        </span>
                      )}
                      {item.ai_processed && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-[#79dce8]/15 px-2 py-0.5 text-[10px] text-[#a6eef7]">
                          <Sparkles className="h-2.5 w-2.5" />
                          AI
                        </span>
                      )}
                      {item.has_detail_md && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-emerald-400/15 px-2 py-0.5 text-[10px] text-emerald-200">
                          <FileText className="h-2.5 w-2.5" />
                          已归档 MD
                        </span>
                      )}
                      {isRead && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-white/10 border border-white/15 px-2 py-0.5 text-[10px] text-slate-300">
                          <CheckCircle2 className="h-2.5 w-2.5" />
                          已阅读
                        </span>
                      )}
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      <div className="inline-flex items-center gap-1 rounded-full bg-amber-400/15 px-2 py-0.5 text-[11px] font-mono text-amber-200">
                        <Flame className="h-3 w-3 text-amber-300" />
                        <span>{item.hot_score}</span>
                      </div>
                      <a
                        href={resolveExternalHref(item.url, item.title_zh)}
                        target="_blank"
                        rel="noopener noreferrer"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleExternalLinkClick(e, item.url, item.title_zh);
                        }}
                        title="直接在新窗口打开原文"
                        className="rounded-full p-1 text-slate-400 hover:bg-white/12 hover:text-[#79dce8] transition"
                      >
                        <ArrowUpRight className="h-3.5 w-3.5" />
                      </a>
                    </div>
                  </div>

                  <h3 className="mt-1.5 text-sm sm:text-[15px] font-semibold text-white group-hover:text-[#a6eef7] leading-snug">
                    {item.title_zh}
                  </h3>

                  {item.summary_zh && (
                    <p className="mt-1 text-xs text-slate-200/80 leading-relaxed line-clamp-2">
                      {item.summary_zh}
                    </p>
                  )}

                  {item.tags.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {item.tags.map((tag) => (
                        <span
                          key={tag}
                          className="rounded-md bg-white/8 px-2 py-0.5 text-[10px] text-slate-200/90"
                        >
                          {tag}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
                );
              })
            )}
          </div>
        )}
      </div>
    </section>
  );
}
