from __future__ import annotations

import secrets
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BASE_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(PROJECT_ROOT / ".env"), str(BASE_DIR / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server
    host: str = "127.0.0.1"
    port: int = 8000

    # Database
    database_url: str = f"sqlite:///{BASE_DIR / 'data' / 'news_planets.db'}"

    # Security
    app_access_token: str = ""
    admin_api_key: str = ""
    session_secret: str = secrets.token_hex(32)
    trust_cloudflare_access: bool = False
    cookie_secure: bool = False
    rate_limit_requests_per_minute: int = 120
    refresh_cooldown_seconds: int = 300

    # Scheduler
    scheduler_enabled: bool = False
    daily_fetch_hour: int = 11
    daily_fetch_hours: str = "11,20"
    daily_fetch_minute: int = 0
    scheduler_timezone: str = "Asia/Shanghai"
    detail_pregen_concurrency: int = 2
    video_pregen_concurrency: int = 2
    video_max_height: int = 720

    # Local agy CLI AI processor
    ai_enabled: bool = True
    agy_bin: str = "agy"
    agy_model: str = "gemini-4-hydrogen-medium"
    agy_effort: str = "medium"
    agy_timeout_seconds: int = 120
    ai_max_items_per_planet: int = 12

    # Paths
    sources_config_path: str = str(BASE_DIR / "config" / "sources.yaml")
    subscriptions_config_path: str = str(BASE_DIR / "config" / "subscriptions.yaml")
    data_tabs_config_path: str = str(BASE_DIR / "config" / "data_tabs.yaml")
    cookies_dir: str = str(BASE_DIR / "data" / "cookies")
    ytdlp_cookies_from_browser: str = ""
    ytdlp_bin: str = "yt-dlp"
    ffmpeg_bin: str = "ffmpeg"
    video_download_timeout_seconds: int = 3600
    video_download_concurrent_fragments: int = 8
    video_range_chunk_bytes: int = 4 * 1024 * 1024
    douyin_playwright_timeout_seconds: int = 35
    douyin_playwright_headless: bool = True
    douyin_cli_bin: str = "douyin-open-cli"
    douyin_cli_timeout_seconds: int = 25
    youtube_api_key: str = ""
    youtube_api_timeout_seconds: int = 20
    x_rss_bridge_base: str = ""
    frontend_dist_path: str = str(PROJECT_ROOT / "frontend" / "dist")
    md_archive_dir: str = "/Users/lixuekaibit/workspace/res"

    # Storage backend ('local' or 'gdrive')
    storage_backend: str = "local"
    gdrive_root_folder_id: str = ""
    gdrive_root_folder_name: str = "res"
    gdrive_credentials_path: str = str(BASE_DIR / "data" / "gdrive_client_secret.json")
    gdrive_token_path: str = str(BASE_DIR / "data" / "gdrive_token.json")
    gdrive_media_cache_mb: int = 64
    gdrive_video_head_cache_bytes: int = 1024 * 1024
    gdrive_disk_cache_dir: str = str(BASE_DIR / "data" / "media_cache")
    gdrive_disk_cache_max_mb: int = 5120
    staging_tmp_dir: str = "/tmp/news-planets-staging"

    @property
    def parsed_daily_fetch_hours(self) -> list[int]:
        hours: set[int] = set()
        for part in self.daily_fetch_hours.split(","):
            token = part.strip()
            if not token:
                continue
            try:
                hour = int(token)
            except ValueError:
                continue
            if 0 <= hour <= 23:
                hours.add(hour)
        if not hours:
            return [self.daily_fetch_hour]
        return sorted(hours)

    @property
    def auth_required(self) -> bool:
        return bool(self.app_access_token.strip()) or self.trust_cloudflare_access

    @property
    def effective_admin_key(self) -> str:
        return self.admin_api_key.strip() or self.app_access_token.strip()


settings = Settings()
