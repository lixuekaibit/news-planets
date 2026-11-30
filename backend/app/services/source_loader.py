from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlparse

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import NewsSource, Planet

logger = logging.getLogger(__name__)


def is_safe_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    except ValueError:
        return False


def _sync_planet_sources(
    db: Session,
    planet: Planet,
    sources_cfg: list[dict],
    default_type: str = "rss",
    default_max_items: int = 12,
) -> None:
    existing_by_url = {src.url: src for src in planet.sources}
    seen_urls: set[str] = set()

    for src_cfg in sources_cfg or []:
        if not isinstance(src_cfg, dict):
            continue
        src_url = str(src_cfg.get("url", "")).strip()
        if not is_safe_http_url(src_url):
            logger.warning("Skipping unsafe source URL: %s", src_url)
            continue

        seen_urls.add(src_url)
        src = existing_by_url.get(src_url)
        if src is None:
            src = NewsSource(
                planet_id=planet.id,
                name=str(src_cfg.get("name", src_url)),
                source_type=str(src_cfg.get("type", default_type)),
                url=src_url,
                max_items=int(src_cfg.get("max_items", default_max_items)),
                enabled=bool(src_cfg.get("enabled", True)),
            )
            db.add(src)
        else:
            src.name = str(src_cfg.get("name", src.name))
            src.source_type = str(src_cfg.get("type", src.source_type or default_type))
            src.max_items = int(src_cfg.get("max_items", src.max_items or default_max_items))
            src.enabled = bool(src_cfg.get("enabled", True))

    for url, old_src in existing_by_url.items():
        if url not in seen_urls:
            old_src.enabled = False


def sync_sources_from_yaml(
    db: Session,
    config_path: str | None = None,
    subscriptions_path: str | None = None,
) -> int:
    path = Path(config_path or settings.sources_config_path)
    if not path.exists():
        logger.warning("Sources config file not found: %s", path)
        return 0

    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    planets_cfg = data.get("planets", [])
    synced_planets = 0
    configured_slugs: set[str] = set()

    for item in planets_cfg:
        slug = str(item.get("slug", "")).strip()
        if not slug:
            continue
        configured_slugs.add(slug)

        planet = db.execute(select(Planet).where(Planet.slug == slug)).scalar_one_or_none()
        if planet is None:
            planet = Planet(slug=slug, name=item.get("name", slug), english_name=item.get("english_name", slug))
            db.add(planet)

        planet.name = str(item.get("name", slug))
        planet.english_name = str(item.get("english_name", slug))
        planet.description = str(item.get("description", ""))
        planet.color_primary = str(item.get("color_primary", "#38bdf8"))
        planet.color_secondary = str(item.get("color_secondary", "#4f46e5"))
        planet.atmosphere_color = str(item.get("atmosphere_color", "#60a5fa"))
        planet.orbit_radius = float(item.get("orbit_radius", 8.0))
        planet.planet_radius = float(item.get("planet_radius", 1.0))
        planet.orbit_speed = float(item.get("orbit_speed", 0.15))
        planet.has_ring = bool(item.get("has_ring", False))
        planet.texture_style = str(item.get("texture_style", "gas_bands"))
        planet.sort_order = int(item.get("sort_order", synced_planets + 1))

        db.flush()
        _sync_planet_sources(db, planet, item.get("sources", []), default_type="rss", default_max_items=12)
        synced_planets += 1

    # Merge subscriptions.yaml into the "subscriptions" planet if present
    sub_path = Path(subscriptions_path or settings.subscriptions_config_path)
    if sub_path.exists():
        with sub_path.open("r", encoding="utf-8") as f:
            sub_data = yaml.safe_load(f) or {}
        subs_cfg = sub_data.get("subscriptions", []) or []
        sub_planet = db.execute(select(Planet).where(Planet.slug == "subscriptions")).scalar_one_or_none()
        if sub_planet is not None:
            _sync_planet_sources(
                db,
                sub_planet,
                subs_cfg,
                default_type="subscription_auto",
                default_max_items=10,
            )

    # Remove planets that were deleted from sources.yaml
    if configured_slugs:
        stale_planets = (
            db.execute(select(Planet).where(Planet.slug.not_in(configured_slugs)))
            .scalars()
            .all()
        )
        for stale in stale_planets:
            db.delete(stale)

    db.commit()
    return synced_planets
