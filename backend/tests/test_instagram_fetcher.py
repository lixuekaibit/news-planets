from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.models import NewsItem, NewsSource, Planet
from app.services import cookie_alerts
from app.services.article_summarizer import fetch_subscription_article_markdown
from app.services.storage import reset_storage_for_tests
from app.services.instagram_fetcher import (
    extract_instagram_shortcode,
    extract_instagram_username,
    fetch_instagram_post_detail,
    fetch_instagram_user_timeline,
    is_instagram_url,
)
from app.services.subscription_fetcher import fetch_subscription_auto


def _write_instagram_cookie_file(cookies_dir: Path, sessionid: str | None = "valid_session_123") -> Path:
    cookies_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = cookies_dir / "instagram.txt"
    lines = ["# Netscape HTTP Cookie File"]
    if sessionid is not None:
        lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{sessionid}")
    else:
        lines.append(".instagram.com\tTRUE\t/\tTRUE\t2147483647\tcsrftoken\tabc123")
    cookie_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cookie_path


def _wrap_ssr_html(payload: dict) -> str:
    return (
        "<!DOCTYPE html><html><head>"
        f'<script type="application/json">{json.dumps(payload)}</script>'
        "</head><body></body></html>"
    )


def _make_source(url: str = "https://www.instagram.com/natgeo/", max_items: int = 10) -> NewsSource:
    return NewsSource(
        id=1,
        planet_id=6,
        name="National Geographic",
        url=url,
        source_type="subscription_auto",
        max_items=max_items,
        enabled=True,
    )


def test_instagram_url_username_and_shortcode_parsing():
    assert is_instagram_url("https://www.instagram.com/natgeo/") is True
    assert is_instagram_url("https://instagram.com/p/C8AbCdEf123/") is True
    assert is_instagram_url("https://m.instagram.com/reel/C9XyZ_123-a/") is True
    assert is_instagram_url("https://notinstagram.com/natgeo/") is False
    assert is_instagram_url("https://example.com/") is False

    assert extract_instagram_username("https://www.instagram.com/natgeo/") == "natgeo"
    assert extract_instagram_username("https://instagram.com/user.name_1") == "user.name_1"
    assert extract_instagram_username("https://www.instagram.com/@natgeo/") == "natgeo"
    for reserved in (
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
    ):
        assert extract_instagram_username(f"https://www.instagram.com/{reserved}/abc/") is None
    assert extract_instagram_username("https://www.instagram.com/" + "a" * 31 + "/") is None
    assert extract_instagram_username("https://www.instagram.com/bad-handle/") is None

    assert extract_instagram_shortcode("https://www.instagram.com/p/C8AbCdEf123/") == "C8AbCdEf123"
    assert extract_instagram_shortcode("https://www.instagram.com/reel/R123_abc-X/") == "R123_abc-X"
    assert extract_instagram_shortcode("https://www.instagram.com/reels/R999/") == "R999"
    assert extract_instagram_shortcode("https://www.instagram.com/tv/TV_777/") == "TV_777"
    assert extract_instagram_shortcode("https://www.instagram.com/natgeo/") is None


