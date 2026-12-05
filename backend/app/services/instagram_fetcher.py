from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import settings
from app.models import NewsSource
from app.services.cookie_alerts import clear_cookie_alert, record_cookie_alert
from app.services.cookie_store import load_httpx_cookies
from app.services.douyin_fetcher import netscape_jar_to_playwright_cookies
from app.services.fetcher import (
    RawNewsCandidate,
    clean_html_text,
    compute_url_hash,
    normalize_url,
)

logger = logging.getLogger(__name__)

_IG_PLAYWRIGHT_SEMAPHORE = asyncio.Semaphore(1)

IG_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

IG_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": IG_BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

_IG_HOSTS = ("instagram.com",)
_RESERVED_PATHS = {
    "p",
    "reel",
    "reels",
    "stories",
    "explore",
    "accounts",
    "direct",
    "tv",
    "tags",
    "locations",
    "about",
    "developer",
    "legal",
    "api",
    "graphql",
    "static",
}


def is_instagram_url(url: str) -> bool:
    """Return True if url points to instagram.com or any subdomain."""
    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _IG_HOSTS)


def extract_instagram_username(url: str) -> str | None:
    """Extract Instagram username from https://www.instagram.com/<username>/."""
    if not is_instagram_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None

    username = parts[0].lstrip("@").strip()
    if not username or username.lower() in _RESERVED_PATHS:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        return None
    return username


def extract_instagram_shortcode(url: str) -> str | None:
    """Extract shortcode from /p/<code>/, /reel/<code>/, /reels/<code>/, or /tv/<code>/."""
    if not is_instagram_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    m = re.search(r"/(?:p|reels?|tv)/([A-Za-z0-9_-]+)", parsed.path)
    return m.group(1) if m else None


def _load_instagram_cookies(url: str, source_name: str = "") -> MozillaCookieJar | None:
    """Load instagram.txt cookies and verify a non-empty sessionid cookie exists."""
    jar = load_httpx_cookies(url, source_name)
    if jar is None:
        return None

    for cookie in jar:
        if cookie.name == "sessionid" and cookie.value:
            return jar
    return None


