from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.database import SessionLocal, init_db
from app.routers import api, auth
from app.security import RateLimitMiddleware, SecurityHeadersMiddleware
from app.services.pipeline import run_daily_fetch
from app.services.source_loader import sync_sources_from_yaml
from app.services.storage import get_storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def _scheduled_job() -> None:
    logger.info("Starting scheduled daily news fetch...")
    status_code, msg, _ = await run_daily_fetch(trigger_type="scheduled", use_ai=True, force=True)
    logger.info("Scheduled fetch finished [%s]: %s", status_code, msg)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    db = SessionLocal()
    try:
        count = sync_sources_from_yaml(db)
        logger.info("Synced %d planets from %s", count, settings.sources_config_path)
    finally:
        db.close()

    scheduler: AsyncIOScheduler | None = None
    if settings.scheduler_enabled:
        scheduled_hours = settings.parsed_daily_fetch_hours
        hour_expr = ",".join(str(h) for h in scheduled_hours)
        scheduler = AsyncIOScheduler(timezone=settings.scheduler_timezone)
        scheduler.add_job(
            _scheduled_job,
            CronTrigger(
                hour=hour_expr,
                minute=settings.daily_fetch_minute,
                timezone=settings.scheduler_timezone,
            ),
            id="daily_news_fetch",
            replace_existing=True,
        )
        scheduler.start()
        hours_display = ", ".join(f"{h:02d}:{settings.daily_fetch_minute:02d}" for h in scheduled_hours)
        logger.info(
            "Scheduler started: daily fetch at [%s] (%s)",
            hours_display,
            settings.scheduler_timezone,
        )
    else:
        logger.info("Scheduler disabled (SCHEDULER_ENABLED=false); skipping daily fetch job.")
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        await get_storage().close()


app = FastAPI(
    title="News Planets API",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    RateLimitMiddleware,
    max_requests_per_minute=settings.rate_limit_requests_per_minute,
)

app.include_router(auth.router)
app.include_router(api.router)

# Serve built frontend SPA when available (single-port Cloudflare Tunnel friendly)
_dist_dir = Path(settings.frontend_dist_path)
if _dist_dir.exists() and (_dist_dir / "index.html").exists():
    assets_dir = _dist_dir / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str):
        candidate = (_dist_dir / full_path).resolve()
        if (
            full_path
            and candidate.is_file()
            and str(candidate).startswith(str(_dist_dir.resolve()))
        ):
            return FileResponse(str(candidate))
        return FileResponse(str(_dist_dir / "index.html"))
