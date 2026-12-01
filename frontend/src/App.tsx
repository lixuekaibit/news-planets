import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api/client";
import { DataBoardFeed } from "./components/DataBoardFeed";
import { LoginGate } from "./components/LoginGate";
import { PlanetBottomNav } from "./components/PlanetBottomNav";
import { PlanetNewsFeed } from "./components/PlanetNewsFeed";
import { SearchModal } from "./components/SearchModal";
import type { AuthStatus, NewsItem, Planet, SystemStatus } from "./types";

type VideoKey =
  | "earth"
  | "venus"
  | "mars"
  | "neptune"
  | "jupiter"
  | "uranus"
  | "mercury";

interface PlanetVisualSkin {
  videoKey: VideoKey;
  filter: string;
}

const VIDEO_ORDER: VideoKey[] = [
  "earth",
  "venus",
  "mars",
  "neptune",
  "jupiter",
  "uranus",
  "mercury",
];

const PLANET_SKINS_BY_SLUG: Record<string, PlanetVisualSkin> = {
  "world-news": {
    videoKey: "earth",
    filter: "none",
  },
  "tech-business": {
    videoKey: "venus",
    filter: "none",
  },
  "product-design": {
    videoKey: "uranus",
    filter: "none",
  },
  sports: {
    videoKey: "mars",
    filter: "none",
  },
  "science-space": {
    videoKey: "neptune",
    filter: "none",
  },
  subscriptions: {
    videoKey: "jupiter",
    filter: "none",
  },
  data: {
    videoKey: "mercury",
    filter: "none",
  },
};

const FALLBACK_SKINS: PlanetVisualSkin[] = [
  PLANET_SKINS_BY_SLUG["world-news"],
  PLANET_SKINS_BY_SLUG["tech-business"],
  PLANET_SKINS_BY_SLUG["product-design"],
  PLANET_SKINS_BY_SLUG.sports,
  PLANET_SKINS_BY_SLUG["science-space"],
  PLANET_SKINS_BY_SLUG.subscriptions,
  PLANET_SKINS_BY_SLUG.data,
];

function getPlanetSkin(planet: Planet | null, index: number): PlanetVisualSkin {
  if (planet && PLANET_SKINS_BY_SLUG[planet.slug]) {
    return PLANET_SKINS_BY_SLUG[planet.slug];
  }
  return FALLBACK_SKINS[index % FALLBACK_SKINS.length];
}

const PLANET_ASSETS: Record<
  VideoKey,
  { clip: string; still: string; cutout: string }
> = {
  earth: {
    clip: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202422_3ffb4889-c520-432d-8458-038009eb40df.mp4",
    still: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202133_508c64b8-a31e-4290-bdfc-1187df70e0a6.png",
    cutout: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202005_3346cc4d-ec3b-44ab-825c-b18e49f5021a.png",
  },
  venus: {
    clip: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202422_b211cd74-013b-4dd3-bfd0-64491d8696fa.mp4",
    still: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202133_cf55d1d8-7b59-4a64-80da-d72052ae974e.png",
    cutout: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202012_640b239a-d08a-4200-adb2-741bbe129ac8.png",
  },
  mars: {
    clip: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202422_51eae59a-2459-4c84-907c-cc5edfe5fea7.mp4",
    still: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202133_0ba6de7c-285d-43dc-b7ab-8c54c73707cb.png",
    cutout: "https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260827_202018_3d559490-f613-4ed7-a3bb-3b7e9fc90fb8.png",
  },
  neptune: {
    clip: "/planets/neptune_clip.mp4",
    still: "/planets/neptune_still.png",
    cutout: "/planets/neptune_cutout.png",
  },
  jupiter: {
    clip: "/planets/jupiter_clip.mp4",
    still: "/planets/jupiter_still.png",
    cutout: "/planets/jupiter_cutout.png",
  },
  uranus: {
    clip: "/planets/uranus_clip.mp4",
    still: "/planets/uranus_still.png",
    cutout: "/planets/uranus_cutout.png",
  },
  mercury: {
    clip: "/planets/mercury_clip.mp4",
    still: "/planets/mercury_still.png",
    cutout: "/planets/mercury_cutout.png",
  },
};