def test_fetch_instagram_user_timeline_ssr_parsing(tmp_path: Path, monkeypatch):
    _write_instagram_cookie_file(tmp_path, "sess_ok")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    tz = ZoneInfo(settings.scheduler_timezone)
    now_local = datetime.now(tz)
    today_ts = int(now_local.timestamp())
    yesterday_ts = int((now_local - timedelta(days=1)).timestamp())
    old_ts = int((now_local - timedelta(days=5)).timestamp())

    payload = {
        "require": [
            [
                "RelayPrefetchedStreamCache",
                "next",
                [],
                [
                    {
                        "xdt_api__v1__feed__user_timeline_graphql_connection": {
                            "edges": [
                                # Pinned old post at top: should be skipped without breaking
                                {
                                    "node": {
                                        "code": "OLD_PINNED",
                                        "taken_at": old_ts,
                                        "media_type": 1,
                                        "caption": {"text": "Pinned old post"},
                                    }
                                },
                                # Reels video today
                                {
                                    "node": {
                                        "code": "REEL_TODAY",
                                        "taken_at": today_ts,
                                        "product_type": "clips",
                                        "media_type": 2,
                                        "video_versions": [{"url": "https://cdn.example.com/v.mp4"}],
                                        "caption": {"text": "Amazing ocean dive\nSecond line details"},
                                    }
                                },
                                # Duplicate of REEL_TODAY: should be deduplicated
                                {
                                    "node": {
                                        "code": "REEL_TODAY",
                                        "taken_at": today_ts,
                                        "product_type": "clips",
                                        "media_type": 2,
                                        "caption": {"text": "Duplicate"},
                                    }
                                },
                                # Single image post with empty caption -> fallback title
                                {
                                    "node": {
                                        "code": "IMG_EMPTY_CAP",
                                        "taken_at": yesterday_ts,
                                        "media_type": 1,
                                        "caption": None,
                                    }
                                },
                                # Carousel with a video slide -> treated as video
                                {
                                    "node": {
                                        "code": "CAROUSEL_MIX",
                                        "taken_at": today_ts,
                                        "media_type": 8,
                                        "carousel_media": [
                                            {"media_type": 1},
                                            {"media_type": 2, "video_versions": [{"url": "https://cdn.example.com/c.mp4"}]},
                                        ],
                                        "caption": {"text": "Mixed carousel post"},
                                    }
                                },
                                # Carousel with only images -> treated as article
                                {
                                    "node": {
                                        "code": "CAROUSEL_IMG",
                                        "taken_at": yesterday_ts,
                                        "media_type": 8,
                                        "carousel_media": [{"media_type": 1}, {"media_type": 1}],
                                        "caption": {"text": "Photo carousel post"},
                                    }
                                },
                            ]
                        }
                    }
                ],
            ]
        ]
    }
    html_body = _wrap_ssr_html(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/natgeo/"
        return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_instagram_user_timeline(
                _make_source(max_items=3),
                "subscriptions",
                "我的订阅",
                client=client,
            )

    items = asyncio.run(_run())
    assert len(items) == 3  # truncated at max_items=3 after deduplication

    assert items[0].url == "https://www.instagram.com/reel/REEL_TODAY/"
    assert items[0].content_type == "video"
    assert items[0].title == "Amazing ocean dive"

    assert items[1].url == "https://www.instagram.com/p/IMG_EMPTY_CAP/"
    assert items[1].content_type == "article"
    assert items[1].title == "@natgeo 的 Instagram 图文动态"

    assert items[2].url == "https://www.instagram.com/p/CAROUSEL_MIX/"
    assert items[2].content_type == "video"
    assert items[2].title == "Mixed carousel post"


def test_fetch_instagram_post_detail_single_and_carousel(tmp_path: Path, monkeypatch):
    _write_instagram_cookie_file(tmp_path, "sess_ok")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    single_payload = {
        "xdt_api__v1__media__shortcode__web_info": {
            "items": [
                {
                    "media_type": 1,
                    "caption": {"text": "Single photo full caption"},
                    "image_versions2": {
                        "candidates": [
                            {"url": "https://cdn.example.com/small.jpg", "width": 320, "height": 320},
                            {"url": "https://cdn.example.com/large.jpg", "width": 1080, "height": 1350},
                        ]
                    },
                }
            ]
        }
    }
    carousel_payload = {
        "xdt_api__v1__media__shortcode__web_info": {
            "items": [
                {
                    "media_type": 8,
                    "caption": {"text": "Carousel full caption"},
                    "carousel_media": [
                        {
                            "media_type": 1,
                            "image_versions2": {
                                "candidates": [
                                    {"url": "https://cdn.example.com/c1_low.jpg", "width": 400, "height": 400},
                                    {"url": "https://cdn.example.com/c1_hi.jpg", "width": 1080, "height": 1080},
                                ]
                            },
                        },
                        {
                            "media_type": 2,
                            "video_versions": [{"url": "https://cdn.example.com/c2.mp4"}],
                            "image_versions2": {
                                "candidates": [
                                    {"url": "https://cdn.example.com/c2_cover.jpg", "width": 1080, "height": 1920},
                                ]
                            },
                        },
                    ],
                }
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if "/SINGLE1/" in request.url.path:
            return httpx.Response(200, text=_wrap_ssr_html(single_payload))
        return httpx.Response(200, text=_wrap_ssr_html(carousel_payload))

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            single = await fetch_instagram_post_detail(
                "https://www.instagram.com/p/SINGLE1/", "natgeo", client=client
            )
            carousel = await fetch_instagram_post_detail(
                "https://www.instagram.com/p/CAR1/", "natgeo", client=client
            )
            return single, carousel

    single, carousel = asyncio.run(_run())
    assert single == ("Single photo full caption", ["https://cdn.example.com/large.jpg"], False)
    assert carousel == (
        "Carousel full caption",
        ["https://cdn.example.com/c1_hi.jpg", "https://cdn.example.com/c2_cover.jpg"],
        True,
    )


def test_missing_cookie_or_sessionid_degrades_gracefully(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))
    src = _make_source()

    async def _run_both():
        timeline = await fetch_instagram_user_timeline(src, "subscriptions", "我的订阅")
        detail = await fetch_instagram_post_detail("https://www.instagram.com/p/ABC123/", src.name)
        return timeline, detail

    # Case 1: no cookie file
    t1, d1 = asyncio.run(_run_both())
    assert t1 == []
    assert d1 is None

    # Case 2: cookie file without sessionid
    _write_instagram_cookie_file(tmp_path, sessionid=None)
    t2, d2 = asyncio.run(_run_both())
    assert t2 == []
    assert d2 is None

    # Case 3: cookie file with empty sessionid
    _write_instagram_cookie_file(tmp_path, sessionid="")
    t3, d3 = asyncio.run(_run_both())
    assert t3 == []
    assert d3 is None


def test_fetch_subscription_auto_routes_instagram(monkeypatch):
    called: list[str] = []

    async def fake_ig_timeline(source: NewsSource, planet_slug: str, planet_name: str):
        called.append(source.url)
        return []

    monkeypatch.setattr(
        "app.services.subscription_fetcher.fetch_instagram_user_timeline",
        fake_ig_timeline,
    )

    src = _make_source(url="https://www.instagram.com/openai/")

    async def _run():
        async with httpx.AsyncClient() as client:
            return await fetch_subscription_auto(client, src, "subscriptions", "我的订阅")

    res = asyncio.run(_run())
    assert res == []
    assert called == ["https://www.instagram.com/openai/"]


def test_instagram_article_markdown_download_and_archive(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
    reset_storage_for_tests()
    try:
        fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 2048

        async def fake_detail(url: str, source_name: str = ""):
            return ("Full IG caption text", ["https://cdn.example.com/photo.jpg"], False)

        monkeypatch.setattr(
            "app.services.article_summarizer.fetch_instagram_post_detail",
            fake_detail,
        )

        class _FakeResp:
            def __init__(self):
                self.headers = {"content-type": "image/jpeg"}
                self.content = fake_jpg

            def raise_for_status(self):
                return None

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url: str, **kwargs):
                return _FakeResp()

        monkeypatch.setattr("app.services.article_summarizer.httpx.AsyncClient", _FakeAsyncClient)

        planet = Planet(
            id=6,
            slug="subscriptions",
            name="我的订阅",
            english_name="Subscriptions",
            color_primary="#38bdf8",
            sort_order=6,
        )
        item = NewsItem(
            id=901,
            planet_id=6,
            source_name="natgeo",
            url="https://www.instagram.com/p/IG901/",
            url_hash="hash901",
            original_title="IG Post",
            title_zh="IG 图文测试",
            raw_excerpt="short",
            summary_zh="summary",
            digest_date="2026-12-02",
            published_at=datetime.now(timezone.utc),
            content_type="article",
        )

        md, saved_path = asyncio.run(fetch_subscription_article_markdown(item, planet))
        assert "Full IG caption text" in md
        assert "![Instagram 配图](assets/2026-12-02_IG_图文测试_901/img_01.jpg)" in md
        assert "[点击阅读原文](https://www.instagram.com/p/IG901/)" in md
        assert (tmp_path / saved_path).is_file()
    finally:
        reset_storage_for_tests()


def test_instagram_missing_cookie_records_alert(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))
    src = _make_source()

    items = asyncio.run(fetch_instagram_user_timeline(src, "subscriptions", "我的订阅"))
    assert items == []

    alerts = cookie_alerts.list_cookie_alerts()
    assert len(alerts) == 1
    assert alerts[0]["platform"] == "instagram"
    assert alerts[0]["reason"] == "missing_cookie"
    assert alerts[0]["source_name"] == src.name


def test_instagram_redirect_and_missing_data_record_cookie_expired_alert(tmp_path: Path, monkeypatch):
    _write_instagram_cookie_file(tmp_path, "sess_expired")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    async def fake_playwright_empty(profile_url: str, jar, timeout_seconds: int = 25):
        return None, False

    monkeypatch.setattr(
        "app.services.instagram_fetcher._fetch_instagram_timeline_via_playwright",
        fake_playwright_empty,
    )
    src = _make_source()

    async def _run_with_handler(handler):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await fetch_instagram_user_timeline(
                src, "subscriptions", "我的订阅", client=client
            )

    # Case 1: redirected to homepage
    def home_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/natgeo/":
            return httpx.Response(302, headers={"Location": "https://www.instagram.com/"})
        return httpx.Response(200, text="<html></html>")

    assert asyncio.run(_run_with_handler(home_redirect)) == []
    alerts = cookie_alerts.list_cookie_alerts()
    assert len(alerts) == 1
    assert alerts[0]["platform"] == "instagram"
    assert alerts[0]["reason"] == "cookie_expired"

    cookie_alerts.clear_cookie_alert("instagram")

    # Case 2: redirected to login page
    def login_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/natgeo/":
            return httpx.Response(
                302,
                headers={"Location": "https://www.instagram.com/accounts/login/?next=%2Fnatgeo%2F"},
            )
        return httpx.Response(200, text="<html></html>")

    assert asyncio.run(_run_with_handler(login_redirect)) == []
    alerts = cookie_alerts.list_cookie_alerts()
    assert len(alerts) == 1
    assert alerts[0]["platform"] == "instagram"
    assert alerts[0]["reason"] == "cookie_expired"

    cookie_alerts.clear_cookie_alert("instagram")

    # Case 3: 200 HTML without timeline connection JSON
    def missing_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>empty</body></html>")

    assert asyncio.run(_run_with_handler(missing_json)) == []
    alerts = cookie_alerts.list_cookie_alerts()
    assert len(alerts) == 1
    assert alerts[0]["platform"] == "instagram"
    assert alerts[0]["reason"] == "cookie_expired"


def test_instagram_timeline_success_clears_cookie_alert(tmp_path: Path, monkeypatch):
    _write_instagram_cookie_file(tmp_path, "sess_ok")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    cookie_alerts.record_cookie_alert(
        "instagram",
        "cookie_expired",
        "Instagram Cookie 已失效",
        cookie_path="backend/data/cookies/instagram.txt",
        source_name="National Geographic",
    )
    assert len(cookie_alerts.list_cookie_alerts()) == 1

    html_body = _wrap_ssr_html({"xdt_api__v1__feed__user_timeline_graphql_connection": {"edges": []}})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await fetch_instagram_user_timeline(
                _make_source(), "subscriptions", "我的订阅", client=client
            )

    items = asyncio.run(_run())
    assert items == []
    assert cookie_alerts.list_cookie_alerts() == []


def test_instagram_ssr_empty_falls_back_to_playwright_and_clears_alert(tmp_path: Path, monkeypatch):
    _write_instagram_cookie_file(tmp_path, "sess_ok")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    cookie_alerts.record_cookie_alert(
        "instagram",
        "cookie_expired",
        "Instagram Cookie 已失效",
        cookie_path="backend/data/cookies/instagram.txt",
        source_name="National Geographic",
    )
    assert len(cookie_alerts.list_cookie_alerts()) == 1

    tz = ZoneInfo(settings.scheduler_timezone)
    now_local = datetime.now(tz)
    today_ts = int(now_local.timestamp())
    old_ts = int((now_local - timedelta(days=5)).timestamp())

    pw_calls: list[str] = []

    async def fake_playwright_success(profile_url: str, jar, timeout_seconds: int = 25):
        pw_calls.append(profile_url)
        return (
            {
                "edges": [
                    {
                        "node": {
                            "code": "OLD_POST",
                            "taken_at": old_ts,
                            "media_type": 1,
                            "caption": {"text": "Old post"},
                        }
                    },
                    {
                        "node": {
                            "code": "PW_REEL_TODAY",
                            "taken_at": today_ts,
                            "product_type": "clips",
                            "media_type": 2,
                            "video_versions": [{"url": "https://cdn.example.com/pw.mp4"}],
                            "caption": {"text": "Playwright fallback reel"},
                        }
                    },
                ]
            },
            False,
        )

    monkeypatch.setattr(
        "app.services.instagram_fetcher._fetch_instagram_timeline_via_playwright",
        fake_playwright_success,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>no embedded json</body></html>")

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await fetch_instagram_user_timeline(
                _make_source(), "subscriptions", "我的订阅", client=client
            )

    items = asyncio.run(_run())
    assert pw_calls == ["https://www.instagram.com/natgeo/"]
    assert len(items) == 1
    assert items[0].url == "https://www.instagram.com/reel/PW_REEL_TODAY/"
    assert items[0].content_type == "video"
    assert items[0].title == "Playwright fallback reel"
    assert cookie_alerts.list_cookie_alerts() == []


def test_instagram_playwright_fallback_empty_still_records_alert(tmp_path: Path, monkeypatch):
    _write_instagram_cookie_file(tmp_path, "sess_expired")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))
    cookie_alerts.clear_cookie_alert("instagram")

    pw_calls: list[str] = []

    async def fake_playwright_empty(profile_url: str, jar, timeout_seconds: int = 25):
        pw_calls.append(profile_url)
        return None, False

    monkeypatch.setattr(
        "app.services.instagram_fetcher._fetch_instagram_timeline_via_playwright",
        fake_playwright_empty,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>empty</body></html>")

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await fetch_instagram_user_timeline(
                _make_source(), "subscriptions", "我的订阅", client=client
            )

    items = asyncio.run(_run())
    assert pw_calls == ["https://www.instagram.com/natgeo/"]
    assert items == []
    alerts = cookie_alerts.list_cookie_alerts()
    assert len(alerts) == 1
    assert alerts[0]["platform"] == "instagram"
    assert alerts[0]["reason"] == "cookie_expired"
