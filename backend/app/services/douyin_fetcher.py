from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.models import NewsSource
from app.services.cookie_alerts import clear_cookie_alert, record_cookie_alert
from app.services.cookie_store import load_httpx_cookies
from app.services.fetcher import (
    RawNewsCandidate,
    clean_html_text,
    compute_url_hash,
    normalize_url,
)

logger = logging.getLogger(__name__)

DOUYIN_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_DOUYIN_HOSTS = ("douyin.com", "v.douyin.com", "iesdouyin.com")
_VERIFICATION_MARKERS = ("验证码", "安全验证", "verify_check", "captcha")
_PLAYWRIGHT_SEMAPHORE = asyncio.Semaphore(1)


def is_douyin_url(url: str) -> bool:
    """Return True if url points to douyin.com, v.douyin.com, iesdouyin.com, or any subdomain."""
    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _DOUYIN_HOSTS)


def extract_douyin_sec_uid(url: str) -> str | None:
    """Extract sec_uid from /user/<sec_uid> or /share/user/<sec_uid>."""
    if not is_douyin_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    m = re.search(r"/(?:share/)?user/([A-Za-z0-9_-]+)", parsed.path)
    return m.group(1) if m else None


async def resolve_douyin_sec_uid(
    url: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Resolve sec_uid directly or by following v.douyin.com short-link redirects."""
    sec_uid = extract_douyin_sec_uid(url)
    if sec_uid:
        return sec_uid

    if not is_douyin_url(url):
        return None

    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return None

    if host != "v.douyin.com" and not host.endswith(".v.douyin.com"):
        return None

    try:
        if client is not None:
            resp = await client.get(url.strip(), follow_redirects=True)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={"User-Agent": DOUYIN_BROWSER_UA},
            ) as local_client:
                resp = await local_client.get(url.strip())
        return extract_douyin_sec_uid(str(resp.url))
    except Exception as exc:
        logger.warning("Failed to resolve Douyin short URL %s: %s", url, exc)
        return None


def netscape_jar_to_playwright_cookies(
    jar: MozillaCookieJar | None,
) -> list[dict[str, Any]]:
    """Convert MozillaCookieJar entries into Playwright cookie dicts."""
    if jar is None:
        return []

    cookies: list[dict[str, Any]] = []
    for cookie in jar:
        if not cookie.name or cookie.domain is None:
            continue
        item: dict[str, Any] = {
            "name": cookie.name,
            "value": cookie.value or "",
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "secure": bool(cookie.secure),
            "httpOnly": False,
        }
        if isinstance(cookie.expires, (int, float)) and int(cookie.expires) > 0:
            item["expires"] = int(cookie.expires)
        cookies.append(item)
    return cookies


def _parse_create_time(raw_ts: Any) -> datetime | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    try:
        ts = float(raw_ts)
        if ts <= 0:
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def parse_douyin_aweme_list(
    aweme_list: list[dict[str, Any]],
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
    reference_date: str | None = None,
) -> list[RawNewsCandidate]:
    """Parse Douyin aweme_list items into recent RawNewsCandidate entries."""
    from app.services.subscription_fetcher import is_within_recent_two_days

    results: list[RawNewsCandidate] = []
    seen_hashes: set[str] = set()
    limit = max(1, source.max_items)

    for idx, item in enumerate(aweme_list):
        if not isinstance(item, dict):
            continue

        aweme_id = str(item.get("aweme_id") or "").strip()
        if not aweme_id:
            continue

        pub_dt = _parse_create_time(item.get("create_time"))
        if not is_within_recent_two_days(
            pub_dt,
            settings.scheduler_timezone,
            reference_date=reference_date,
        ):
            continue

        raw_desc = str(item.get("desc") or "")
        title = clean_html_text(raw_desc, max_len=240)
        if not title:
            title = f"抖音作品 {aweme_id}"
        excerpt = clean_html_text(raw_desc, max_len=360)

        is_note = item.get("aweme_type") == 68 or (
            isinstance(item.get("images"), list) and len(item["images"]) > 0
        )
        if is_note:
            content_type = "article"
            raw_url = f"https://www.douyin.com/note/{aweme_id}"
        else:
            content_type = "video"
            raw_url = f"https://www.douyin.com/video/{aweme_id}"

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
                excerpt=excerpt,
                published_at=pub_dt,
                base_score=max(45, 86 - idx * 3),
                content_type=content_type,
            )
        )
        if len(results) >= limit:
            break

    return results


def _has_verification_marker(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _VERIFICATION_MARKERS)


async def fetch_douyin_user_timeline(
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    """Fetch recent two days of posts for a Douyin user via Playwright XHR interception."""
    sec_uid = await resolve_douyin_sec_uid(source.url)
    if not sec_uid:
        logger.warning("Could not extract Douyin sec_uid from %s", source.url)
        return []

    jar = load_httpx_cookies(source.url, source.name)
    pw_cookies = netscape_jar_to_playwright_cookies(jar)
    if not pw_cookies:
        logger.warning(
            "Missing Douyin cookies for %s; please export Netscape cookies to backend/data/cookies/douyin.txt",
            source.name,
        )
        record_cookie_alert(
            "douyin",
            "missing_cookie",
            "未找到抖音 Cookie 文件，请导出并保存到 backend/data/cookies/douyin.txt 后点击采集更新。",
            cookie_path="backend/data/cookies/douyin.txt",
            source_name=source.name,
        )
        return []

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.warning("Playwright is not installed; skipping Douyin source %s", source.name)
        return []

    timeout_seconds = max(5, int(settings.douyin_playwright_timeout_seconds))
    timeout_ms = timeout_seconds * 1000
    target_url = f"https://www.douyin.com/user/{sec_uid}"

    async with _PLAYWRIGHT_SEMAPHORE:
        captured_payload: dict[str, Any] | None = None
        captured_event = asyncio.Event()
        browser = None
        context = None

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=settings.douyin_playwright_headless
                )
                context = await browser.new_context(
                    user_agent=DOUYIN_BROWSER_UA,
                    locale="zh-CN",
                )
                await context.add_cookies(pw_cookies)
                page = await context.new_page()

                async def _handle_route(route: Any) -> None:
                    if route.request.resource_type in ("image", "media", "font"):
                        await route.abort()
                    else:
                        await route.continue_()

                await page.route("**/*", _handle_route)

                async def _on_response(response: Any) -> None:
                    nonlocal captured_payload
                    if "/aweme/v1/web/aweme/post/" not in response.url:
                        return
                    try:
                        payload = await response.json()
                    except Exception:
                        payload = None
                    if isinstance(payload, dict) and captured_payload is None:
                        captured_payload = payload
                        captured_event.set()

                page.on("response", _on_response)

                await page.goto(
                    target_url,
                    timeout=timeout_ms,
                    wait_until="domcontentloaded",
                )

                # Wait briefly for XHR response, checking for anti-bot verification
                deadline = asyncio.get_running_loop().time() + timeout_seconds
                while not captured_event.is_set():
                    try:
                        title_text = await page.title()
                    except Exception:
                        title_text = ""
                    if _has_verification_marker(title_text):
                        record_cookie_alert(
                            "douyin",
                            "verification_required",
                            "抖音 Cookie 已失效或触发人机验证，请重新导出并覆盖 backend/data/cookies/douyin.txt 后点击采集更新。",
                            cookie_path="backend/data/cookies/douyin.txt",
                            source_name=source.name,
                        )
                        return []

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

                if captured_payload is None:
                    try:
                        page_title = await page.title()
                        page_content = await page.content()
                    except Exception:
                        page_title = ""
                        page_content = ""
                    if _has_verification_marker(page_title) or _has_verification_marker(
                        page_content
                    ):
                        record_cookie_alert(
                            "douyin",
                            "verification_required",
                            "抖音 Cookie 已失效或触发人机验证，请重新导出并覆盖 backend/data/cookies/douyin.txt 后点击采集更新。",
                            cookie_path="backend/data/cookies/douyin.txt",
                            source_name=source.name,
                        )
                    else:
                        logger.warning(
                            "Douyin timeline timed out without /aweme/v1/web/aweme/post/ payload for %s",
                            source.url,
                        )
                    return []

                status_code = captured_payload.get("status_code")
                aweme_list = captured_payload.get("aweme_list")
                if status_code != 0 or not isinstance(aweme_list, list):
                    record_cookie_alert(
                        "douyin",
                        "verification_required",
                        "抖音 Cookie 已失效或触发人机验证，请重新导出并覆盖 backend/data/cookies/douyin.txt 后点击采集更新。",
                        cookie_path="backend/data/cookies/douyin.txt",
                        source_name=source.name,
                    )
                    return []

                clear_cookie_alert("douyin")
                return parse_douyin_aweme_list(
                    aweme_list,
                    source,
                    planet_slug,
                    planet_name,
                )
        except Exception as exc:
            logger.warning("Douyin Playwright fetch failed for %s: %s", source.url, exc)
            return []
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
