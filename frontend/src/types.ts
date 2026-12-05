export interface Planet {
  id: number;
  slug: string;
  name: string;
  english_name: string;
  description: string;
  color_primary: string;
  color_secondary: string;
  atmosphere_color: string;
  orbit_radius: number;
  planet_radius: number;
  orbit_speed: number;
  has_ring: boolean;
  texture_style: string;
  sort_order: number;
  news_count: number;
  top_headline: string | null;
  source_names: string[];
}

export interface NewsItem {
  id: number;
  planet_id: number;
  planet_slug: string;
  planet_name: string;
  digest_date: string;
  source_name: string;
  url: string;
  original_title: string;
  title_zh: string;
  summary_zh: string;
  hot_score: number;
  tags: string[];
  ai_processed: boolean;
  has_detail_md?: boolean;
  content_type?: "article" | "video";
  has_video?: boolean;
  is_read?: boolean;
  published_at: string | null;
}

export interface NewsDetail {
  id: number;
  planet_slug: string;
  planet_name: string;
  digest_date: string;
  source_name: string;
  url: string;
  original_title: string;
  title_zh: string;
  summary_zh: string;
  hot_score: number;
  tags: string[];
  detail_md: string;
  md_path: string | null;
  content_type?: "article" | "video";
  video_path?: string | null;
  video_url?: string | null;
  video_status?: "ready" | "downloading" | "none";
  is_read?: boolean;
  ai_generated: boolean;
  cached: boolean;
}

export interface AuthStatus {
  auth_required: boolean;
  authenticated: boolean;
  auth_mode: string;
}

export interface FetchRun {
  id: number;
  digest_date: string;
  trigger_type: string;
  status: string;
  raw_count: number;
  saved_count: number;
  ai_used: boolean;
  error_message: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface CookieAlert {
  platform: string;
  platform_label: string;
  reason: string;
  message: string;
  cookie_path: string;
  source_name: string;
  updated_at: string;
}

export interface SystemStatus {
  is_running: boolean;
  cooldown_remaining_seconds: number;
  ai_enabled: boolean;
  schedule: string;
  latest_run: FetchRun | null;
  cookie_alerts?: CookieAlert[];
}

export interface DatesResponse {
  dates: string[];
  active_date: string;
  today: string;
}

export interface DataCategory {
  id: string;
  name: string;
}

export interface DataRegion {
  id: string;
  name: string;
}

export interface DataSourceConfig {
  id: string;
  name: string;
  description: string;
  categories: DataCategory[];
  regions?: DataRegion[];
}

export interface DataConfigResponse {
  sources: DataSourceConfig[];
}

export interface DataContentResponse {
  source_id: string;
  source_name: string;
  category_id: string;
  category_name: string;
  region_id?: string | null;
  region_name?: string | null;
  requested_date: string;
  actual_date: string | null;
  is_fallback: boolean;
  exists: boolean;
  content_md: string;
  md_path: string | null;
  updated_at: string | null;
}
