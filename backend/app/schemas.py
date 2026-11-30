from __future__ import annotations

from datetime import datetime
from pydantic import BaseModel, Field


class PlanetOut(BaseModel):
    id: int
    slug: str
    name: str
    english_name: str
    description: str
    color_primary: str
    color_secondary: str
    atmosphere_color: str
    orbit_radius: float
    planet_radius: float
    orbit_speed: float
    has_ring: bool
    texture_style: str
    sort_order: int
    news_count: int = 0
    top_headline: str | None = None
    source_names: list[str] = Field(default_factory=list)


class NewsItemOut(BaseModel):
    id: int
    planet_id: int
    planet_slug: str
    planet_name: str
    digest_date: str
    source_name: str
    url: str
    original_title: str
    title_zh: str
    summary_zh: str
    hot_score: int
    tags: list[str] = Field(default_factory=list)
    ai_processed: bool
    has_detail_md: bool = False
    content_type: str = "article"
    has_video: bool = False
    published_at: datetime | None = None


class NewsDetailOut(BaseModel):
    id: int
    planet_slug: str
    planet_name: str
    digest_date: str
    source_name: str
    url: str
    original_title: str
    title_zh: str
    summary_zh: str
    hot_score: int
    tags: list[str] = Field(default_factory=list)
    detail_md: str
    md_path: str | None = None
    content_type: str = "article"
    video_path: str | None = None
    video_url: str | None = None
    ai_generated: bool = False
    cached: bool = False


class FetchRunOut(BaseModel):
    id: int
    digest_date: str
    trigger_type: str
    status: str
    raw_count: int
    saved_count: int
    ai_used: bool
    error_message: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


class AuthStatusOut(BaseModel):
    auth_required: bool
    authenticated: bool
    auth_mode: str


class LoginRequest(BaseModel):
    passcode: str = Field(..., min_length=1, max_length=256)


class RefreshRequest(BaseModel):
    use_ai: bool = True
    force: bool = False
    planet_slug: str | None = None


class RefreshResponse(BaseModel):
    status: str
    message: str
    run: FetchRunOut | None = None
