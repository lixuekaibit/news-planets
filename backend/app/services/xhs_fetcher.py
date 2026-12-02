from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import settings
from app.models import NewsSource
from app.services.cookie_alerts import clear_cookie_alert, record_cookie_alert
from app.services.cookie_store import load_httpx_cookies
from app.services.fetcher import (
    RawNewsCandidate,
    clean_html_text,
    compute_url_hash,
)

logger = logging.getLogger(__name__)

XHS_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

XHS_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": XHS_BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.xiaohongshu.com/",
}

_XHS_HOSTS = ("xiaohongshu.com", "xhslink.com")
_VERIFICATION_MARKERS = ("验证码", "安全验证", "captcha", "滑动验证", "请先登录")
_IDENT_CHAR_RE = re.compile(r"[A-Za-z0-9_$]")
_INITIAL_STATE_RE = re.compile(
    r"window\.__INITIAL_STATE__\s*=\s*(.*?)(?:</script>|$)",
    re.DOTALL,
)


def is_xhs_url(url: str) -> bool:
    """Return True if url points to xiaohongshu.com, xhslink.com, or any subdomain."""
    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _XHS_HOSTS)


def extract_xhs_user_id(url: str) -> str | None:
    """Extract user_id from https://www.xiaohongshu.com/user/profile/<user_id>."""
    if not is_xhs_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    m = re.search(r"/user/profile/([A-Za-z0-9_-]+)", parsed.path)
    return m.group(1) if m else None


def extract_xhs_note_id(url: str) -> str | None:
    """Extract 24-char hex note_id from /explore/<id>, /discovery/item/<id>, or /user/profile/<uid>/<id>."""
    if not is_xhs_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    m = re.search(
        r"(?:/explore/|/discovery/item/|/user/profile/[^/]+/)([0-9a-fA-F]{24})(?:[/?#]|$)",
        parsed.path,
    )
    return m.group(1) if m else None


def _load_xhs_cookies(url: str, source_name: str = "") -> MozillaCookieJar | None:
    """Load xhs.txt cookies and verify a non-empty web_session cookie exists."""
    jar = load_httpx_cookies(url, source_name)
    if jar is None:
        return None

    for cookie in jar:
        if cookie.name == "web_session" and cookie.value:
            return jar
    return None


def _sanitize_js_object_for_json(raw: str) -> str:
    """Replace JS-only literals (undefined, NaN, Infinity, -Infinity, void 0) outside strings with null."""
    out: list[str] = []
    n = len(raw)
    i = 0
    in_string = False
    escape = False
    quote_char = ""

    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote_char:
                in_string = False
            i += 1
            continue

        if ch in ('"', "'"):
            in_string = True
            quote_char = ch
            out.append(ch)
            i += 1
            continue

        prev_is_ident = i > 0 and bool(_IDENT_CHAR_RE.match(raw[i - 1]))
        if not prev_is_ident:
            # Match void 0 (with optional whitespace)
            if raw.startswith("void", i):
                m_void = re.match(r"void\s+0(?![A-Za-z0-9_$])", raw[i:])
                if m_void:
                    out.append("null")
                    i += m_void.end()
                    continue

            # Match -Infinity, undefined, NaN, Infinity
            matched_token = None
            for token in ("-Infinity", "undefined", "Infinity", "NaN"):
                if raw.startswith(token, i):
                    end_idx = i + len(token)
                    if end_idx >= n or not _IDENT_CHAR_RE.match(raw[end_idx]):
                        matched_token = token
                        break
            if matched_token is not None:
                out.append("null")
                i += len(matched_token)
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def _extract_balanced_object(text: str, key: str) -> dict[str, Any] | None:
    """Find `"key": { ... }` in text and parse the balanced JSON object."""
    pattern = re.compile(rf'"{re.escape(key)}"\s*:\s*\{{')
    for match in pattern.finditer(text):
        start = match.end() - 1
        depth = 0
        in_string = False
        escape = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue

            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    snippet = text[start : idx + 1]
                    try:
                        parsed = json.loads(snippet)
                        if isinstance(parsed, dict):
                            return parsed
                    except Exception:
                        break
    return None


