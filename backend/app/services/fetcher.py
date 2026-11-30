from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import feedparser
import httpx
from bs4 import BeautifulSoup

from app.models import NewsSource
from app.services.source_loader import is_safe_http_url

logger = logging.getLogger(__name__)

USER_AGENT = "NewsPlanetsBot/0.1 (+https://github.com/news-planets)"
TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "fbclid"}


@dataclass
class RawNewsCandidate:
    planet_id: int
    planet_slug: str
    planet_name: str
    source_name: str
    url: str
    url_hash: str
    title: str
    excerpt: str
    published_at: datetime | None
    base_score: int = 50
    content_type: str = "article"


def normalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    cleaned = parsed._replace(query=urlencode(clean_query), fragment="")
    return urlunparse(cleaned)


def compute_url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def clean_html_text(raw: str, max_len: int = 400) -> str:
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _parse_date(entry) -> datetime | None:
    for key in ("published", "updated"):
        raw = entry.get(key)
        if raw:
            try:
                dt = parsedate_to_datetime(raw)
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                pass
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            try:
                return datetime(*st[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return None


async def fetch_rss(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.text)
    results: list[RawNewsCandidate] = []

    for idx, entry in enumerate(parsed.entries[: source.max_items]):
        link = str(entry.get("link", "")).strip()
        title = clean_html_text(str(entry.get("title", "")), max_len=240)
        if not title or not is_safe_http_url(link):
            continue
        norm_url = normalize_url(link)
        excerpt_raw = entry.get("summary") or entry.get("description") or ""
        excerpt = clean_html_text(str(excerpt_raw), max_len=360)
        base_score = max(40, 82 - idx * 3)
        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=norm_url,
                url_hash=compute_url_hash(norm_url),
                title=title,
                excerpt=excerpt,
                published_at=_parse_date(entry),
                base_score=base_score,
            )
        )
    return results


async def fetch_hackernews(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    base = source.url.rstrip("/")
    resp = await client.get(f"{base}/topstories.json")
    resp.raise_for_status()
    story_ids = (resp.json() or [])[: source.max_items]

    async def _get_item(sid: int):
        try:
            r = await client.get(f"{base}/item/{sid}.json")
            r.raise_for_status()
            return r.json()
        except Exception:
            return None

    items = await asyncio.gather(*[_get_item(sid) for sid in story_ids])
    results: list[RawNewsCandidate] = []

    for item in items:
        if not item or item.get("type") != "story":
            continue
        title = clean_html_text(str(item.get("title", "")), max_len=240)
        url = str(item.get("url") or f"https://news.ycombinator.com/item?id={item.get('id')}")
        if not title or not is_safe_http_url(url):
            continue
        norm_url = normalize_url(url)
        score = int(item.get("score") or 0)
        comments = int(item.get("descendants") or 0)
        excerpt = f"Hacker News 热度 {score} 分，{comments} 条讨论。"
        ts = item.get("time")
        pub_dt = datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else None
        base_score = min(98, 50 + int(score / 8) + int(comments / 15))
        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=norm_url,
                url_hash=compute_url_hash(norm_url),
                title=title,
                excerpt=excerpt,
                published_at=pub_dt,
                base_score=base_score,
            )
        )
    return results


async def fetch_github_trending(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    rows = soup.select("article.Box-row")[: source.max_items]
    results: list[RawNewsCandidate] = []

    for idx, row in enumerate(rows):
        link_el = row.select_one("h2 a")
        if not link_el or not link_el.get("href"):
            continue
        repo_path = str(link_el["href"]).strip()
        full_url = normalize_url(urljoin("https://github.com", repo_path))
        if not is_safe_http_url(full_url):
            continue

        repo_name = re.sub(r"\s+", "", link_el.get_text(strip=True))
        desc_el = row.select_one("p")
        desc = clean_html_text(desc_el.get_text(" ", strip=True), max_len=280) if desc_el else ""
        lang_el = row.select_one("[itemprop='programmingLanguage']")
        lang = lang_el.get_text(strip=True) if lang_el else ""
        stars_el = row.select_one("span.d-inline-block.float-sm-right")
        stars_today = stars_el.get_text(" ", strip=True) if stars_el else ""

        meta = " | ".join(part for part in [lang, stars_today] if part)
        excerpt = f"{desc} ({meta})" if desc and meta else (desc or meta)
        base_score = max(55, 92 - idx * 3)

        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=full_url,
                url_hash=compute_url_hash(full_url),
                title=f"GitHub Trending: {repo_name}",
                excerpt=excerpt,
                published_at=datetime.now(timezone.utc),
                base_score=base_score,
            )
        )
    return results


async def fetch_v2ex_hot(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    topics = (resp.json() or [])[: source.max_items]
    results: list[RawNewsCandidate] = []

    for topic in topics:
        title = clean_html_text(str(topic.get("title", "")), max_len=240)
        url = str(topic.get("url", "")).strip()
        if not title or not is_safe_http_url(url):
            continue
        norm_url = normalize_url(url)
        replies = int(topic.get("replies") or 0)
        node_title = (topic.get("node") or {}).get("title") or ""
        content = clean_html_text(str(topic.get("content", "")), max_len=240)
        prefix = f"[{node_title}] " if node_title else ""
        excerpt = f"{prefix}{content} ({replies} 条回复)".strip()
        ts = topic.get("created")
        pub_dt = datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else None
        base_score = min(95, 52 + int(replies / 3))

        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=norm_url,
                url_hash=compute_url_hash(norm_url),
                title=title,
                excerpt=excerpt,
                published_at=pub_dt,
                base_score=base_score,
            )
        )
    return results


async def fetch_html_links(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[RawNewsCandidate] = []
    seen: set[str] = set()

    for el in soup.select("article a, h2 a, h3 a"):
        href = el.get("href")
        title = clean_html_text(el.get_text(" ", strip=True), max_len=220)
        if not href or len(title) < 12:
            continue
        full_url = normalize_url(urljoin(source.url, str(href)))
        if not is_safe_http_url(full_url) or full_url in seen:
            continue
        seen.add(full_url)
        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=full_url,
                url_hash=compute_url_hash(full_url),
                title=title,
                excerpt="",
                published_at=datetime.now(timezone.utc),
                base_score=60,
            )
        )
        if len(results) >= source.max_items:
            break
    return results


async def fetch_source(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    if not is_safe_http_url(source.url):
        logger.warning("Refusing unsafe URL: %s", source.url)
        return []

    try:
        stype = source.source_type.lower().strip()
        if stype == "rss":
            return await fetch_rss(client, source, planet_slug, planet_name)
        if stype == "hackernews":
            return await fetch_hackernews(client, source, planet_slug, planet_name)
        if stype == "github_trending":
            return await fetch_github_trending(client, source, planet_slug, planet_name)
        if stype == "v2ex_hot":
            return await fetch_v2ex_hot(client, source, planet_slug, planet_name)
        if stype == "subscription_video":
            from app.services.subscription_fetcher import fetch_subscription_video

            return await fetch_subscription_video(client, source, planet_slug, planet_name)
        if stype == "subscription_feed":
            from app.services.subscription_fetcher import fetch_subscription_feed

            return await fetch_subscription_feed(client, source, planet_slug, planet_name)
        if stype == "subscription_auto":
            from app.services.subscription_fetcher import fetch_subscription_auto

            return await fetch_subscription_auto(client, source, planet_slug, planet_name)
        return await fetch_html_links(client, source, planet_slug, planet_name)
    except Exception as exc:
        logger.warning("Failed fetching source %s (%s): %s", source.name, source.url, exc)
        return []


def create_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(18.0, connect=8.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
    )
