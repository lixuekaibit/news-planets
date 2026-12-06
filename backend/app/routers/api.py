from __future__ import annotations

import asyncio
import json
import mimetypes
import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
import httpx
from sqlalchemy import desc, distinct, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.database import get_db
from app.models import FetchRun, NewsItem, Planet
from app.schemas import (
    DataConfigOut,
    DataContentOut,
    DataRefreshRequest,
    FetchRunOut,
    NewsDetailOut,
    NewsItemOut,
    PlanetOut,
    RefreshRequest,
    RefreshResponse,
)
from app.security import AdminDep, ViewerDep
from app.services.article_summarizer import (
    build_media_url,
    find_existing_video_path,
    generate_detailed_markdown,
    is_anti_bot_verification_page,
    is_video_downloading,
    rewrite_markdown_media_urls,
    schedule_video_download,
)
from app.services.cookie_alerts import list_cookie_alerts
from app.services.data_board import (
    DataProviderError,
    DataTabNotFoundError,
    get_data_config,
    read_data_content,
    refresh_data_content,
)
from app.services.pipeline import (
    cooldown_remaining_seconds,
    current_digest_date,
    is_pipeline_running,
    run_daily_fetch,
)
from app.services.storage import get_storage, normalize_rel_path

router = APIRouter(prefix="/api", tags=["api"])


def _resolve_target_date(db: Session, requested_date: str | None) -> str:
    if requested_date:
        return requested_date
    latest = db.execute(
        select(NewsItem.digest_date).order_by(desc(NewsItem.digest_date)).limit(1)
    ).scalar_one_or_none()
    return latest or current_digest_date()


def _serialize_news_item(item: NewsItem, planet: Planet) -> NewsItemOut:
    try:
        tags = json.loads(item.tags_json) if item.tags_json else []
        if not isinstance(tags, list):
            tags = []
    except json.JSONDecodeError:
        tags = []

    return NewsItemOut(
        id=item.id,
        planet_id=item.planet_id,
        planet_slug=planet.slug,
        planet_name=planet.name,
        digest_date=item.digest_date,
        source_name=item.source_name,
        url=item.url,
        original_title=item.original_title,
        title_zh=item.title_zh,
        summary_zh=item.summary_zh,
        hot_score=item.hot_score,
        tags=[str(t) for t in tags],
        ai_processed=item.ai_processed,
        has_detail_md=bool(item.detail_md),
        content_type=item.content_type or "article",
        has_video=bool(item.video_path),
        is_read=bool(item.is_read),
        published_at=item.published_at,
    )


@router.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/dates", dependencies=[ViewerDep])
def list_dates(db: Session = Depends(get_db)) -> dict:
    rows = (
        db.execute(
            select(distinct(NewsItem.digest_date)).order_by(desc(NewsItem.digest_date)).limit(60)
        )
        .scalars()
        .all()
    )
    today = current_digest_date()
    dates = list(rows)
    if today not in dates:
        dates.insert(0, today)
    active_date = rows[0] if rows else today
    return {"dates": dates, "active_date": active_date, "today": today}


@router.get("/planets", response_model=list[PlanetOut], dependencies=[ViewerDep])
def list_planets(
    date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    db: Session = Depends(get_db),
) -> list[PlanetOut]:
    target_date = _resolve_target_date(db, date)
    planets = (
        db.execute(
            select(Planet)
            .options(selectinload(Planet.sources))
            .order_by(Planet.sort_order.asc())
        )
        .scalars()
        .all()
    )

    counts_rows = db.execute(
        select(NewsItem.planet_id, func.count(NewsItem.id))
        .where(NewsItem.digest_date == target_date)
        .group_by(NewsItem.planet_id)
    ).all()
    counts_map = {pid: cnt for pid, cnt in counts_rows}

    result: list[PlanetOut] = []
    for planet in planets:
        top_item = db.execute(
            select(NewsItem.title_zh)
            .where(NewsItem.planet_id == planet.id, NewsItem.digest_date == target_date)
            .order_by(desc(NewsItem.hot_score), desc(NewsItem.id))
            .limit(1)
        ).scalar_one_or_none()

        source_names = [s.name for s in planet.sources if s.enabled]
        news_count = int(counts_map.get(planet.id, 0))
        if planet.slug == "data" and not source_names:
            data_cfg = get_data_config()
            source_names = [s.name for s in data_cfg.sources]
            news_count = sum(len(s.categories) for s in data_cfg.sources)

        result.append(
            PlanetOut(
                id=planet.id,
                slug=planet.slug,
                name=planet.name,
                english_name=planet.english_name,
                description=planet.description,
                color_primary=planet.color_primary,
                color_secondary=planet.color_secondary,
                atmosphere_color=planet.atmosphere_color,
                orbit_radius=planet.orbit_radius,
                planet_radius=planet.planet_radius,
                orbit_speed=planet.orbit_speed,
                has_ring=planet.has_ring,
                texture_style=planet.texture_style,
                sort_order=planet.sort_order,
                news_count=news_count,
                top_headline=top_item,
                source_names=source_names,
            )
        )
    return result