def parse_xhs_initial_state(html_text: str) -> dict[str, Any] | None:
    """Parse window.__INITIAL_STATE__ JSON from Xiaohongshu HTML."""
    if not html_text:
        return None

    raw_state: str | None = None
    soup = BeautifulSoup(html_text, "html.parser")
    for script in soup.find_all("script"):
        text = script.string or script.get_text() or ""
        if "window.__INITIAL_STATE__" in text:
            m = _INITIAL_STATE_RE.search(text)
            if m:
                raw_state = m.group(1).strip()
                break

    if raw_state is None:
        m = _INITIAL_STATE_RE.search(html_text)
        if m:
            raw_state = m.group(1).strip()

    if not raw_state:
        return None

    sanitized = _sanitize_js_object_for_json(raw_state).rstrip("; \t\r\n")
    try:
        decoder = json.JSONDecoder()
        parsed, _ = decoder.raw_decode(sanitized.lstrip())
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    fallback: dict[str, Any] = {}
    for key in ("user", "noteDetailMap"):
        obj = _extract_balanced_object(sanitized, key)
        if obj is not None:
            fallback[key] = obj
    return fallback or None


def _parse_xhs_note_timestamp(
    note_card: dict[str, Any],
    note_id: str,
) -> datetime | None:
    """Parse note publish time from noteCard.time or fallback to 24-hex note_id prefix."""
    raw_time = note_card.get("time") if isinstance(note_card, dict) else None
    if raw_time is not None and not isinstance(raw_time, bool):
        try:
            ts = float(raw_time)
            if ts > 0:
                if ts > 1e11:
                    ts /= 1000.0
                return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            pass

    cleaned_id = (note_id or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{24}", cleaned_id):
        try:
            ts_sec = int(cleaned_id[:8], 16)
            if ts_sec > 0:
                return datetime.fromtimestamp(ts_sec, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            pass

    return None


def _has_verification_marker(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _VERIFICATION_MARKERS)


def _normalize_https_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    if cleaned.startswith("http://"):
        return "https://" + cleaned[len("http://") :]
    return cleaned


async def _resolve_xhs_user_id(
    url: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    user_id = extract_xhs_user_id(url)
    if user_id:
        return user_id

    if not is_xhs_url(url):
        return None

    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return None

    if host != "xhslink.com" and not host.endswith(".xhslink.com"):
        return None

    try:
        if client is not None:
            resp = await client.get(url.strip(), follow_redirects=True)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers=XHS_BROWSER_HEADERS,
            ) as local_client:
                resp = await local_client.get(url.strip())
        return extract_xhs_user_id(str(resp.url))
    except Exception as exc:
        logger.warning("Failed to resolve XHS short URL %s: %s", url, exc)
        return None


def _flatten_user_notes(notes_obj: Any) -> list[dict[str, Any]]:
    if not isinstance(notes_obj, list):
        return []
    flattened: list[dict[str, Any]] = []
    for entry in notes_obj:
        if isinstance(entry, list):
            for sub in entry:
                if isinstance(sub, dict):
                    flattened.append(sub)
        elif isinstance(entry, dict):
            flattened.append(entry)
    return flattened


async def fetch_xhs_user_timeline(
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
    client: httpx.AsyncClient | None = None,
) -> list[RawNewsCandidate]:
    """Fetch recent two days of notes for a Xiaohongshu user from SSR __INITIAL_STATE__."""
    from app.services.subscription_fetcher import is_within_recent_two_days

    user_id = await _resolve_xhs_user_id(source.url, client=client)
    if not user_id:
        logger.warning("Could not extract Xiaohongshu user_id from %s", source.url)
        return []

    jar = _load_xhs_cookies(source.url, source.name)
    if jar is None:
        logger.warning(
            "Missing valid Xiaohongshu cookies (web_session) for %s; please export Netscape cookies to backend/data/cookies/xhs.txt",
            source.name,
        )
        record_cookie_alert(
            platform="xhs",
            reason="missing_cookie",
            message="未检测到有效的小红书 Cookie（缺少 web_session），请更新 xhs.txt。",
            cookie_path="backend/data/cookies/xhs.txt",
            source_name=source.name,
        )
        return []

    profile_url = f"https://www.xiaohongshu.com/user/profile/{user_id}"
    try:
        if client is not None:
            resp = await client.get(profile_url, cookies=jar, headers=XHS_BROWSER_HEADERS)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=8.0),
                follow_redirects=True,
                cookies=jar,
                headers=XHS_BROWSER_HEADERS,
            ) as local_client:
                resp = await local_client.get(profile_url)
        resp.raise_for_status()
        final_url = str(resp.url).lower()
        html_text = resp.text
    except Exception as exc:
        logger.warning("Xiaohongshu timeline fetch failed for %s: %s", source.url, exc)
        return []

    if "login" in final_url or "rednote.com" in final_url or _has_verification_marker(html_text):
        record_cookie_alert(
            platform="xhs",
            reason="invalid_cookie",
            message="小红书 Cookie 已失效或触发安全验证，请重新导出并更新 xhs.txt。",
            cookie_path="backend/data/cookies/xhs.txt",
            source_name=source.name,
        )
        return []

    state = parse_xhs_initial_state(html_text)
    if not isinstance(state, dict):
        return []

    user_state = state.get("user")
    if not isinstance(user_state, dict):
        return []

    if user_state.get("loggedIn") is False:
        record_cookie_alert(
            platform="xhs",
            reason="invalid_cookie",
            message="小红书 Cookie 未处于登录状态（loggedIn=False），请更新 xhs.txt。",
            cookie_path="backend/data/cookies/xhs.txt",
            source_name=source.name,
        )
        return []

    if user_state.get("loggedIn") is True:
        clear_cookie_alert("xhs")

    profile_author = ""
    user_page_data = user_state.get("userPageData")
    if isinstance(user_page_data, dict):
        basic_info = user_page_data.get("basicInfo")
        if isinstance(basic_info, dict):
            profile_author = str(basic_info.get("nickname") or "").strip()

    notes = _flatten_user_notes(user_state.get("notes"))
    results: list[RawNewsCandidate] = []
    seen_hashes: set[str] = set()
    limit = max(1, source.max_items)

    for idx, note in enumerate(notes):
        note_card = note.get("noteCard")
        if not isinstance(note_card, dict):
            note_card = {}

        note_id = str(note.get("noteId") or note.get("id") or note_card.get("noteId") or "").strip()
        if not note_id:
            continue

        pub_dt = _parse_xhs_note_timestamp(note_card, note_id)
        if not is_within_recent_two_days(pub_dt, settings.scheduler_timezone):
            continue

        note_type = str(note_card.get("type") or note.get("type") or "").strip().lower()
        content_type = "video" if note_type == "video" else "article"

        xsec_token = str(note.get("xsecToken") or note_card.get("xsecToken") or "").strip()
        canonical_url = f"https://www.xiaohongshu.com/explore/{note_id}"
        url_hash = compute_url_hash(canonical_url)
        if url_hash in seen_hashes:
            continue
        seen_hashes.add(url_hash)

        if xsec_token:
            query = urlencode({"xsec_token": xsec_token, "xsec_source": "pc_user"})
            detail_url = f"{canonical_url}?{query}"
        else:
            detail_url = canonical_url

        note_user = note_card.get("user")
        card_author = (
            str(note_user.get("nickname") or "").strip()
            if isinstance(note_user, dict)
            else ""
        )
        author_name = card_author or profile_author or source.name

        raw_title = str(note_card.get("displayTitle") or note_card.get("title") or "")
        title = clean_html_text(raw_title, max_len=240)
        if not title:
            if content_type == "video":
                title = f"{author_name} 的小红书视频笔记"
            else:
                title = f"{author_name} 的小红书图文笔记"

        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=detail_url,
                url_hash=url_hash,
                title=title,
                excerpt=title,
                published_at=pub_dt,
                base_score=max(50, 88 - idx * 2),
                content_type=content_type,
            )
        )
        if len(results) >= limit:
            break

    return results


