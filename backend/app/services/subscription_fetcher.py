from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import feedparser
import httpx
from bs4 import BeautifulSoup

from app.config import settings
from app.models import NewsSource
from app.services.cookie_store import build_ytdlp_cookie_args, load_httpx_cookies
from app.services.fetcher import (
    RawNewsCandidate,
    _parse_date,
    clean_html_text,
    compute_url_hash,
    normalize_url,
)
from app.services.douyin_fetcher import (
    fetch_douyin_user_timeline,
    is_douyin_url,
)
from app.services.instagram_fetcher import (
    fetch_instagram_user_timeline,
    is_instagram_url,
)
from app.services.source_loader import is_safe_http_url
from app.services.x_fetcher import (
    extract_x_screen_name,
    fetch_x_user_timeline,
    is_x_url,
)
from app.services.xhs_fetcher import (
    fetch_xhs_user_timeline,
    is_xhs_url,
)

logger = logging.getLogger(__name__)

VIDEO_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "bilibili.com",
    "b23.tv",
    "douyin.com",
    "tiktok.com",
)


def is_within_recent_two_days(
    published_at: datetime | None,
    tz_name: str,
    reference_date: str | None = None,
) -> bool:
    """Return True iff published_at falls on today or yesterday in tz_name."""
    if published_at is None:
        return False

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc

    if published_at.tzinfo is None:
        local_dt = published_at.replace(tzinfo=timezone.utc).astimezone(tz)
    else:
        local_dt = published_at.astimezone(tz)

    if reference_date:
        try:
            today_date = date.fromisoformat(reference_date)
        except ValueError:
            today_date = datetime.now(tz).date()
    else:
        today_date = datetime.now(tz).date()

    yesterday_date = today_date - timedelta(days=1)
    return yesterday_date <= local_dt.date() <= today_date


_RT_PREFIX_RE = re.compile(r"^(?:\s*rt(?:\s+@[A-Za-z0-9_]+)?\s*:\s*)+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+")
_MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")
_NON_CONTENT_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _strip_noise_for_subscription(text: str) -> str:
    """Strip RT prefixes, URLs, @mentions, and non-alphanumeric/CJK noise."""
    cleaned = _RT_PREFIX_RE.sub("", text or "")
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _MENTION_RE.sub("", cleaned)
    cleaned = _NON_CONTENT_RE.sub("", cleaned)
    return cleaned


def is_meaningful_subscription_item(
    title: str,
    excerpt: str = "",
    content_type: str = "article",
) -> bool:
    """Return True if a subscription item has enough substantive content."""
    if (content_type or "").strip().lower() == "video":
        return True
    cleaned = _strip_noise_for_subscription(title) + _strip_noise_for_subscription(excerpt)
    cjk_count = len(_CJK_CHAR_RE.findall(cleaned))
    return cjk_count >= 4 or len(cleaned) >= 12


def compute_content_fingerprint(title: str, excerpt: str = "") -> str:
    """Compute a normalized SHA-256 fingerprint for content-level deduplication."""
    t = title or ""
    e = excerpt or ""
    primary = e if len(e) > len(t) else t
    cleaned = _strip_noise_for_subscription(primary).lower()
    if len(cleaned) < 8:
        return ""
    return hashlib.sha256(cleaned[:120].encode("utf-8")).hexdigest()


def _is_video_host(url: str) -> bool:
    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in VIDEO_DOMAINS)