@router.get("/planets/{slug}/news", response_model=list[NewsItemOut], dependencies=[ViewerDep])
def list_planet_news(
    slug: str,
    date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    db: Session = Depends(get_db),
) -> list[NewsItemOut]:
    planet = db.execute(select(Planet).where(Planet.slug == slug)).scalar_one_or_none()
    if planet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Planet not found")

    target_date = _resolve_target_date(db, date)
    items = (
        db.execute(
            select(NewsItem)
            .where(NewsItem.planet_id == planet.id, NewsItem.digest_date == target_date)
            .order_by(NewsItem.is_read.asc(), desc(NewsItem.hot_score), desc(NewsItem.id))
        )
        .scalars()
        .all()
    )
    return [_serialize_news_item(item, planet) for item in items]


@router.get("/search", response_model=list[NewsItemOut], dependencies=[ViewerDep])
def search_news(
    q: str = Query(..., min_length=1, max_length=100),
    date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    db: Session = Depends(get_db),
) -> list[NewsItemOut]:
    keyword = f"%{q.strip()}%"
    stmt = (
        select(NewsItem, Planet)
        .join(Planet, NewsItem.planet_id == Planet.id)
        .where(
            or_(
                NewsItem.title_zh.ilike(keyword),
                NewsItem.original_title.ilike(keyword),
                NewsItem.summary_zh.ilike(keyword),
                NewsItem.tags_json.ilike(keyword),
                NewsItem.source_name.ilike(keyword),
            )
        )
    )
    if date:
        stmt = stmt.where(NewsItem.digest_date == date)

    rows = db.execute(
        stmt.order_by(desc(NewsItem.digest_date), desc(NewsItem.hot_score)).limit(40)
    ).all()
    return [_serialize_news_item(item, planet) for item, planet in rows]


def _compute_video_status(
    item: NewsItem, video_url: str | None
) -> Literal["ready", "downloading", "none"]:
    if (item.content_type or "article") != "video":
        return "none"
    if video_url:
        return "ready"
    if is_video_downloading(item.id):
        return "downloading"
    return "none"