def _extract_note_detail_dict(state: dict[str, Any], note_id: str | None) -> dict[str, Any] | None:
    note_section = state.get("note")
    note_detail_map: Any = None
    if isinstance(note_section, dict):
        note_detail_map = note_section.get("noteDetailMap")
    if not isinstance(note_detail_map, dict):
        note_detail_map = state.get("noteDetailMap")
    if not isinstance(note_detail_map, dict):
        return None

    if note_id and note_id in note_detail_map:
        entry = note_detail_map.get(note_id)
        if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
            return entry["note"]

    for entry in note_detail_map.values():
        if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
            return entry["note"]

    return None


def _extract_xhs_image_urls(note: dict[str, Any]) -> list[str]:
    image_list = note.get("imageList")
    if not isinstance(image_list, list):
        return []

    urls: list[str] = []
    seen: set[str] = set()
    for img in image_list:
        if not isinstance(img, dict):
            continue
        candidate = str(img.get("urlDefault") or "").strip()
        if not candidate:
            candidate = str(img.get("urlPre") or "").strip()
        if not candidate:
            info_list = img.get("infoList")
            if isinstance(info_list, list):
                for info in info_list:
                    if isinstance(info, dict) and str(info.get("imageScene") or "").strip() == "WB_DFT":
                        candidate = str(info.get("url") or "").strip()
                        if candidate:
                            break
        normalized = _normalize_https_url(candidate)
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)
    return urls