def detect_content_type(
    url: str,
    source_type: str = "",
    entry: dict[str, Any] | None = None,
) -> str:
    """Detect whether an item is 'video' or 'article'."""
    if source_type.lower().strip() == "subscription_video":
        return "video"

    if _is_video_host(url):
        return "video"

    if isinstance(entry, dict):
        for list_key in ("enclosures", "links"):
            items = entry.get(list_key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        mime = str(item.get("type", "")).lower()
                        if mime.startswith("video/"):
                            return "video"

    return "article"


def _parse_ytdlp_published_at(info: dict[str, Any]) -> datetime | None:
    for ts_key in ("timestamp", "release_timestamp"):
        ts = info.get(ts_key)
        if isinstance(ts, (int, float)) and ts > 0:
            try:
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                pass

    upload_date = str(info.get("upload_date") or "").strip()
    if re.fullmatch(r"\d{8}", upload_date):
        try:
            return datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _parse_flexible_datetime(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    try:
        iso_text = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


async def _try_youtube_channel_rss(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate] | None:
    """Fast path for YouTube channel URLs using official Atom feed."""
    try:
        parsed = urlparse(source.url)
        host = (parsed.hostname or "").lower()
        if "youtube.com" not in host:
            return None

        channel_id = ""
        m = re.search(r"/channel/(UC[A-Za-z0-9_-]{20,})", parsed.path)
        if m:
            channel_id = m.group(1)
        elif parsed.path.startswith("/@") or "/c/" in parsed.path or "/user/" in parsed.path:
            cookies = load_httpx_cookies(source.url, source.name)
            resp = await client.get(source.url, cookies=cookies)
            if resp.status_code == 200:
                m_cid = re.search(r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{20,})"', resp.text)
                if not m_cid:
                    m_cid = re.search(r'feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]{20,})', resp.text)
                if m_cid:
                    channel_id = m_cid.group(1)

        if not channel_id:
            return None

        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        return await fetch_subscription_feed(
            client,
            source,
            planet_slug,
            planet_name,
            feed_url=rss_url,
            force_content_type="video",
        )
    except Exception as exc:
        logger.debug("YouTube RSS fast path failed for %s: %s", source.url, exc)
        return None


async def fetch_subscription_video(
    client: httpx.AsyncClient | None,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    if client is not None:
        yt_rss_results = await _try_youtube_channel_rss(client, source, planet_slug, planet_name)
        if yt_rss_results is not None:
            return yt_rss_results

    if is_douyin_url(source.url):
        return await fetch_douyin_user_timeline(source, planet_slug, planet_name)

    if is_xhs_url(source.url):
        return await fetch_xhs_user_timeline(source, planet_slug, planet_name)

    ytdlp_exe = shutil.which(settings.ytdlp_bin)
    if not ytdlp_exe:
        logger.warning("yt-dlp executable not found (%s); skipping video subscription %s", settings.ytdlp_bin, source.name)
        return []

    cmd = [
        ytdlp_exe,
        "--flat-playlist",
        "--dump-json",
        "--playlist-end",
        str(max(1, source.max_items)),
        *build_ytdlp_cookie_args(source.url, source.name),
        source.url,
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=60,
        )
    except Exception as exc:
        logger.warning("yt-dlp flat-playlist failed for %s: %s", source.url, exc)
        return []

    if proc.returncode != 0 and not stdout_bytes:
        err = stderr_bytes.decode("utf-8", errors="ignore")[:240]
        logger.warning("yt-dlp returned %s for %s: %s", proc.returncode, source.url, err)
        return []

    results: list[RawNewsCandidate] = []
    for idx, line in enumerate(stdout_bytes.decode("utf-8", errors="ignore").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            info = json.loads(line)
        except json.JSONDecodeError:
            continue

        pub_dt = _parse_ytdlp_published_at(info)
        if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
            continue

        raw_url = str(info.get("webpage_url") or info.get("url") or "").strip()
        if not raw_url.startswith("http") and info.get("id"):
            if "youtube.com" in source.url or "youtu.be" in source.url:
                raw_url = f"https://www.youtube.com/watch?v={info['id']}"
        if not is_safe_http_url(raw_url):
            continue

        norm_url = normalize_url(raw_url)
        title = clean_html_text(str(info.get("title") or ""), max_len=240)
        if not title:
            continue
        excerpt = clean_html_text(str(info.get("description") or ""), max_len=360)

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
                base_score=max(50, 88 - idx * 3),
                content_type="video",
            )
        )
        if len(results) >= source.max_items:
            break

    return results


async def fetch_subscription_feed(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
    feed_url: str | None = None,
    force_content_type: str | None = None,
) -> list[RawNewsCandidate]:
    target_url = feed_url or source.url
    cookies = load_httpx_cookies(target_url, source.name)
    resp = await client.get(target_url, cookies=cookies)
    resp.raise_for_status()

    parsed = feedparser.parse(resp.text)
    results: list[RawNewsCandidate] = []

    for idx, entry in enumerate(parsed.entries[: source.max_items]):
        pub_dt = _parse_date(entry)
        if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
            continue

        link = str(entry.get("link", "")).strip()
        title = clean_html_text(str(entry.get("title", "")), max_len=240)
        if not title or not is_safe_http_url(link):
            continue

        norm_url = normalize_url(link)
        excerpt_raw = entry.get("summary") or entry.get("description") or ""
        excerpt = clean_html_text(str(excerpt_raw), max_len=360)
        entry_dict = dict(entry) if hasattr(entry, "keys") else None
        ctype = force_content_type or detect_content_type(norm_url, source.source_type, entry_dict)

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
                base_score=max(45, 86 - idx * 3),
                content_type=ctype,
            )
        )
    return results


