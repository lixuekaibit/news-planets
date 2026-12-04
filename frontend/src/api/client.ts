import type {
  AuthStatus,
  DataConfigResponse,
  DataContentResponse,
  DatesResponse,
  NewsDetail,
  NewsItem,
  Planet,
  SystemStatus,
} from "../types";

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
    ...init,
  });

  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      if (err?.detail) message = String(err.detail);
    } catch {
      // ignore non-json error body
    }
    throw new Error(message);
  }

  return res.json() as Promise<T>;
}

export const api = {
  getAuthStatus: () => request<AuthStatus>("/api/auth/status"),
  login: (passcode: string) =>
    request<AuthStatus>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ passcode }),
    }),
  logout: () => request<{ status: string }>("/api/auth/logout", { method: "POST" }),

  getDates: () => request<DatesResponse>("/api/dates"),
  getPlanets: (date?: string) =>
    request<Planet[]>(date ? `/api/planets?date=${encodeURIComponent(date)}` : "/api/planets"),
  getPlanetNews: (slug: string, date?: string) =>
    request<NewsItem[]>(
      date
        ? `/api/planets/${encodeURIComponent(slug)}/news?date=${encodeURIComponent(date)}`
        : `/api/planets/${encodeURIComponent(slug)}/news`
    ),
  searchNews: (q: string, date?: string) => {
    const params = new URLSearchParams({ q });
    if (date) params.set("date", date);
    return request<NewsItem[]>(`/api/search?${params.toString()}`);
  },
  getNewsDetail: (id: number, regenerate = false) =>
    request<NewsDetail>(
      `/api/news/${id}/detail${regenerate ? "?regenerate=true" : ""}`
    ),
  getStatus: () => request<SystemStatus>("/api/status"),
  triggerRefresh: (useAi = true, force = false, planetSlug?: string) =>
    request<{ status: string; message: string }>("/api/refresh", {
      method: "POST",
      body: JSON.stringify({
        use_ai: useAi,
        force,
        ...(planetSlug ? { planet_slug: planetSlug } : {}),
      }),
    }),

  getDataConfig: () => request<DataConfigResponse>("/api/data/config"),
  getDataContent: (
    source: string,
    category: string,
    date?: string,
    region?: string
  ) => {
    const params = new URLSearchParams({ source, category });
    if (date) params.set("date", date);
    if (region) params.set("region", region);
    return request<DataContentResponse>(`/api/data/content?${params.toString()}`);
  },
  refreshDataContent: (
    sourceId: string,
    categoryId: string,
    date?: string,
    regionId?: string
  ) =>
    request<DataContentResponse>("/api/data/refresh", {
      method: "POST",
      body: JSON.stringify({
        source_id: sourceId,
        category_id: categoryId,
        ...(date ? { date } : {}),
        ...(regionId ? { region_id: regionId } : {}),
      }),
    }),
};