export default function App() {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [dates, setDates] = useState<string[]>([]);
  const [activeDate, setActiveDate] = useState<string>("");
  const [planets, setPlanets] = useState<Planet[]>([]);
  const [activeIndex, setActiveIndex] = useState<number>(0);
  const [feedOpen, setFeedOpen] = useState(false);
  const [planetNews, setPlanetNews] = useState<NewsItem[]>([]);
  const [loadingNews, setLoadingNews] = useState(false);
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [toast, setToast] = useState<string>("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);

  const videoRefs = useRef<Record<VideoKey, HTMLVideoElement | null>>({
    earth: null,
    venus: null,
    mars: null,
    neptune: null,
    jupiter: null,
    uranus: null,
    mercury: null,
  });
  const navRowRef = useRef<HTMLDivElement>(null);
  const burgerRef = useRef<HTMLButtonElement>(null);

  const activePlanet = planets.length > 0 ? planets[activeIndex % planets.length] : null;
  const prevIndex = planets.length > 1 ? (activeIndex - 1 + planets.length) % planets.length : 0;
  const nextIndex = planets.length > 1 ? (activeIndex + 1) % planets.length : 0;
  const prevPlanet = planets.length > 1 ? planets[prevIndex] : null;
  const nextPlanet = planets.length > 1 ? planets[nextIndex] : null;

  // Resolve distinct 7-planet skins (each with an independent planet video)
  const activeSkin = getPlanetSkin(activePlanet, activeIndex);
  const leftSkin = getPlanetSkin(prevPlanet, prevIndex);
  const rightSkin = getPlanetSkin(nextPlanet, nextIndex);
  const activeVideoKey: VideoKey = activeSkin.videoKey;
  const leftVideoKey: VideoKey = leftSkin.videoKey;
  const rightVideoKey: VideoKey = rightSkin.videoKey;

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((prev) => (prev === msg ? "" : prev)), 4000);
  }, []);

  const warmVideo = useCallback((key: VideoKey) => {
    const el = videoRefs.current[key];
    if (!el) return;
    if (!el.getAttribute("src")) {
      const ds = el.dataset.src;
      if (ds) {
        el.preload = "auto";
        el.src = ds;
        el.load();
      }
    }
  }, []);

  // Entrance animation driver: runs once, then deletes both .anim and .play
  useEffect(() => {
    const html = document.documentElement;
    if (!html.classList.contains("anim")) return;

    let cancelled = false;
    let cleanupTimer: number | undefined;

    const start = () => {
      if (cancelled) return;
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          if (cancelled) return;
          html.classList.add("play");
          cleanupTimer = window.setTimeout(() => {
            html.classList.remove("anim", "play");
          }, 2150);
        });
      });
    };

    const guard = window.setTimeout(start, 500);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => {
        window.clearTimeout(guard);
        start();
      });
    }

    return () => {
      cancelled = true;
      window.clearTimeout(guard);
      if (cleanupTimer) window.clearTimeout(cleanupTimer);
    };
  }, []);

  // Idle-warm remaining planet videos after first paint
  useEffect(() => {
    if (!auth || (auth.auth_required && !auth.authenticated)) return;
    const warmAll = () => {
      for (const key of VIDEO_ORDER) {
        if (key !== "earth") {
          warmVideo(key);
        }
      }
    };
    const w = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (id: number) => void;
    };
    if (typeof w.requestIdleCallback === "function") {
      const id = w.requestIdleCallback(warmAll, { timeout: 4000 });
      return () => w.cancelIdleCallback?.(id);
    }
    const tid = window.setTimeout(warmAll, 2500);
    return () => window.clearTimeout(tid);
  }, [auth, warmVideo]);

  // Sync active video play/pause when activeVideoKey changes
  useEffect(() => {
    for (const key of VIDEO_ORDER) {
      const el = videoRefs.current[key];
      if (!el) continue;
      if (key === activeVideoKey) {
        if (!el.getAttribute("src") && el.dataset.src) {
          el.src = el.dataset.src;
        }
        el.play().catch(() => {});
      } else {
        el.pause();
      }
    }
  }, [activeVideoKey, auth]);

  // Burger menu outside click & Escape handling
  useEffect(() => {
    if (!menuOpen) return;
    const onDocClick = (e: MouseEvent) => {
      if (navRowRef.current && !navRowRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setMenuOpen(false);
        burgerRef.current?.focus();
      }
    };
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  const loadAuth = useCallback(async () => {
    try {
      const a = await api.getAuthStatus();
      setAuth(a);
    } catch {
      setAuth({ auth_required: false, authenticated: true, auth_mode: "none" });
    }
  }, []);

  const loadUniverse = useCallback(async (targetDate?: string) => {
    const [datesRes, statusRes] = await Promise.all([api.getDates(), api.getStatus()]);
    setDates(datesRes.dates);
    setStatus(statusRes);
    const chosenDate = targetDate || datesRes.active_date;
    setActiveDate(chosenDate);

    const planetsRes = await api.getPlanets(chosenDate);
    setPlanets(planetsRes);
  }, []);

  useEffect(() => {
    loadAuth();
  }, [loadAuth]);

  useEffect(() => {
    if (auth && (!auth.auth_required || auth.authenticated)) {
      loadUniverse().catch((err) => showToast(`加载失败：${err.message}`));
    }
  }, [auth, loadUniverse, showToast]);

  useEffect(() => {
    if (!activePlanet || !activeDate || activePlanet.slug === "data") {
      setPlanetNews([]);
      return;
    }
    setLoadingNews(true);
    api
      .getPlanetNews(activePlanet.slug, activeDate)
      .then(setPlanetNews)
      .catch(() => setPlanetNews([]))
      .finally(() => setLoadingNews(false));
  }, [activePlanet?.slug, activeDate]);

  const goPrev = useCallback(() => {
    if (planets.length < 2) return;
    setActiveIndex((idx) => (idx - 1 + planets.length) % planets.length);
  }, [planets.length]);

  const goNext = useCallback(() => {
    if (planets.length < 2) return;
    setActiveIndex((idx) => (idx + 1) % planets.length);
  }, [planets.length]);

  // Keyboard shortcuts
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setSearchOpen((v) => !v);
        return;
      }
      if (searchOpen) {
        if (e.key === "Escape") setSearchOpen(false);
        return;
      }
      if (e.key === "Escape" && feedOpen) {
        setFeedOpen(false);
      } else if (!feedOpen && e.key === "ArrowLeft") {
        goPrev();
      } else if (!feedOpen && e.key === "ArrowRight") {
        goNext();
      } else if (!feedOpen && e.key === "ArrowDown") {
        setFeedOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [searchOpen, feedOpen, goPrev, goNext]);

  // Poll status while a background fetch is running
  useEffect(() => {
    if (!status?.is_running && !refreshing) return;
    const timer = setInterval(async () => {
      try {
        const nextStatus = await api.getStatus();
        setStatus(nextStatus);
        if (!nextStatus.is_running) {
          setRefreshing(false);
          await loadUniverse(activeDate || undefined);
          if (activePlanet && activePlanet.slug !== "data") {
            const refreshedNews = await api.getPlanetNews(
              activePlanet.slug,
              activeDate || nextStatus.latest_run?.digest_date
            );
            setPlanetNews(refreshedNews);
          }
          if (nextStatus.latest_run?.status === "success") {
            showToast(`星系更新完成：新增 ${nextStatus.latest_run.saved_count} 条热点`);
          }
        }
      } catch {
        // ignore transient poll errors
      }
    }, 3000);
    return () => clearInterval(timer);
  }, [status?.is_running, refreshing, activePlanet, activeDate, loadUniverse, showToast]);

  const handleDateChange = async (newDate: string) => {
    setActiveDate(newDate);
    setMenuOpen(false);
    try {
      const planetsRes = await api.getPlanets(newDate);
      setPlanets(planetsRes);
    } catch (err) {
      showToast(err instanceof Error ? err.message : "切换日期失败");
    }
  };

  const handleRefresh = async (planetSlug?: string) => {
    setMenuOpen(false);
    try {
      setRefreshing(true);
      const res = await api.triggerRefresh(true, false, planetSlug);
      showToast(res.message);
      if (res.status !== "started" && res.status !== "busy") {
        setRefreshing(false);
      } else {
        const nextStatus = await api.getStatus();
        setStatus(nextStatus);
      }
    } catch (err) {
      setRefreshing(false);
      showToast(err instanceof Error ? err.message : "触发刷新失败");
    }
  };

  const handleLogout = async () => {
    setMenuOpen(false);
    await api.logout();
    setFeedOpen(false);
    await loadAuth();
  };

  if (!auth) {
    return (
      <div className="fixed inset-0 flex items-center justify-center bg-[#04101f] text-xs text-slate-400">
        正在进入星系…
      </div>
    );
  }

  if (auth.auth_required && !auth.authenticated) {
    return <LoginGate onAuthenticated={loadAuth} />;
  }

  const isBusy = refreshing || Boolean(status?.is_running);
  const showLogout = auth.auth_required && auth.auth_mode !== "cloudflare_access";

  return (
    <div className="stage">
      {/* Full-viewport looping planet video backdrop */}
      <div
        className="sky"
        onClick={() => {
          if (feedOpen) setFeedOpen(false);
        }}
        style={{
          backgroundImage: `url(${PLANET_ASSETS[activeVideoKey].still})`,
          filter: activeSkin.filter,
        }}
      >
        {VIDEO_ORDER.map((key) => {
          const isEarth = key === "earth";
          return (
            <video
              key={key}
              ref={(el) => {
                videoRefs.current[key] = el;
              }}
              data-planet={key}
              className={activeVideoKey === key ? "is-active" : ""}
              autoPlay={isEarth}
              muted
              loop
              playsInline
              preload={isEarth ? "auto" : "none"}
              src={isEarth ? PLANET_ASSETS.earth.clip : undefined}
              data-src={isEarth ? undefined : PLANET_ASSETS[key].clip}
              poster={PLANET_ASSETS[key].still}
              aria-hidden="true"
            />
          );
        })}
      </div>

      {/* Main Hero UI */}
      <div className="ui">
        <header className="navbar">
          <div className="navrow" ref={navRowRef} data-open={menuOpen ? "true" : "false"}>
            <a
              className="logo"
              href="#top"
              onClick={(e) => {
                e.preventDefault();
                setFeedOpen(false);
                setMenuOpen(false);
              }}
            >
              news<i>planets</i>
            </a>

            <nav className="links" id="site-nav">
              <button
                type="button"
                aria-current={!feedOpen ? "page" : undefined}
                onClick={() => {
                  setFeedOpen(false);
                  setMenuOpen(false);
                }}
              >
                星球
              </button>

              <label>
                <select
                  className="nav-date-select"
                  value={activeDate}
                  onChange={(e) => handleDateChange(e.target.value)}
                  aria-label="选择日报日期"
                >
                  {dates.map((d) => (
                    <option key={d} value={d}>
                      {d}
                    </option>
                  ))}
                </select>
              </label>

              <button
                type="button"
                onClick={() => {
                  setSearchOpen(true);
                  setMenuOpen(false);
                }}
              >
                搜索
              </button>

              {showLogout && (
                <button type="button" onClick={handleLogout}>
                  退出
                </button>
              )}

              <button
                type="button"
                className="enroll"
                disabled={isBusy}
                onClick={() => handleRefresh()}
              >
                {isBusy ? "采集中…" : "刷新热点"}
              </button>
            </nav>

            <button
              ref={burgerRef}
              className="burger"
              type="button"
              aria-label={menuOpen ? "Close navigation" : "Open navigation"}
              aria-expanded={menuOpen}
              aria-controls="site-nav"
              onClick={(e) => {
                e.stopPropagation();
                setMenuOpen((v) => !v);
              }}
            >
              <span />
              <span />
              <span />
            </button>
          </div>
        </header>

        {!feedOpen && (
          <div className="copy">
            <div className="col eyebrow">
              <span className="ent-mask">
                <span className="ent-line">PLANET</span>
              </span>
            </div>

            <h1 className="col title">
              <span className="ent-mask">
                <span className="ent-line">
                  {activePlanet ? activePlanet.name : "NEWS PLANETS"}
                </span>
              </span>
            </h1>

            <div className="col rule">
              <span />
            </div>

            <p className="col lede">
              {activePlanet
                ? activePlanet.description
                : "每日自动抓取全球科技热点，经本地 AI 精选呈现。"}
              <br />
              {activeDate
                ? activePlanet?.slug === "data"
                  ? `${activeDate} · 已接入 ${
                      activePlanet.source_names.length > 0
                        ? activePlanet.source_names.join("、")
                        : "多源数据"
                    } · 共 ${activePlanet.news_count} 个数据看板`
                  : `${activeDate} · 今日精选 ${activePlanet?.news_count ?? 0} 条热点${
                      activePlanet?.top_headline
                        ? ` · ${activePlanet.top_headline.slice(0, 24)}`
                        : ""
                    }`
                : "正在加载今日星系热点"}
            </p>

            <div className="col cta">
              {/* Left side planet slot — all 7 cut-outs pre-mounted, toggled via .is-shown */}
              <button
                className="planet planet-l"
                type="button"
                data-slot="l"
                aria-label={prevPlanet ? `Show ${prevPlanet.name}` : "Previous planet"}
                onMouseEnter={() => warmVideo(leftVideoKey)}
                onFocus={() => warmVideo(leftVideoKey)}
                onClick={goPrev}
              >
                {VIDEO_ORDER.map((k) => (
                  <img
                    key={k}
                    data-planet={k}
                    alt=""
                    src={PLANET_ASSETS[k].cutout}
                    className={leftVideoKey === k ? "is-shown" : ""}
                    style={leftVideoKey === k ? { filter: leftSkin.filter } : undefined}
                  />
                ))}
              </button>

              {/* Right side planet slot — all 7 cut-outs pre-mounted, toggled via .is-shown */}
              <button
                className="planet planet-r"
                type="button"
                data-slot="r"
                aria-label={nextPlanet ? `Show ${nextPlanet.name}` : "Next planet"}
                onMouseEnter={() => warmVideo(rightVideoKey)}
                onFocus={() => warmVideo(rightVideoKey)}
                onClick={goNext}
              >
                {VIDEO_ORDER.map((k) => (
                  <img
                    key={k}
                    data-planet={k}
                    alt=""
                    src={PLANET_ASSETS[k].cutout}
                    className={rightVideoKey === k ? "is-shown" : ""}
                    style={rightVideoKey === k ? { filter: rightSkin.filter } : undefined}
                  />
                ))}
              </button>

              <button
                type="button"
                className="cta-btn"
                onClick={() => setFeedOpen(true)}
              >
                {activePlanet?.slug === "data" ? "探索数据看板" : "探索今日热点"}
              </button>

              <button
                type="button"
                className="label label-l"
                onMouseEnter={() => warmVideo(leftVideoKey)}
                onClick={goPrev}
              >
                {prevPlanet ? prevPlanet.name : ""}
              </button>

              <button
                type="button"
                className="label label-r"
                onMouseEnter={() => warmVideo(rightVideoKey)}
                onClick={goNext}
              >
                {nextPlanet ? nextPlanet.name : ""}
              </button>
            </div>
          </div>
        )}
      </div>

      {/* In-page Frosted Glass Daily Hot News Card or Data Board hovering above the planet */}
      {activePlanet?.slug === "data" ? (
        <DataBoardFeed
          open={feedOpen}
          activePlanet={activePlanet}
          activeDate={activeDate}
          onClose={() => setFeedOpen(false)}
          onToast={showToast}
        />
      ) : (
        <PlanetNewsFeed
          open={feedOpen}
          activePlanet={activePlanet}
          items={planetNews}
          loading={loadingNews}
          refreshing={isBusy}
          activeDate={activeDate}
          onClose={() => setFeedOpen(false)}
          onRefresh={() => handleRefresh(activePlanet?.slug)}
        />
      )}

      {/* Swipeable Bottom Total Planet Navigation */}
      <PlanetBottomNav
        planets={planets}
        activeIndex={activeIndex % Math.max(planets.length, 1)}
        onSelect={(idx) => setActiveIndex(idx)}
        onPrev={goPrev}
        onNext={goNext}
      />

      <SearchModal open={searchOpen} onClose={() => setSearchOpen(false)} />

      {toast && (
        <div className="fixed top-24 left-1/2 -translate-x-1/2 z-50 cosmic-pill rounded-full px-4 py-2 text-xs text-sky-200 border-sky-400/35 shadow-xl">
          {toast}
        </div>
      )}
    </div>
  );
}
