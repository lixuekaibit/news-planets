import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  Clock,
  Database,
  FolderArchive,
  History,
  MapPin,
  RefreshCw,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type {
  DataContentResponse,
  DataSourceConfig,
  Planet,
} from "../types";
import { MarkdownView } from "./MarkdownView";

interface DataBoardFeedProps {
  open: boolean;
  activePlanet: Planet | null;
  activeDate: string;
  onClose: () => void;
  onToast?: (msg: string) => void;
}

export function DataBoardFeed({
  open,
  activePlanet,
  activeDate,
  onClose,
  onToast,
}: DataBoardFeedProps) {
  const [sources, setSources] = useState<DataSourceConfig[]>([]);
  const [selectedSourceId, setSelectedSourceId] = useState<string>("");
  const [selectedCategoryId, setSelectedCategoryId] = useState<string>("");
  const [selectedRegionId, setSelectedRegionId] = useState<string>("");

  const [loadingConfig, setLoadingConfig] = useState(false);
  const [configError, setConfigError] = useState("");

  const [content, setContent] = useState<DataContentResponse | null>(null);
  const [loadingContent, setLoadingContent] = useState(false);
  const [contentError, setContentError] = useState("");
  const [refreshing, setRefreshing] = useState(false);

  const activeSource =
    sources.find((s) => s.id === selectedSourceId) ?? sources[0] ?? null;

  const loadConfig = useCallback(async () => {
    setLoadingConfig(true);
    setConfigError("");
    try {
      const res = await api.getDataConfig();
      setSources(res.sources);
      if (res.sources.length > 0) {
        setSelectedSourceId((prev) => {
          const matched = res.sources.find((s) => s.id === prev);
          const nextSource = matched ?? res.sources[0];
          setSelectedCategoryId((prevCat) => {
            if (
              nextSource.categories.some((c) => c.id === prevCat)
            ) {
              return prevCat;
            }
            return nextSource.categories[0]?.id ?? "";
          });
          setSelectedRegionId((prevReg) => {
            if (nextSource.regions?.some((r) => r.id === prevReg)) {
              return prevReg;
            }
            return nextSource.regions?.[0]?.id ?? "";
          });
          return nextSource.id;
        });
      } else {
        setSelectedSourceId("");
        setSelectedCategoryId("");
        setSelectedRegionId("");
      }
    } catch (err) {
      setConfigError(
        err instanceof Error ? err.message : "加载数据看板配置失败"
      );
    } finally {
      setLoadingConfig(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    if (sources.length === 0) {
      loadConfig();
    }
  }, [open, sources.length, loadConfig]);

  const loadContent = useCallback(
    async (
      sourceId: string,
      categoryId: string,
      date: string,
      regionId?: string
    ) => {
      if (!sourceId || !categoryId) return;
      setLoadingContent(true);
      setContentError("");
      try {
        const res = await api.getDataContent(
          sourceId,
          categoryId,
          date || undefined,
          regionId || undefined
        );
        setContent(res);
      } catch (err) {
        setContent(null);
        setContentError(
          err instanceof Error ? err.message : "加载榜单数据失败"
        );
      } finally {
        setLoadingContent(false);
      }
    },
    []
  );

  useEffect(() => {
    if (!open || !selectedSourceId || !selectedCategoryId) return;
    let cancelled = false;
    setLoadingContent(true);
    setContentError("");

    api
      .getDataContent(
        selectedSourceId,
        selectedCategoryId,
        activeDate || undefined,
        selectedRegionId || undefined
      )
      .then((res) => {
        if (!cancelled) {
          setContent(res);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setContent(null);
          setContentError(
            err instanceof Error ? err.message : "加载榜单数据失败"
          );
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoadingContent(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [open, selectedSourceId, selectedCategoryId, activeDate, selectedRegionId]);

  const handleSelectSource = (source: DataSourceConfig) => {
    if (source.id === selectedSourceId) return;
    setSelectedSourceId(source.id);
    setSelectedCategoryId(source.categories[0]?.id ?? "");
    setSelectedRegionId((prevReg) => {
      if (source.regions?.some((r) => r.id === prevReg)) {
        return prevReg;
      }
      return source.regions?.[0]?.id ?? "";
    });
  };

  const handleRefresh = async () => {
    if (!selectedSourceId || !selectedCategoryId || refreshing) return;
    setRefreshing(true);
    setContentError("");
    try {
      const res = await api.refreshDataContent(
        selectedSourceId,
        selectedCategoryId,
        activeDate || undefined,
        selectedRegionId || undefined
      );
      setContent(res);
      const label = [res.source_name, res.region_name, res.category_name]
        .filter(Boolean)
        .join(" · ");
      onToast?.(`已刷新 ${label}`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "刷新榜单失败";
      setContentError(msg);
      onToast?.(msg);
    } finally {
      setRefreshing(false);
    }
  };

  if (!open || !activePlanet) return null;

  const isBusy = loadingConfig || loadingContent || refreshing;

  return (
    <section
      aria-label={`${activePlanet.name} 数据看板`}
      className="pointer-events-none fixed inset-x-0 top-[calc(96*var(--u))] bottom-[88px] z-20 flex items-start justify-center px-4 sm:px-6 pt-2"
    >
      <div className="pointer-events-auto glass-news-card w-full max-w-[990px] max-h-[min(70vh,700px)] flex flex-col rounded-3xl overflow-hidden">
        {/* Top Header */}
        <div className="flex items-start justify-between gap-4 px-5 sm:px-6 py-4 border-b border-white/12">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2.5">
              <h2 className="font-planet-serif text-xl sm:text-2xl tracking-wider text-white leading-none">
                {activePlanet.name}
              </h2>
              <span className="h-[2px] w-6 rounded-full bg-[#79dce8]" />
              {activeDate && (
                <span className="rounded-full bg-white/10 px-2.5 py-0.5 text-[11px] font-mono text-[#a6eef7]">
                  {activeDate}
                </span>
              )}
              {activeSource?.description && (
                <span className="text-xs text-slate-300/80 truncate">
                  {activeSource.description}
                </span>
              )}
            </div>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={isBusy || !selectedSourceId || !selectedCategoryId}
              onClick={handleRefresh}
              className="inline-flex items-center gap-1.5 rounded-full bg-white/8 hover:bg-white/16 px-3 py-1.5 text-xs text-slate-200 transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
              title="采集当前榜单最新数据"
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`}
              />
              <span className="hidden sm:inline">
                {refreshing ? "采集中…" : "刷新榜单"}
              </span>
            </button>
            <button
              type="button"
              onClick={onClose}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-white/8 text-slate-300 hover:bg-white/16 hover:text-white transition cursor-pointer"
              title="收起看板 (Esc)"
              aria-label="收起看板"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Two-level Linked Tabs */}
        {sources.length > 0 && (
          <div className="px-5 sm:px-6 py-3 border-b border-white/10 bg-white/[0.02] space-y-2.5">
            {/* Level 1: Data Source Websites */}
            <div
              role="tablist"
              aria-label="数据来源网站"
              className="flex flex-wrap items-center gap-1.5"
            >
              {sources.map((src) => {
                const isActive = src.id === activeSource?.id;
                return (
                  <button
                    key={src.id}
                    type="button"
                    role="tab"
                    aria-selected={isActive}
                    onClick={() => handleSelectSource(src)}
                    className={`inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-medium transition cursor-pointer ${
                      isActive
                        ? "bg-[#79dce8] text-[#071227] shadow-sm shadow-[#79dce8]/30"
                        : "bg-white/[0.06] text-slate-300 hover:bg-white/[0.12] hover:text-white border border-white/10"
                    }`}
                  >
                    <Database className="h-3 w-3" />
                    <span>{src.name}</span>
                  </button>
                );
              })}
            </div>

            {/* Level 2: Categories under Selected Source */}
            {activeSource &&
              (activeSource.categories.length > 0 ||
                (activeSource.regions && activeSource.regions.length > 0)) && (
                <div className="flex flex-wrap items-center justify-between gap-2 pl-0.5">
                  {activeSource.categories.length > 0 && (
                    <div
                      role="tablist"
                      aria-label="数据展示类别"
                      className="flex flex-wrap items-center gap-1.5"
                    >
                      {activeSource.categories.map((cat) => {
                        const isActive = cat.id === selectedCategoryId;
                        return (
                          <button
                            key={cat.id}
                            type="button"
                            role="tab"
                            aria-selected={isActive}
                            onClick={() => setSelectedCategoryId(cat.id)}
                            className={`rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer ${
                              isActive
                                ? "bg-white/15 text-[#a6eef7] border border-[#79dce8]/40"
                                : "text-slate-400 hover:text-slate-200 hover:bg-white/[0.06] border border-transparent"
                            }`}
                          >
                            {cat.name}
                          </button>
                        );
                      })}
                    </div>
                  )}

                  {activeSource.regions && activeSource.regions.length > 0 && (
                    <div
                      role="group"
                      aria-label="地区定位"
                      className="inline-flex items-center gap-1 rounded-full border border-white/12 bg-white/[0.05] px-2 py-0.5"
                    >
                      <MapPin className="h-3 w-3 text-[#79dce8] shrink-0" />
                      <div className="flex items-center gap-0.5">
                        {activeSource.regions.map((region) => {
                          const isActive = region.id === selectedRegionId;
                          return (
                            <button
                              key={region.id}
                              type="button"
                              aria-pressed={isActive}
                              onClick={() => setSelectedRegionId(region.id)}
                              className={`rounded-full px-2 py-0.5 text-[11px] font-medium transition cursor-pointer ${
                                isActive
                                  ? "bg-[#79dce8]/20 text-[#a6eef7] border border-[#79dce8]/45"
                                  : "text-slate-400 hover:text-slate-200 hover:bg-white/[0.06] border border-transparent"
                              }`}
                            >
                              {region.name}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </div>
              )}
          </div>
        )}

        {/* Content Area */}
        <div className="flex-1 overflow-y-auto px-5 sm:px-7 py-5 custom-scrollbar">
          {loadingConfig || (loadingContent && !refreshing) ? (
            <div className="py-16 flex flex-col items-center justify-center text-center">
              <div className="h-9 w-9 rounded-full border-2 border-[#79dce8]/30 border-t-[#79dce8] animate-spin" />
              <p className="mt-4 text-sm text-slate-300">
                {loadingConfig ? "正在加载数据看板配置…" : "正在加载榜单内容…"}
              </p>
            </div>
          ) : configError ? (
            <div className="py-12 text-center">
              <AlertCircle className="mx-auto h-8 w-8 text-rose-300/80" />
              <p className="mt-3 text-sm text-rose-300">{configError}</p>
              <button
                type="button"
                onClick={loadConfig}
                className="mt-4 rounded-full bg-white/12 hover:bg-white/20 px-4 py-2 text-xs text-white transition cursor-pointer"
              >
                重试加载
              </button>
            </div>
          ) : contentError ? (
            <div className="py-12 text-center">
              <AlertCircle className="mx-auto h-8 w-8 text-rose-300/80" />
              <p className="mt-3 text-sm text-rose-300">{contentError}</p>
              <button
                type="button"
                onClick={() =>
                  loadContent(
                    selectedSourceId,
                    selectedCategoryId,
                    activeDate,
                    selectedRegionId
                  )
                }
                className="mt-4 rounded-full bg-white/12 hover:bg-white/20 px-4 py-2 text-xs text-white transition cursor-pointer"
              >
                重试
              </button>
            </div>
          ) : sources.length === 0 ? (
            <div className="py-14 text-center text-sm text-slate-400">
              暂无已配置的数据看板来源
            </div>
          ) : content ? (
            <div className="space-y-4">
              {content.is_fallback && (
                <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-400/25 bg-amber-400/10 px-4 py-3 text-xs text-amber-100">
                  <div className="flex items-center gap-2 min-w-0">
                    <History className="h-4 w-4 text-amber-300 shrink-0" />
                    <span>
                      当前日期（{content.requested_date}）暂无数据，已展示{" "}
                      <span className="font-mono font-semibold text-amber-200">
                        {content.actual_date || "历史"}
                      </span>{" "}
                      归档数据
                    </span>
                  </div>
                  <button
                    type="button"
                    disabled={refreshing}
                    onClick={handleRefresh}
                    className="inline-flex items-center gap-1.5 rounded-full bg-amber-400/20 hover:bg-amber-400/30 border border-amber-300/30 px-3 py-1 text-[11px] font-medium text-amber-100 transition cursor-pointer disabled:opacity-50"
                  >
                    <RefreshCw
                      className={`h-3 w-3 ${refreshing ? "animate-spin" : ""}`}
                    />
                    <span>{refreshing ? "采集中…" : "采集当日数据"}</span>
                  </button>
                </div>
              )}

              {content.exists ? (
                <>
                  <MarkdownView content={content.content_md} />

                  {(content.md_path || content.updated_at) && (
                    <div className="mt-6 pt-3.5 border-t border-white/10 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-400">
                      {content.md_path && (
                        <span className="inline-flex items-center gap-1.5 font-mono truncate max-w-full">
                          <FolderArchive className="h-3.5 w-3.5 text-[#79dce8]/70 shrink-0" />
                          <span className="truncate">{content.md_path}</span>
                        </span>
                      )}
                      {content.updated_at && (
                        <span className="inline-flex items-center gap-1 font-mono shrink-0">
                          <Clock className="h-3 w-3 text-slate-400" />
                          <span>更新于 {content.updated_at}</span>
                        </span>
                      )}
                    </div>
                  )}
                </>
              ) : (
                <div className="py-14 flex flex-col items-center justify-center text-center">
                  <Database className="h-9 w-9 text-slate-500" />
                  <p className="mt-3 text-sm text-slate-300">
                    {[
                      content.source_name,
                      content.region_name,
                      content.category_name,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                    （{content.requested_date}）暂无归档数据
                  </p>
                  <button
                    type="button"
                    disabled={refreshing}
                    onClick={handleRefresh}
                    className="mt-5 inline-flex items-center gap-2 rounded-full bg-[#79dce8] hover:bg-[#9ae7f0] px-5 py-2 text-xs font-semibold text-[#071227] transition cursor-pointer disabled:opacity-60"
                  >
                    <RefreshCw
                      className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`}
                    />
                    <span>{refreshing ? "正在采集中…" : "立即采集该榜单"}</span>
                  </button>
                </div>
              )}
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