def _find_key_recursive(obj: Any, target_key: str) -> Any | None:
    """Recursively search dicts and lists for target_key and return the first match."""
    if isinstance(obj, dict):
        if target_key in obj:
            return obj[target_key]
        for val in obj.values():
            found = _find_key_recursive(val, target_key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key_recursive(item, target_key)
            if found is not None:
                return found
    return None


def _extract_embedded_json_value(html_text: str, target_key: str) -> Any | None:
    """Parse <script type='application/json'> blocks in HTML and locate target_key."""
    if not html_text:
        return None
    soup = BeautifulSoup(html_text, "html.parser")
    for script in soup.find_all("script"):
        script_type = str(script.get("type") or "").strip().lower()
        if script_type != "application/json":
            continue
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        found = _find_key_recursive(payload, target_key)
        if found is not None:
            return found
    return None


def _node_has_video(node: dict[str, Any]) -> bool:
    """Return True if an Instagram media node or any carousel item contains video."""
    if node.get("media_type") == 2:
        return True
    video_versions = node.get("video_versions")
    if isinstance(video_versions, list) and len(video_versions) > 0:
        return True
    carousel = node.get("carousel_media")
    if isinstance(carousel, list):
        for child in carousel:
            if not isinstance(child, dict):
                continue
            if child.get("media_type") == 2:
                return True
            child_videos = child.get("video_versions")
            if isinstance(child_videos, list) and len(child_videos) > 0:
                return True
    return False


def _pick_highest_res_image_url(media_obj: dict[str, Any]) -> str | None:
    """Return the highest-resolution image URL from image_versions2.candidates."""
    img_v2 = media_obj.get("image_versions2")
    if not isinstance(img_v2, dict):
        return None
    candidates = img_v2.get("candidates")
    if not isinstance(candidates, list):
        return None

    best_url: str | None = None
    best_score = (-1, -1)
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        raw_url = str(cand.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            width = int(cand.get("width") or 0)
        except (TypeError, ValueError):
            width = 0
        try:
            height = int(cand.get("height") or 0)
        except (TypeError, ValueError):
            height = 0
        score = (width * height, width)
        if score > best_score:
            best_score = score
            best_url = raw_url
    return best_url


def _extract_caption_text(node: dict[str, Any]) -> str:
    caption = node.get("caption")
    if isinstance(caption, dict):
        return str(caption.get("text") or "").strip()
    return ""


def _build_post_title(caption_text: str, username: str, has_video: bool) -> str:
    for line in caption_text.splitlines():
        cleaned = clean_html_text(line, max_len=240)
        if cleaned:
            return cleaned
    if has_video:
        return f"@{username} 的 Instagram 视频动态"
    return f"@{username} 的 Instagram 图文动态"


def _parse_taken_at(raw_ts: Any) -> datetime | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    try:
        return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _is_instagram_auth_redirect(url: str) -> bool:
    try:
        final_path = urlparse(str(url)).path.strip("/").lower()
    except ValueError:
        return False
    return final_path == "" or final_path.startswith(("accounts/login", "challenge"))


async def _fetch_instagram_timeline_via_playwright(
    profile_url: str,
    jar: MozillaCookieJar,
    timeout_seconds: int = 25,
) -> tuple[dict[str, Any] | None, bool]:
    """Fallback to Playwright headless Chromium and intercept GraphQL timeline responses."""
    pw_cookies = netscape_jar_to_playwright_cookies(jar)
    if not pw_cookies:
        return None, False

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.warning("Playwright is not installed; skipping Instagram fallback for %s", profile_url)
        return None, False

    timeout_seconds = max(5, int(timeout_seconds))
    timeout_ms = timeout_seconds * 1000

    async with _IG_PLAYWRIGHT_SEMAPHORE:
        captured_connection: dict[str, Any] | None = None
        is_auth_redirect = False
        captured_event = asyncio.Event()
        browser = None
        context = None

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(
                    user_agent=IG_BROWSER_UA,
                    locale="en-US",
                )
                await context.add_cookies(pw_cookies)
                page = await context.new_page()

                async def _handle_route(route: Any) -> None:
                    if route.request.resource_type in ("image", "media", "font", "stylesheet"):
                        await route.abort()
                    else:
                        await route.continue_()

                await page.route("**/*", _handle_route)

                async def _on_response(response: Any) -> None:
                    nonlocal captured_connection
                    if captured_connection is not None:
                        return
                    resp_url = str(getattr(response, "url", "") or "")
                    if "/api/graphql" not in resp_url and "/graphql/query" not in resp_url:
                        return
                    try:
                        payload = await response.json()
                    except Exception:
                        return
                    conn = _find_key_recursive(
                        payload, "xdt_api__v1__feed__user_timeline_graphql_connection"
                    )
                    if isinstance(conn, dict) and isinstance(conn.get("edges"), list):
                        captured_connection = conn
                        captured_event.set()

                page.on("response", _on_response)

                await page.goto(
                    profile_url,
                    timeout=timeout_ms,
                    wait_until="commit",
                )

                deadline = asyncio.get_running_loop().time() + timeout_seconds
                while not captured_event.is_set():
                    if _is_instagram_auth_redirect(page.url):
                        is_auth_redirect = True
                        break
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(
                            captured_event.wait(),
                            timeout=min(1.0, remaining),
                        )
                    except asyncio.TimeoutError:
                        continue

                if captured_connection is None and _is_instagram_auth_redirect(page.url):
                    is_auth_redirect = True
        except Exception as exc:
            logger.warning("Instagram Playwright fallback failed for %s: %s", profile_url, exc)
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

        return captured_connection, is_auth_redirect


async def fetch_instagram_user_timeline(
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
    client: httpx.AsyncClient | None = None,
) -> list[RawNewsCandidate]:
    """Fetch recent two days of posts for an Instagram user from SSR HTML JSON."""
    from app.services.subscription_fetcher import is_within_recent_two_days

    username = extract_instagram_username(source.url)
    if not username:
        logger.warning("Could not extract Instagram username from %s", source.url)
        return []

    jar = _load_instagram_cookies(source.url, source.name)
    if jar is None:
        logger.warning(
            "Missing valid Instagram cookies (sessionid) for %s; please export Netscape cookies to backend/data/cookies/instagram.txt",
            source.name,
        )
        record_cookie_alert(
            "instagram",
            "missing_cookie",
            "未找到有效的 Instagram Cookie（缺少 sessionid），请导出并保存到 backend/data/cookies/instagram.txt 后点击采集更新。",
            cookie_path="backend/data/cookies/instagram.txt",
            source_name=source.name,
        )
        return []

    profile_url = f"https://www.instagram.com/{username}/"
    try:
        if client is not None:
            resp = await client.get(profile_url, cookies=jar, headers=IG_BROWSER_HEADERS)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=8.0),
                follow_redirects=True,
                cookies=jar,
                headers=IG_BROWSER_HEADERS,
            ) as local_client:
                resp = await local_client.get(profile_url)
        resp.raise_for_status()
        final_url = str(resp.url)
        html_text = resp.text
    except Exception as exc:
        logger.warning("Instagram timeline fetch failed for %s: %s", source.url, exc)
        return []

    is_auth_redirect = _is_instagram_auth_redirect(final_url)
    connection = (
        None
        if is_auth_redirect
        else _extract_embedded_json_value(
            html_text, "xdt_api__v1__feed__user_timeline_graphql_connection"
        )
    )
    if not is_auth_redirect and not isinstance(connection, dict):
        logger.info(
            "Instagram SSR returned no timeline connection for %s; trying Playwright fallback",
            source.url,
        )
        connection, pw_auth_redirect = await _fetch_instagram_timeline_via_playwright(
            profile_url, jar
        )
        if pw_auth_redirect:
            is_auth_redirect = True

    if is_auth_redirect or not isinstance(connection, dict):
        logger.warning(
            "Instagram timeline returned no data or redirected for %s (final_url=%s)",
            source.url,
            final_url,
        )
        record_cookie_alert(
            "instagram",
            "cookie_expired",
            "Instagram Cookie 已失效或被重定向至登录页，请重新导出并覆盖 backend/data/cookies/instagram.txt 后点击采集更新。",
            cookie_path="backend/data/cookies/instagram.txt",
            source_name=source.name,
        )
        return []

    edges = connection.get("edges")
    if not isinstance(edges, list):
        return []

    clear_cookie_alert("instagram")

    results: list[RawNewsCandidate] = []
    seen_hashes: set[str] = set()

    for idx, edge in enumerate(edges):
        if not isinstance(edge, dict):
            continue
        node = edge.get("node")
        if not isinstance(node, dict):
            continue

        code = str(node.get("code") or "").strip()
        if not code:
            continue

        pub_dt = _parse_taken_at(node.get("taken_at"))
        if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
            continue

        product_type = str(node.get("product_type") or "").strip().lower()
        raw_post_url = (
            f"https://www.instagram.com/reel/{code}/"
            if product_type == "clips"
            else f"https://www.instagram.com/p/{code}/"
        )
        norm_url = normalize_url(raw_post_url)
        url_hash = compute_url_hash(norm_url)
        if url_hash in seen_hashes:
            continue
        seen_hashes.add(url_hash)

        has_video = _node_has_video(node)
        content_type = "video" if has_video else "article"
        caption_text = _extract_caption_text(node)
        title = _build_post_title(caption_text, username, has_video)
        excerpt = clean_html_text(caption_text, max_len=360)

        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=norm_url,
                url_hash=url_hash,
                title=title,
                excerpt=excerpt,
                published_at=pub_dt,
                base_score=max(50, 88 - idx * 2),
                content_type=content_type,
            )
        )
        if len(results) >= source.max_items:
            break

    return results