def _extract_xhs_video_url(note: dict[str, Any]) -> str:
    video = note.get("video")
    if not isinstance(video, dict):
        return ""
    media = video.get("media")
    if not isinstance(media, dict):
        return ""
    stream = media.get("stream")
    if not isinstance(stream, dict):
        return ""

    for codec in ("h264", "h265"):
        streams = stream.get(codec)
        if isinstance(streams, list):
            for item in streams:
                if isinstance(item, dict):
                    master_url = _normalize_https_url(str(item.get("masterUrl") or ""))
                    if master_url:
                        return master_url
    return ""


async def fetch_xhs_note_detail(
    url: str,
    source_name: str = "",
    client: httpx.AsyncClient | None = None,
) -> tuple[str, list[str], str] | None:
    """Fetch full text, high-res image URLs, and video URL for a Xiaohongshu note."""
    note_id = extract_xhs_note_id(url)
    jar = _load_xhs_cookies(url, source_name)
    target_url = url.strip()
    if not target_url:
        return None

    try:
        if client is not None:
            resp = await client.get(target_url, cookies=jar, headers=XHS_BROWSER_HEADERS)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(18.0, connect=8.0),
                follow_redirects=True,
                cookies=jar,
                headers=XHS_BROWSER_HEADERS,
            ) as local_client:
                resp = await local_client.get(target_url)
        resp.raise_for_status()
        html_text = resp.text
    except Exception as exc:
        logger.info("Xiaohongshu note detail fetch failed for %s: %s", url, exc)
        return None

    state = parse_xhs_initial_state(html_text)
    if not isinstance(state, dict):
        return None

    note = _extract_note_detail_dict(state, note_id)
    if not isinstance(note, dict):
        return None

    title = str(note.get("title") or "").strip()
    desc = str(note.get("desc") or "").strip()
    if title and desc and title != desc:
        full_text = f"{title}\n\n{desc}"
    else:
        full_text = title or desc

    image_urls = _extract_xhs_image_urls(note)
    video_url = _extract_xhs_video_url(note)
    return full_text, image_urls, video_url