def is_wechat_album_url(url: str) -> bool:
    """Return True iff url points to a WeChat Official Account album page."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return host == "mp.weixin.qq.com" and parsed.path.startswith("/mp/appmsgalbum")


def _build_wechat_album_json_url(url: str, count: int) -> str:
    """Rebuild a WeChat album URL into its getalbum JSON endpoint."""
    parsed = urlparse(url.strip())
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    params["action"] = "getalbum"
    params["f"] = "json"
    params["count"] = str(max(10, min(count, 30)))
    return urlunparse(parsed._replace(query=urlencode(params), fragment=""))


async def fetch_wechat_album(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    """Fetch recent articles from a WeChat Official Account album JSON endpoint."""
    json_url = _build_wechat_album_json_url(source.url, source.max_items)
    cookies = load_httpx_cookies(source.url, source.name)
    resp = await client.get(json_url, cookies=cookies)
    resp.raise_for_status()

    try:
        payload = resp.json()
    except ValueError as exc:
        logger.warning("WeChat album returned non-JSON for %s: %s", source.url, exc)
        return []

    if not isinstance(payload, dict):
        logger.warning("WeChat album returned unexpected payload for %s", source.url)
        return []

    base_resp = payload.get("base_resp")
    if isinstance(base_resp, dict) and base_resp.get("ret") not in (0, None):
        logger.warning(
            "WeChat album API error for %s: ret=%s errmsg=%s",
            source.url,
            base_resp.get("ret"),
            base_resp.get("errmsg"),
        )
        return []

    article_list = (payload.get("getalbum_resp") or {}).get("article_list")
    if isinstance(article_list, dict):
        article_list = [article_list]
    if not isinstance(article_list, list):
        return []

    results: list[RawNewsCandidate] = []
    seen_hashes: set[str] = set()
    for idx, item in enumerate(article_list):
        if not isinstance(item, dict):
            continue

        raw_ct = item.get("create_time")
        ts: int | None = None
        if isinstance(raw_ct, int) and not isinstance(raw_ct, bool):
            ts = raw_ct
        elif isinstance(raw_ct, str) and raw_ct.strip().isdigit():
            ts = int(raw_ct.strip())
        if ts is None or ts <= 0:
            continue

        try:
            pub_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            continue

        if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
            continue

        title = clean_html_text(str(item.get("title") or ""), max_len=240)
        if not title:
            continue

        raw_url = str(item.get("url") or "").strip()
        if raw_url.startswith("http://mp.weixin.qq.com/"):
            raw_url = "https://" + raw_url[len("http://") :]
        if not is_safe_http_url(raw_url):
            continue

        norm_url = normalize_url(raw_url)
        url_hash = compute_url_hash(norm_url)
        if url_hash in seen_hashes:
            continue
        seen_hashes.add(url_hash)

        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=norm_url,
                url_hash=url_hash,
                title=title,
                excerpt="",
                published_at=pub_dt,
                base_score=max(45, 86 - idx * 3),
                content_type="article",
            )
        )
        if len(results) >= source.max_items:
            break

    return results


async def fetch_subscription_auto(
    client: httpx.AsyncClient,
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    if is_x_url(source.url):
        x_items = await fetch_x_user_timeline(source, planet_slug, planet_name)
        if x_items:
            return x_items

        bridge_base = settings.x_rss_bridge_base.strip().rstrip("/")
        screen_name = extract_x_screen_name(source.url)
        if bridge_base and screen_name:
            rss_url = f"{bridge_base}/{screen_name}/rss"
            try:
                return await fetch_subscription_feed(
                    client,
                    source,
                    planet_slug,
                    planet_name,
                    feed_url=rss_url,
                )
            except Exception as exc:
                logger.debug("X RSS bridge fallback failed for %s: %s", rss_url, exc)
        return []

    if is_instagram_url(source.url):
        return await fetch_instagram_user_timeline(source, planet_slug, planet_name)

    if is_douyin_url(source.url):
        return await fetch_douyin_user_timeline(source, planet_slug, planet_name)

    if is_xhs_url(source.url):
        return await fetch_xhs_user_timeline(source, planet_slug, planet_name)

    if is_wechat_album_url(source.url):
        return await fetch_wechat_album(client, source, planet_slug, planet_name)

    if detect_content_type(source.url, source.source_type) == "video":
        return await fetch_subscription_video(client, source, planet_slug, planet_name)

    parsed_url = urlparse(source.url.lower())
    if parsed_url.path.endswith((".xml", ".rss", ".atom")) or "/rss" in parsed_url.path or "/feed" in parsed_url.path:
        try:
            return await fetch_subscription_feed(client, source, planet_slug, planet_name)
        except Exception:
            pass

    cookies = load_httpx_cookies(source.url, source.name)
    resp = await client.get(source.url, cookies=cookies)
    resp.raise_for_status()

    ctype_header = resp.headers.get("content-type", "").lower()
    if any(tok in ctype_header for tok in ("xml", "rss", "atom")):
        parsed = feedparser.parse(resp.text)
        if parsed.entries:
            results: list[RawNewsCandidate] = []
            for idx, entry in enumerate(parsed.entries[: source.max_items]):
                pub_dt = _parse_date(entry)
                if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
                    continue
                link = str(entry.get("link", "")).strip()
                title = clean_html_text(str(entry.get("title", "")), max_len=240)
                if not title or not is_safe_http_url(link):
                    continue
                norm_url = normalize_url(link)
                excerpt_raw = entry.get("summary") or entry.get("description") or ""
                excerpt = clean_html_text(str(excerpt_raw), max_len=360)
                entry_dict = dict(entry) if hasattr(entry, "keys") else None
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
                        base_score=max(45, 86 - idx * 3),
                        content_type=detect_content_type(norm_url, source.source_type, entry_dict),
                    )
                )
            return results

    soup = BeautifulSoup(resp.text, "html.parser")

    # Probe RSS / Atom <link rel="alternate" type="application/rss+xml|atom+xml">
    for link_el in soup.find_all("link", href=True):
        rel_val = link_el.get("rel") or []
        rel_str = " ".join(rel_val).lower() if isinstance(rel_val, list) else str(rel_val).lower()
        link_type = str(link_el.get("type", "")).lower()
        if "alternate" in rel_str and any(k in link_type for k in ("rss", "atom", "xml")):
            alt_url = urljoin(source.url, str(link_el["href"]).strip())
            if is_safe_http_url(alt_url):
                try:
                    return await fetch_subscription_feed(client, source, planet_slug, planet_name, feed_url=alt_url)
                except Exception:
                    pass

    # Fallback: extract article links with detectable publish dates
    page_pub_dt: datetime | None = None
    for meta_sel in (
        'meta[property="article:published_time"]',
        'meta[name="publishdate"]',
        'meta[name="pubdate"]',
        'meta[name="date"]',
    ):
        meta_el = soup.select_one(meta_sel)
        if meta_el and meta_el.get("content"):
            page_pub_dt = _parse_flexible_datetime(str(meta_el["content"]))
            if page_pub_dt:
                break

    results = []
    seen: set[str] = set()
    for el in soup.select("article a[href], h2 a[href], h3 a[href]"):
        href = str(el.get("href") or "").strip()
        title = clean_html_text(el.get_text(" ", strip=True), max_len=220)
        if not href or len(title) < 8:
            continue
        full_url = normalize_url(urljoin(source.url, href))
        if not is_safe_http_url(full_url) or full_url in seen:
            continue
        seen.add(full_url)

        pub_dt: datetime | None = None
        parent = el.find_parent(["article", "li", "div", "section"])
        if parent:
            time_el = parent.find("time")
            if time_el:
                pub_dt = _parse_flexible_datetime(str(time_el.get("datetime") or time_el.get_text(" ", strip=True)))
        if pub_dt is None:
            pub_dt = _parse_flexible_datetime(full_url) or page_pub_dt

        if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
            continue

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
                published_at=pub_dt,
                base_score=72,
                content_type=detect_content_type(full_url, source.source_type),
            )
        )
        if len(results) >= source.max_items:
            break

    return results