async def fetch_instagram_post_detail(
    url: str,
    source_name: str = "",
    client: httpx.AsyncClient | None = None,
) -> tuple[str, list[str], bool] | None:
    """Fetch full caption, high-res image URLs, and video flag for an Instagram post."""
    shortcode = extract_instagram_shortcode(url)
    if not shortcode:
        return None

    jar = _load_instagram_cookies(url, source_name)
    if jar is None:
        logger.warning(
            "Missing valid Instagram cookies (sessionid) for %s; please export Netscape cookies to backend/data/cookies/instagram.txt",
            source_name or url,
        )
        return None

    parsed_path = urlparse(url.strip()).path.lower()
    if "/reel/" in parsed_path or "/reels/" in parsed_path:
        post_url = f"https://www.instagram.com/reel/{shortcode}/"
    else:
        post_url = f"https://www.instagram.com/p/{shortcode}/"

    try:
        if client is not None:
            resp = await client.get(post_url, cookies=jar, headers=IG_BROWSER_HEADERS)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(18.0, connect=8.0),
                follow_redirects=True,
                cookies=jar,
                headers=IG_BROWSER_HEADERS,
            ) as local_client:
                resp = await local_client.get(post_url)
        resp.raise_for_status()
        html_text = resp.text
    except Exception as exc:
        logger.info("Instagram post detail fetch failed for %s: %s", url, exc)
        return None

    web_info = _extract_embedded_json_value(
        html_text, "xdt_api__v1__media__shortcode__web_info"
    )
    if not isinstance(web_info, dict):
        return None

    items = web_info.get("items")
    if not isinstance(items, list) or not items:
        return None

    item = items[0]
    if not isinstance(item, dict):
        return None

    caption_text = _extract_caption_text(item)
    has_video = _node_has_video(item)

    image_urls: list[str] = []
    seen_imgs: set[str] = set()
    carousel = item.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        for child in carousel:
            if not isinstance(child, dict):
                continue
            img_url = _pick_highest_res_image_url(child)
            if img_url and img_url not in seen_imgs:
                seen_imgs.add(img_url)
                image_urls.append(img_url)
    else:
        img_url = _pick_highest_res_image_url(item)
        if img_url:
            image_urls.append(img_url)

    return caption_text, image_urls, has_video
