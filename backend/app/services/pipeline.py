from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.database import SessionLocal
from app.models import FetchRun, NewsItem, Planet
from app.services.ai_processor import curate_planet_news
from app.services.article_summarizer import schedule_pregen_for_items
from app.services.fetcher import RawNewsCandidate, create_http_client, fetch_source
from app.services.source_loader import sync_sources_from_yaml
from app.services.subscription_fetcher import (
    compute_content_fingerprint,
    is_meaningful_subscription_item,
    is_within_recent_two_days,
)

logger = logging.getLogger(__name__)

_ALL_SCOPE = "__all__"
_PREGEN_PLANET_SLUGS = {"subscriptions"}

_pipeline_lock = asyncio.Lock()
_last_run_monotonic_by_scope: dict[str, float] = {}


def _cooldown_scope(planet_slug: str | None = None) -> str:
    slug = (planet_slug or "").strip()
    return slug or _ALL_SCOPE


def current_digest_date() -> str:
    try:
        tz = ZoneInfo(settings.scheduler_timezone)
    except Exception:
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d")


def cooldown_remaining_seconds(planet_slug: str | None = None) -> int:
    scope = _cooldown_scope(planet_slug)
    last_run = _last_run_monotonic_by_scope.get(scope, 0.0)
    if last_run <= 0:
        return 0
    elapsed = time.monotonic() - last_run
    remaining = settings.refresh_cooldown_seconds - elapsed
    return max(0, int(remaining))


def is_pipeline_running() -> bool:
    return _pipeline_lock.locked()