@router.get("/news/{item_id}/detail", response_model=NewsDetailOut, dependencies=[ViewerDep])
async def get_news_detail(
    item_id: int,
    regenerate: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> NewsDetailOut:
    row = db.execute(
        select(NewsItem, Planet)
        .join(Planet, NewsItem.planet_id == Planet.id)
        .where(NewsItem.id == item_id)
    ).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="News item not found")

    item, planet = row
    if not item.is_read:
        item.is_read = True
        db.commit()
        db.refresh(item)
    try:
        tags = json.loads(item.tags_json) if item.tags_json else []
        if not isinstance(tags, list):
            tags = []
    except json.JSONDecodeError:
        tags = []

    storage = get_storage()
    has_cached = bool(
        item.detail_md
        and item.md_path
        and not is_anti_bot_verification_page(item.detail_md or "")
    )
    if has_cached and not regenerate:
        cached_video_path = item.video_path
        cached_video_url: str | None = None
        if cached_video_path:
            try:
                rel_video = normalize_rel_path(cached_video_path)
            except ValueError:
                rel_video = None
            if rel_video and await storage.exists(rel_video):
                cached_video_url = build_media_url(rel_video)
        if (item.content_type or "article") == "video" and not cached_video_url:
            existing_video = await find_existing_video_path(item)
            if existing_video:
                item.video_path = existing_video
                db.commit()
                db.refresh(item)
                cached_video_path = existing_video
                cached_video_url = build_media_url(existing_video)
            else:
                schedule_video_download(item)
        return NewsDetailOut(
            id=item.id,
            planet_slug=planet.slug,
            planet_name=planet.name,
            digest_date=item.digest_date,
            source_name=item.source_name,
            url=item.url,
            original_title=item.original_title,
            title_zh=item.title_zh,
            summary_zh=item.summary_zh,
            hot_score=item.hot_score,
            tags=[str(t) for t in tags],
            detail_md=rewrite_markdown_media_urls(item.detail_md, item.md_path),
            md_path=item.md_path,
            content_type=item.content_type or "article",
            video_path=cached_video_path,
            video_url=cached_video_url,
            video_status=_compute_video_status(item, cached_video_url),
            ai_generated=True,
            cached=True,
            is_read=bool(item.is_read),
        )

    detail_md, md_path, ai_generated, video_path = await generate_detailed_markdown(item, planet)
    if md_path:
        item.detail_md = detail_md
        item.md_path = md_path
        item.video_path = video_path
        db.commit()
        db.refresh(item)

    video_url = build_media_url(video_path) if video_path else None
    return NewsDetailOut(
        id=item.id,
        planet_slug=planet.slug,
        planet_name=planet.name,
        digest_date=item.digest_date,
        source_name=item.source_name,
        url=item.url,
        original_title=item.original_title,
        title_zh=item.title_zh,
        summary_zh=item.summary_zh,
        hot_score=item.hot_score,
        tags=[str(t) for t in tags],
        detail_md=rewrite_markdown_media_urls(detail_md, md_path),
        md_path=md_path or None,
        content_type=item.content_type or "article",
        video_path=video_path,
        video_url=video_url,
        video_status=_compute_video_status(item, video_url),
        ai_generated=ai_generated,
        cached=False,
        is_read=bool(item.is_read),
    )


ALLOWED_MEDIA_EXTENSIONS = {
    ".mp4",
    ".webm",
    ".mov",
    ".m4v",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".svg",
}


