from __future__ import annotations

import logging
import re
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from urllib.parse import urlparse

from app.config import settings

logger = logging.getLogger(__name__)

# Exact xDownloder platform mapping rules
XDOWNLOADER_DOMAIN_MAP: list[tuple[tuple[str, ...], str]] = [
    (("xiaohongshu.com", "xhslink.com", "xhscdn.com"), "xhs"),
    (("youtube.com", "youtu.be"), "youtube"),
    (("bilibili.com", "b23.tv"), "bilibili"),
    (("douyin.com", "v.douyin.com"), "douyin"),
    (("x.com", "twitter.com"), "x"),
    (("tiktok.com",), "tiktok"),
    (("instagram.com",), "instagram"),
    (("github.com", "raw.githubusercontent.com"), "github"),
    (("mp.weixin.qq.com",), "wechat"),
    (("zhihu.com",), "zhihu"),
]

COMPOUND_TLDS = {"co.uk", "com.cn", "com.au", "co.jp", "org.cn", "net.cn", "gov.cn"}


def resolve_xdownloader_source(url: str, source_name: str = "") -> str:
    """Resolve <source> folder name strictly following xDownloder skill rules."""
    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        host = ""

    if not host:
        return "other"

    for domains, folder in XDOWNLOADER_DOMAIN_MAP:
        for d in domains:
            if host == d or host.endswith(f".{d}"):
                return folder

    # Strip leading www.
    if host.startswith("www."):
        host = host[4:]

    # Handle Google News redirect URLs by falling back to clean source_name when recognizable
    if host == "news.google.com" and source_name:
        slug = re.sub(r"[^a-z0-9]+", "", source_name.lower())
        if slug:
            return slug[:32]
        if "新华" in source_name:
            return "xinhua"
        if "中新" in source_name or "中国体育" in source_name:
            return "chinanews"
        if "nba" in source_name.lower():
            return "nba"
        return "googlenews"

    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in COMPOUND_TLDS:
        main = parts[-3]
    elif len(parts) >= 2:
        main = parts[-2]
    elif len(parts) == 1:
        main = parts[0]
    else:
        return "other"

    cleaned = re.sub(r"[^a-z0-9_-]+", "", main.lower())
    return cleaned or "other"


def resolve_cookie_file(url: str, source_name: str = "") -> Path | None:
    """Find a matching Netscape cookie file in settings.cookies_dir."""
    cookies_dir = Path(settings.cookies_dir)
    if not cookies_dir.is_dir():
        return None

    platform = resolve_xdownloader_source(url, source_name)
    candidates = [cookies_dir / f"{platform}.txt", cookies_dir / "cookies.txt"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def build_ytdlp_cookie_args(url: str, source_name: str = "") -> list[str]:
    """Build yt-dlp CLI cookie arguments, preferring matched cookie files."""
    cookie_file = resolve_cookie_file(url, source_name)
    if cookie_file is not None:
        return ["--cookies", str(cookie_file)]

    browser = settings.ytdlp_cookies_from_browser.strip()
    if browser:
        return ["--cookies-from-browser", browser]

    return []


def load_httpx_cookies(url: str, source_name: str = "") -> MozillaCookieJar | None:
    """Safely load Netscape format cookies for httpx requests."""
    cookie_file = resolve_cookie_file(url, source_name)
    if cookie_file is None:
        return None

    try:
        jar = MozillaCookieJar(str(cookie_file))
        jar.load(ignore_discard=True, ignore_expires=True)
        return jar
    except Exception as exc:
        logger.debug("Failed to load cookie file %s: %s", cookie_file, exc)
        return None