async def run_daily_fetch(
    trigger_type: str = "manual",
    use_ai: bool = True,
    force: bool = False,
    planet_slug: str | None = None,
) -> tuple[str, str, FetchRun | None]:
    target_slug = (planet_slug or "").strip() or None

    if _pipeline_lock.locked():
        return "busy", "抓取任务正在进行中，请稍候。", None

    if not force and trigger_type == "manual":
        rem = cooldown_remaining_seconds(target_slug)
        if rem > 0:
            return "cooldown", f"刷新冷却中，请在 {rem} 秒后再试。", None

    run_trigger = f"{trigger_type}:{target_slug}"[:32] if target_slug else trigger_type[:32]

    async with _pipeline_lock:
        digest_date = current_digest_date()
        db: Session = SessionLocal()
        run = FetchRun(
            digest_date=digest_date,
            trigger_type=run_trigger,
            status="running",
            started_at=datetime.now(timezone.utc),
        )
        try:
            sync_sources_from_yaml(db)
            db.add(run)
            db.commit()
            db.refresh(run)

            planet_stmt = select(Planet).options(selectinload(Planet.sources))
            if target_slug:
                planet_stmt = planet_stmt.where(Planet.slug == target_slug)
            planets = (
                db.execute(planet_stmt.order_by(Planet.sort_order.asc()))
                .scalars()
                .all()
            )

            existing_hashes = set(
                db.execute(select(NewsItem.url_hash)).scalars().all()
            )

            total_raw = 0
            total_saved = 0
            any_ai_used = False

            async with create_http_client() as client:
                for planet in planets:
                    enabled_sources = [s for s in planet.sources if s.enabled]
                    if not enabled_sources:
                        continue

                    source_results = await asyncio.gather(
                        *[
                            fetch_source(client, src, planet.slug, planet.name)
                            for src in enabled_sources
                        ]
                    )

                    # Deduplicate within batch and against already-saved items
                    fresh_candidates: list[RawNewsCandidate] = []
                    batch_seen: set[str] = set()
                    existing_fingerprints: set[str] = set()
                    batch_fingerprints: set[str] = set()
                    if planet.slug == "subscriptions":
                        existing_rows = db.execute(
                            select(NewsItem.original_title, NewsItem.raw_excerpt).where(
                                NewsItem.planet_id == planet.id
                            )
                        ).all()
                        for orig_title, raw_exc in existing_rows:
                            fp = compute_content_fingerprint(orig_title or "", raw_exc or "")
                            if fp:
                                existing_fingerprints.add(fp)

                    for batch in source_results:
                        total_raw += len(batch)
                        for cand in batch:
                            if planet.slug == "subscriptions":
                                if not is_within_recent_two_days(
                                    cand.published_at, settings.scheduler_timezone, digest_date
                                ):
                                    continue
                                if not is_meaningful_subscription_item(
                                    cand.title, cand.excerpt, cand.content_type
                                ):
                                    continue
                            if cand.url_hash in existing_hashes or cand.url_hash in batch_seen:
                                continue
                            fp = ""
                            if planet.slug == "subscriptions":
                                fp = compute_content_fingerprint(cand.title, cand.excerpt)
                                if fp and (fp in existing_fingerprints or fp in batch_fingerprints):
                                    continue
                            batch_seen.add(cand.url_hash)
                            if fp:
                                batch_fingerprints.add(fp)
                            fresh_candidates.append(cand)

                    if fresh_candidates:
                        curated_items, ai_used = await curate_planet_news(
                            planet_name=planet.name,
                            planet_description=planet.description,
                            candidates=fresh_candidates,
                            use_ai=use_ai,
                            keep_all=(planet.slug == "subscriptions"),
                        )
                        if ai_used:
                            any_ai_used = True

                        for curated in curated_items:
                            c = curated.candidate
                            item = NewsItem(
                                planet_id=planet.id,
                                digest_date=digest_date,
                                source_name=c.source_name,
                                url=c.url,
                                url_hash=c.url_hash,
                                original_title=c.title,
                                title_zh=curated.title_zh,
                                summary_zh=curated.summary_zh,
                                raw_excerpt=c.excerpt,
                                content_type=c.content_type,
                                hot_score=curated.hot_score,
                                tags_json=json.dumps(curated.tags, ensure_ascii=False),
                                ai_processed=curated.ai_processed,
                                published_at=c.published_at,
                            )
                            db.add(item)
                            existing_hashes.add(c.url_hash)
                            if planet.slug == "subscriptions":
                                saved_fp = compute_content_fingerprint(c.title, c.excerpt)
                                if saved_fp:
                                    existing_fingerprints.add(saved_fp)
                            total_saved += 1

                        db.commit()

                    # Backfill AI Chinese translation for any untranslated items on today's digest
                    if use_ai and settings.ai_enabled:
                        untranslated = (
                            db.execute(
                                select(NewsItem)
                                .where(
                                    NewsItem.planet_id == planet.id,
                                    NewsItem.digest_date == digest_date,
                                    NewsItem.ai_processed.is_(False),
                                )
                                .order_by(NewsItem.hot_score.desc(), NewsItem.id.desc())
                            )
                            .scalars()
                            .all()
                        )
                        if untranslated:
                            backfill_candidates = [
                                RawNewsCandidate(
                                    planet_id=planet.id,
                                    planet_slug=planet.slug,
                                    planet_name=planet.name,
                                    source_name=row.source_name,
                                    url=row.url,
                                    url_hash=row.url_hash,
                                    title=row.original_title,
                                    excerpt=row.raw_excerpt or row.summary_zh,
                                    published_at=row.published_at,
                                    base_score=row.hot_score,
                                    content_type=row.content_type,
                                )
                                for row in untranslated
                            ]
                            curated_backfill, backfill_ai_used = await curate_planet_news(
                                planet_name=planet.name,
                                planet_description=planet.description,
                                candidates=backfill_candidates,
                                use_ai=True,
                                max_items=len(backfill_candidates),
                            )
                            if backfill_ai_used:
                                any_ai_used = True
                                by_hash = {row.url_hash: row for row in untranslated}
                                for curated in curated_backfill:
                                    row = by_hash.get(curated.candidate.url_hash)
                                    if row:
                                        row.title_zh = curated.title_zh
                                        row.summary_zh = curated.summary_zh
                                        row.hot_score = curated.hot_score
                                        row.tags_json = json.dumps(curated.tags, ensure_ascii=False)
                                        row.ai_processed = True
                                db.commit()

            run.status = "success"
            run.raw_count = total_raw
            run.saved_count = total_saved
            run.ai_used = any_ai_used
            run.finished_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(run)
            _last_run_monotonic_by_scope[_cooldown_scope(target_slug)] = time.monotonic()

            if target_slug is None or target_slug in _PREGEN_PLANET_SLUGS:
                pending_stmt = (
                    select(NewsItem.id)
                    .join(Planet, NewsItem.planet_id == Planet.id)
                    .where(
                        NewsItem.digest_date == digest_date,
                        Planet.slug.in_(_PREGEN_PLANET_SLUGS),
                        or_(
                            NewsItem.detail_md.is_(None),
                            NewsItem.detail_md == "",
                            NewsItem.md_path.is_(None),
                            NewsItem.md_path == "",
                            and_(
                                NewsItem.content_type == "video",
                                or_(NewsItem.video_path.is_(None), NewsItem.video_path == ""),
                            ),
                        ),
                    )
                    .order_by(NewsItem.hot_score.desc(), NewsItem.id.desc())
                )
                if target_slug:
                    pending_stmt = pending_stmt.where(Planet.slug == target_slug)
                pending_ids = list(db.execute(pending_stmt).scalars().all())
                if pending_ids:
                    scheduled_count = schedule_pregen_for_items(pending_ids)
                    logger.info(
                        "Scheduled background pregen for %d/%d pending items on %s",
                        scheduled_count,
                        len(pending_ids),
                        digest_date,
                    )

            msg = f"抓取完成：采集 {total_raw} 条，新增入库 {total_saved} 条。"
            return "ok", msg, run

        except Exception as exc:
            logger.exception("Daily fetch pipeline failed")
            run.status = "failed"
            run.error_message = str(exc)[:500]
            run.finished_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(run)
            return "error", f"抓取失败：{exc}", run
        finally:
            db.close()