@router.api_route("/media/file", methods=["GET", "HEAD"], dependencies=[ViewerDep])
async def get_media_file(
    request: Request,
    path: str = Query(..., min_length=1),
):
    try:
        rel_path = normalize_rel_path(path)
    except ValueError as exc:
        msg = str(exc)
        if "Absolute path" in msg or "traversal" in msg.lower():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from exc
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid media path") from exc

    if not rel_path:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid media path")

    if Path(rel_path).suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unsupported media type")

    storage = get_storage()
    meta = await storage.stat(rel_path)
    if meta is None or meta.mime_type == "inode/directory":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media file not found")

    media_type = meta.mime_type or mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
    file_size = meta.size
    is_image = media_type.startswith("image/")
    cache_control = (
        "private, max-age=604800, immutable" if is_image else "private, max-age=86400"
    )
    common_headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "Cache-Control": cache_control,
    }
    if meta.etag:
        common_headers["ETag"] = meta.etag

    if_none_match = request.headers.get("if-none-match")
    if if_none_match and meta.etag and if_none_match.strip() == meta.etag:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers=common_headers,
        )

    if request.method == "HEAD":
        return Response(
            status_code=status.HTTP_200_OK,
            headers={**common_headers, "Content-Length": str(file_size)},
            media_type=media_type,
        )

    range_header = request.headers.get("range")

    if range_header:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not match or (not match.group(1) and not match.group(2)):
            return Response(
                status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        start_str, end_str = match.group(1), match.group(2)
        if not start_str:
            suffix_len = int(end_str)
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1

        end = min(end, file_size - 1)
        if start >= file_size or start > end:
            return Response(
                status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        if media_type.startswith("video/"):
            max_chunk = max(1, min(settings.video_range_chunk_bytes, 2 * 1024 * 1024))
            if not end_str or (end - start + 1) > max_chunk:
                end = min(end, start + max_chunk - 1)

        content_length = end - start + 1
        headers = {
            **common_headers,
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(content_length),
        }
        return StreamingResponse(
            storage.iter_range(rel_path, start, end),
            status_code=status.HTTP_206_PARTIAL_CONTENT,
            headers=headers,
            media_type=media_type,
        )

    if file_size == 0:
        return Response(
            content=b"",
            status_code=status.HTTP_200_OK,
            headers={**common_headers, "Content-Length": "0"},
            media_type=media_type,
        )

    return StreamingResponse(
        storage.iter_range(rel_path, 0, file_size - 1),
        status_code=status.HTTP_200_OK,
        headers={**common_headers, "Content-Length": str(file_size)},
        media_type=media_type,
    )


@router.get("/status", dependencies=[ViewerDep])
def get_status(db: Session = Depends(get_db)) -> dict:
    latest_run = db.execute(
        select(FetchRun).order_by(desc(FetchRun.id)).limit(1)
    ).scalar_one_or_none()

    run_out = (
        FetchRunOut(
            id=latest_run.id,
            digest_date=latest_run.digest_date,
            trigger_type=latest_run.trigger_type,
            status=latest_run.status,
            raw_count=latest_run.raw_count,
            saved_count=latest_run.saved_count,
            ai_used=latest_run.ai_used,
            error_message=latest_run.error_message,
            started_at=latest_run.started_at,
            finished_at=latest_run.finished_at,
        )
        if latest_run
        else None
    )

    hours_str = "、".join(
        f"{h:02d}:{settings.daily_fetch_minute:02d}" for h in settings.parsed_daily_fetch_hours
    )
    schedule_display = (
        f"每日 {hours_str} ({settings.scheduler_timezone})"
        if settings.scheduler_enabled
        else "已暂停"
    )
    return {
        "is_running": is_pipeline_running(),
        "cooldown_remaining_seconds": cooldown_remaining_seconds(),
        "ai_enabled": settings.ai_enabled,
        "scheduler_enabled": settings.scheduler_enabled,
        "schedule": schedule_display,
        "latest_run": run_out,
        "cookie_alerts": list_cookie_alerts(),
    }


@router.post("/refresh", response_model=RefreshResponse, dependencies=[AdminDep])
async def trigger_refresh(
    payload: RefreshRequest | None = None,
    db: Session = Depends(get_db),
) -> RefreshResponse:
    req = payload or RefreshRequest()
    target_slug = (req.planet_slug or "").strip() or None
    target_planet: Planet | None = None
    if target_slug:
        target_planet = db.execute(
            select(Planet).where(Planet.slug == target_slug)
        ).scalar_one_or_none()
        if target_planet is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Planet not found",
            )

    if is_pipeline_running():
        return RefreshResponse(status="busy", message="抓取任务正在后台进行中，请稍候。")

    if not req.force:
        rem = cooldown_remaining_seconds(target_slug)
        if rem > 0:
            return RefreshResponse(
                status="cooldown",
                message=f"刷新冷却中，请在 {rem} 秒后再试。",
            )

    # Run asynchronously so Cloudflare's 100s HTTP proxy timeout is never hit
    asyncio.create_task(
        run_daily_fetch(
            trigger_type="manual",
            use_ai=req.use_ai,
            force=req.force,
            planet_slug=target_slug,
        )
    )
    if target_planet is not None:
        message = f"已触发「{target_planet.name}」后台采集，完成后将自动更新。"
    else:
        message = "已触发后台抓取与 AI 精选，完成后星系将自动更新。"
    return RefreshResponse(
        status="started",
        message=message,
    )


@router.get("/data/config", response_model=DataConfigOut, dependencies=[ViewerDep])
def get_data_board_config() -> DataConfigOut:
    return get_data_config()


@router.get("/data/content", response_model=DataContentOut, dependencies=[ViewerDep])
async def get_data_board_content(
    source: str = Query(..., min_length=1, max_length=64),
    category: str = Query(..., min_length=1, max_length=64),
    region: str | None = Query(default=None, max_length=64),
    date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
) -> DataContentOut:
    target_date = date or current_digest_date()
    try:
        return await read_data_content(source, category, target_date, region_id=region)
    except DataTabNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/data/refresh", response_model=DataContentOut, dependencies=[AdminDep])
async def refresh_data_board_content(payload: DataRefreshRequest) -> DataContentOut:
    target_date = payload.date or current_digest_date()
    try:
        return await refresh_data_content(
            payload.source_id,
            payload.category_id,
            target_date,
            region_id=payload.region_id,
        )
    except DataTabNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (DataProviderError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch upstream data: {exc}",
        ) from exc
