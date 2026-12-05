from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Planet(Base):
    __tablename__ = "planets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    english_name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)

    # Visual parameters for the 3D universe
    color_primary: Mapped[str] = mapped_column(String(32), default="#38bdf8", nullable=False)
    color_secondary: Mapped[str] = mapped_column(String(32), default="#4f46e5", nullable=False)
    atmosphere_color: Mapped[str] = mapped_column(String(32), default="#60a5fa", nullable=False)
    orbit_radius: Mapped[float] = mapped_column(Float, default=8.0, nullable=False)
    planet_radius: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    orbit_speed: Mapped[float] = mapped_column(Float, default=0.15, nullable=False)
    has_ring: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    texture_style: Mapped[str] = mapped_column(String(32), default="gas_bands", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Reserved for future multi-user support
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    sources: Mapped[list[NewsSource]] = relationship(
        back_populates="planet", cascade="all, delete-orphan"
    )
    items: Mapped[list[NewsItem]] = relationship(
        back_populates="planet", cascade="all, delete-orphan"
    )


class NewsSource(Base):
    __tablename__ = "news_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    planet_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("planets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    max_items: Mapped[int] = mapped_column(Integer, default=12, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    planet: Mapped[Planet] = relationship(back_populates="sources")


class NewsItem(Base):
    __tablename__ = "news_items"
    __table_args__ = (
        UniqueConstraint("url_hash", name="uq_news_items_url_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    planet_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("planets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    digest_date: Mapped[str] = mapped_column(String(10), index=True, nullable=False)
    source_name: Mapped[str] = mapped_column(String(120), nullable=False)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    original_title: Mapped[str] = mapped_column(String(512), nullable=False)
    title_zh: Mapped[str] = mapped_column(String(512), nullable=False)
    summary_zh: Mapped[str] = mapped_column(Text, default="", nullable=False)
    raw_excerpt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    detail_md: Mapped[str] = mapped_column(Text, default="", nullable=False)
    md_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    content_type: Mapped[str] = mapped_column(String(24), default="article", nullable=False)
    video_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    hot_score: Mapped[int] = mapped_column(Integer, default=50, nullable=False, index=True)
    tags_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    ai_processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    planet: Mapped[Planet] = relationship(back_populates="items")


class FetchRun(Base):
    __tablename__ = "fetch_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    digest_date: Mapped[str] = mapped_column(String(10), index=True, nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False)
    raw_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    saved_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_used: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GDriveFileIndex(Base):
    __tablename__ = "gdrive_file_index"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    rel_path: Mapped[str] = mapped_column(String(1024), unique=True, index=True, nullable=False)
    file_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_folder: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    md5: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    mtime: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
