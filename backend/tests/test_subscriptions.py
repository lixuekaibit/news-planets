from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models import FetchRun, NewsItem, NewsSource, Planet
from app.services import pipeline as pipeline_module
from app.services.article_summarizer import (
    fetch_article_full_text,
    fetch_subscription_article_markdown,
    is_anti_bot_verification_page,
    rewrite_markdown_media_urls,
)
from app.services.cookie_store import (
    build_ytdlp_cookie_args,
    load_httpx_cookies,
    resolve_cookie_file,
)
from app.services.fetcher import RawNewsCandidate, compute_url_hash
from app.services.source_loader import sync_sources_from_yaml
from app.services.storage import reset_storage_for_tests
from app.services.subscription_fetcher import (
    compute_content_fingerprint,
    fetch_subscription_auto,
    fetch_wechat_album,
    is_meaningful_subscription_item,
    is_wechat_album_url,
    is_within_recent_two_days,
)
from app.services import x_fetcher
from app.services.x_fetcher import (
    _parse_tweet_node,
    extract_x_screen_name,
    extract_x_tweet_id,
    fetch_x_user_timeline,
    is_x_url,
)


def test_sync_subscriptions_yaml_to_planet(tmp_path: Path):
    sub_yaml = tmp_path / "subscriptions.yaml"
    sub_yaml.write_text(
        "subscriptions:\n"
        "  - name: OpenAI Blog\n"
        "    url: https://openai.com/news/rss.xml\n"
        "    type: subscription_feed\n"
        "    max_items: 8\n",
        encoding="utf-8",
    )

    init_db()
    db = SessionLocal()
    try:
        sync_sources_from_yaml(db, subscriptions_path=str(sub_yaml))
        planet = db.query(Planet).filter(Planet.slug == "subscriptions").first()
        assert planet is not None
        assert planet.name == "我的订阅"

        src = (
            db.query(NewsSource)
            .filter(
                NewsSource.planet_id == planet.id,
                NewsSource.url == "https://openai.com/news/rss.xml",
            )
            .first()
        )
        assert src is not None
        assert src.source_type == "subscription_feed"
        assert src.max_items == 8
        assert src.enabled is True

        # Remove from subscriptions.yaml -> old source should be disabled
        sub_yaml.write_text("subscriptions: []\n", encoding="utf-8")
        sync_sources_from_yaml(db, subscriptions_path=str(sub_yaml))
        db.refresh(src)
        assert src.enabled is False
    finally:
        # Clean up test source so local dev DB stays clean
        planet = db.query(Planet).filter(Planet.slug == "subscriptions").first()
        if planet:
            db.query(NewsSource).filter(
                NewsSource.planet_id == planet.id,
                NewsSource.url == "https://openai.com/news/rss.xml",
            ).delete()
            db.commit()
        db.close()


def test_is_within_recent_two_days():
    tz_name = "Asia/Shanghai"
    ref_date = "2026-11-30"

    today_dt = datetime(2026, 11, 30, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    yesterday_dt = datetime(2026, 11, 29, 23, 30, tzinfo=timezone(timedelta(hours=8)))
    two_days_ago_dt = datetime(2026, 11, 28, 23, 59, tzinfo=timezone(timedelta(hours=8)))
    future_dt = datetime(2026, 12, 1, 0, 5, tzinfo=timezone(timedelta(hours=8)))

    assert is_within_recent_two_days(today_dt, tz_name, ref_date) is True
    assert is_within_recent_two_days(yesterday_dt, tz_name, ref_date) is True
    assert is_within_recent_two_days(two_days_ago_dt, tz_name, ref_date) is False
    assert is_within_recent_two_days(future_dt, tz_name, ref_date) is False
    assert is_within_recent_two_days(None, tz_name, ref_date) is False


def test_subscription_article_image_download_and_rewrite(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
    reset_storage_for_tests()

    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 2048
    html_body = (
        "<html><body><article>"
        "<h2>核心看点</h2>"
        "<p>这是一篇测试订阅图文，包含原图。</p>"
        '<img data-src="https://mp.weixin.qq.com/img/pic1.png" alt="测试图" />'
        "</article></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "pic1.png" in str(request.url):
            return httpx.Response(
                200,
                content=fake_png,
                headers={"content-type": "image/png"},
            )
        return httpx.Response(
            200,
            text=html_body,
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)

    planet = Planet(id=6, slug="subscriptions", name="我的订阅", english_name="Subscriptions")
    item = NewsItem(
        id=999,
        planet_id=6,
        digest_date="2026-11-30",
        source_name="WeChat Sub",
        url="https://mp.weixin.qq.com/s/test-article",
        url_hash="test-hash-999",
        original_title="Test Subscription Article",
        title_zh="测试订阅图文",
        summary_zh="摘要",
        content_type="article",
    )

    md, saved_path = asyncio.run(fetch_subscription_article_markdown(item, planet))
    saved_file = tmp_path / saved_path
    assert saved_file.is_file()
    assert "](assets/2026-11-30_测试订阅图文_999/img_01.png)" in md

    downloaded_img = saved_file.parent / "assets" / "2026-11-30_测试订阅图文_999" / "img_01.png"
    assert downloaded_img.is_file()
    assert downloaded_img.read_bytes() == fake_png

    rewritten = rewrite_markdown_media_urls(md, saved_path)
    assert "](/api/media/file?path=wechat/assets/2026-11-30_%E6%B5%8B%E8%AF%95%E8%AE%A2%E9%98%85%E5%9B%BE%E6%96%87_999/img_01.png)" in rewritten


def test_media_file_endpoint_image_range_and_traversal(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
    reset_storage_for_tests()
    monkeypatch.setattr(settings, "app_access_token", "")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)

    img_dir = tmp_path / "wechat" / "assets"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_path = img_dir / "sample.png"
    img_bytes = b"\x89PNG\r\n\x1a\n" + b"A" * 100
    img_path.write_bytes(img_bytes)

    video_dir = tmp_path / "youtube"
    video_dir.mkdir(parents=True, exist_ok=True)
    video_path = video_dir / "clip.mp4"
    video_bytes = b"0123456789ABCDEF" * 4
    video_path.write_bytes(video_bytes)

    with TestClient(app) as client:
        # Image fetch
        r_img = client.get("/api/media/file?path=wechat/assets/sample.png")
        assert r_img.status_code == 200
        assert r_img.content == img_bytes

        # Video Range fetch
        r_vid = client.get(
            "/api/media/file?path=youtube/clip.mp4",
            headers={"Range": "bytes=4-15"},
        )
        assert r_vid.status_code == 206
        assert r_vid.headers.get("accept-ranges") == "bytes"
        assert r_vid.headers.get("content-range") == f"bytes 4-15/{len(video_bytes)}"
        assert r_vid.content == video_bytes[4:16]

        # Path traversal blocked
        r_trav = client.get("/api/media/file?path=../../etc/passwd")
        assert r_trav.status_code in (400, 403, 404)

        # Absolute path blocked
        r_abs = client.get("/api/media/file?path=/etc/passwd")
        assert r_abs.status_code in (400, 403)

        # Disallowed extension blocked
        txt_file = tmp_path / "secret.txt"
        txt_file.write_text("nope", encoding="utf-8")
        r_ext = client.get("/api/media/file?path=secret.txt")
        assert r_ext.status_code == 403


def test_cookie_store_resolution_and_ytdlp_args(tmp_path: Path, monkeypatch):
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "cookies_dir", str(cookies_dir))
    monkeypatch.setattr(settings, "ytdlp_cookies_from_browser", "chrome")

    # No cookie files yet -> falls back to --cookies-from-browser
    assert resolve_cookie_file("https://www.youtube.com/watch?v=abc") is None
    assert build_ytdlp_cookie_args("https://www.youtube.com/watch?v=abc") == [
        "--cookies-from-browser",
        "chrome",
    ]

    # Generic cookies.txt
    generic_cookie = cookies_dir / "cookies.txt"
    generic_cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    assert resolve_cookie_file("https://www.youtube.com/watch?v=abc") == generic_cookie

    # Platform-specific youtube.txt takes precedence over cookies.txt
    yt_cookie = cookies_dir / "youtube.txt"
    yt_cookie.write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\t1\n",
        encoding="utf-8",
    )
    assert resolve_cookie_file("https://www.youtube.com/watch?v=abc") == yt_cookie
    assert build_ytdlp_cookie_args("https://www.youtube.com/watch?v=abc") == [
        "--cookies",
        str(yt_cookie),
    ]
    jar = load_httpx_cookies("https://www.youtube.com/watch?v=abc")
    assert jar is not None


def test_refresh_unknown_planet_returns_404(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    init_db()

    with TestClient(app) as client:
        res = client.post(
            "/api/refresh",
            json={"planet_slug": "nonexistent-planet"},
            headers={"X-Admin-Key": "test-admin-key"},
        )
        assert res.status_code == 404
        assert res.json()["detail"] == "Planet not found"


def test_run_daily_fetch_single_planet_and_cooldown_isolation(tmp_path: Path, monkeypatch):
    orig_sub_path = settings.subscriptions_config_path
    sub_yaml = tmp_path / "subscriptions.yaml"
    test_url = "https://example.com/test-sub-rss.xml"
    sub_yaml.write_text(
        "subscriptions:\n"
        "  - name: Test Sub Feed\n"
        f"    url: {test_url}\n"
        "    type: subscription_feed\n"
        "    max_items: 5\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "subscriptions_config_path", str(sub_yaml))
    monkeypatch.setattr(settings, "refresh_cooldown_seconds", 120)
    monkeypatch.setattr(pipeline_module, "_last_run_monotonic_by_scope", {})

    called_planets: list[str] = []

    async def fake_fetch_source(client, src, planet_slug, planet_name):
        called_planets.append(planet_slug)
        return []

    monkeypatch.setattr(pipeline_module, "fetch_source", fake_fetch_source)

    init_db()
    run_id: int | None = None
    try:
        status_code, _, run = asyncio.run(
            pipeline_module.run_daily_fetch(
                planet_slug="subscriptions",
                use_ai=False,
                force=True,
            )
        )
        assert status_code == "ok"
        assert run is not None
        run_id = run.id
        assert run.trigger_type == "manual:subscriptions"
        assert len(called_planets) >= 1
        assert set(called_planets) == {"subscriptions"}

        assert pipeline_module.cooldown_remaining_seconds("subscriptions") > 0
        assert pipeline_module.cooldown_remaining_seconds("world-news") == 0
        assert pipeline_module.cooldown_remaining_seconds() == 0

        cooldown_status, _, _ = asyncio.run(
            pipeline_module.run_daily_fetch(
                planet_slug="subscriptions",
                use_ai=False,
                force=False,
            )
        )
        assert cooldown_status == "cooldown"
    finally:
        db = SessionLocal()
        try:
            db.query(NewsSource).filter(NewsSource.url == test_url).delete()
            if run_id is not None:
                db.query(FetchRun).filter(FetchRun.id == run_id).delete()
            db.commit()
            sync_sources_from_yaml(db, subscriptions_path=orig_sub_path)
        finally:
            db.close()


def test_x_url_and_id_extractors():
    assert is_x_url("https://x.com/elonmusk") is True
    assert is_x_url("https://twitter.com/OpenAI/status/1234567890") is True
    assert is_x_url("https://example.com/x.com") is False

    assert extract_x_screen_name("https://x.com/elonmusk") == "elonmusk"
    assert extract_x_screen_name("https://twitter.com/OpenAI?s=20") == "OpenAI"
    assert extract_x_screen_name("https://x.com/home") is None
    assert extract_x_screen_name("https://x.com/explore") is None
    assert extract_x_screen_name("https://x.com/search?q=ai") is None
    assert extract_x_screen_name("https://x.com/i/status/12345") is None

    assert extract_x_tweet_id("https://x.com/OpenAI/status/1899123456789012345") == "1899123456789012345"
    assert extract_x_tweet_id("https://twitter.com/i/status/987654321?s=20") == "987654321"
    assert extract_x_tweet_id("https://x.com/OpenAI") is None


def test_parse_x_tweet_node_variants():
    # 1. Normal tweet with multiple photos
    normal_node = {
        "__typename": "Tweet",
        "rest_id": "1001",
        "core": {"user_results": {"result": {"legacy": {"screen_name": "alice"}}}},
        "legacy": {
            "created_at": "Mon Nov 30 08:00:00 +0000 2026",
            "full_text": "First line summary\nSecond line details.",
            "extended_entities": {
                "media": [
                    {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/img1.jpg"},
                    {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/img2.png"},
                ]
            },
        },
    }
    parsed_normal = _parse_tweet_node(normal_node, "fallback")
    assert parsed_normal is not None
    assert parsed_normal["id"] == "1001"
    assert parsed_normal["url"] == "https://x.com/alice/status/1001"
    assert parsed_normal["title"] == "First line summary"
    assert parsed_normal["content_type"] == "article"
    assert parsed_normal["has_video"] is False
    assert parsed_normal["image_urls"] == [
        "https://pbs.twimg.com/media/img1.jpg?name=large",
        "https://pbs.twimg.com/media/img2.png?name=large",
    ]
    assert parsed_normal["published_at"] == datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)

    # 2. Long-form note_tweet wrapped in TweetWithVisibilityResults + video
    note_node = {
        "__typename": "TweetWithVisibilityResults",
        "tweet": {
            "rest_id": "1002",
            "core": {"user_results": {"result": {"legacy": {"screen_name": "bob"}}}},
            "note_tweet": {
                "note_tweet_results": {
                    "result": {
                        "text": "Full long-form note tweet body that exceeds 280 chars without truncation."
                    }
                }
            },
            "legacy": {
                "created_at": "Mon Nov 30 09:30:00 +0000 2026",
                "full_text": "Truncated legacy text...",
                "extended_entities": {
                    "media": [
                        {"type": "video", "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/v1.jpg"}
                    ]
                },
            },
        },
    }
    parsed_note = _parse_tweet_node(note_node, "fallback")
    assert parsed_note is not None
    assert parsed_note["text"].startswith("Full long-form note tweet body")
    assert parsed_note["content_type"] == "video"
    assert parsed_note["has_video"] is True
    assert parsed_note["image_urls"] == []

    # 3. Retweet preserves outer rest_id & created_at, uses original text & media, annotates RT @author
    rt_node = {
        "__typename": "Tweet",
        "rest_id": "1003",
        "core": {"user_results": {"result": {"legacy": {"screen_name": "retweeter"}}}},
        "legacy": {
            "created_at": "Mon Nov 30 10:15:00 +0000 2026",
            "full_text": "RT @orig: truncated...",
            "retweeted_status_result": {
                "result": {
                    "rest_id": "9999",
                    "core": {"user_results": {"result": {"legacy": {"screen_name": "orig"}}}},
                    "note_tweet": {
                        "note_tweet_results": {"result": {"text": "Original full post from orig."}}
                    },
                    "legacy": {
                        "created_at": "Sun Nov 29 01:00:00 +0000 2026",
                        "full_text": "Original short text",
                        "extended_entities": {
                            "media": [
                                {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/rt_pic.jpg"}
                            ]
                        },
                    },
                }
            },
        },
    }
    parsed_rt = _parse_tweet_node(rt_node, "fallback")
    assert parsed_rt is not None
    assert parsed_rt["id"] == "1003"
    assert parsed_rt["url"] == "https://x.com/retweeter/status/1003"
    assert parsed_rt["published_at"] == datetime(2026, 11, 30, 10, 15, tzinfo=timezone.utc)
    assert parsed_rt["text"] == "RT @orig: Original full post from orig."
    assert parsed_rt["image_urls"] == ["https://pbs.twimg.com/media/rt_pic.jpg?name=large"]
    assert parsed_rt["content_type"] == "article"


def test_fetch_x_user_timeline_filters_recent_two_days_and_types(tmp_path: Path, monkeypatch):
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    x_cookie = cookies_dir / "x.txt"
    x_cookie.write_text(
        "# Netscape HTTP Cookie File\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\ttest_auth_token_123\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\ttest_ct0_456\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "cookies_dir", str(cookies_dir))
    monkeypatch.setattr(x_fetcher, "_query_id_cache", None)
    monkeypatch.setattr(x_fetcher, "_query_id_cache_ts", 0.0)

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%a %b %d %H:%M:%S +0000 %Y")
    yesterday_str = (now_utc - timedelta(days=1)).strftime("%a %b %d %H:%M:%S +0000 %Y")
    old_str = (now_utc - timedelta(days=4)).strftime("%a %b %d %H:%M:%S +0000 %Y")

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str == "https://x.com/testuser":
            return httpx.Response(
                200,
                text='<script src="https://abs.twimg.com/responsive-web/client-web/main.abc123.js"></script>',
                headers={"content-type": "text/html"},
            )
        if "main.abc123.js" in url_str:
            return httpx.Response(
                200,
                text='queryId:"QID_USER",operationName:"UserByScreenName" queryId:"QID_TWEETS",operationName:"UserTweets"',
                headers={"content-type": "application/javascript"},
            )
        if "/UserByScreenName" in url_str:
            assert request.headers.get("x-csrf-token") == "test_ct0_456"
            return httpx.Response(
                200,
                json={"data": {"user": {"result": {"rest_id": "424242"}}}},
            )
        if "/UserTweets" in url_str:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "user": {
                            "result": {
                                "timeline_v2": {
                                    "timeline": {
                                        "instructions": [
                                            {
                                                "type": "TimelineAddEntries",
                                                "entries": [
                                                    {
                                                        "entryId": "tweet-201",
                                                        "content": {
                                                            "itemContent": {
                                                                "tweet_results": {
                                                                    "result": {
                                                                        "rest_id": "201",
                                                                        "legacy": {
                                                                            "created_at": today_str,
                                                                            "full_text": "Today photo post",
                                                                            "extended_entities": {
                                                                                "media": [
                                                                                    {
                                                                                        "type": "photo",
                                                                                        "media_url_https": "https://pbs.twimg.com/media/p1.jpg",
                                                                                    }
                                                                                ]
                                                                            },
                                                                        },
                                                                    }
                                                                }
                                                            }
                                                        },
                                                    },
                                                    {
                                                        "entryId": "tweet-202",
                                                        "content": {
                                                            "itemContent": {
                                                                "tweet_results": {
                                                                    "result": {
                                                                        "rest_id": "202",
                                                                        "legacy": {
                                                                            "created_at": yesterday_str,
                                                                            "full_text": "Yesterday video post",
                                                                            "extended_entities": {
                                                                                "media": [
                                                                                    {
                                                                                        "type": "video",
                                                                                        "media_url_https": "https://pbs.twimg.com/media/v1.jpg",
                                                                                    }
                                                                                ]
                                                                            },
                                                                        },
                                                                    }
                                                                }
                                                            }
                                                        },
                                                    },
                                                    {
                                                        "entryId": "tweet-203",
                                                        "content": {
                                                            "itemContent": {
                                                                "tweet_results": {
                                                                    "result": {
                                                                        "rest_id": "203",
                                                                        "legacy": {
                                                                            "created_at": old_str,
                                                                            "full_text": "Old post should be filtered out",
                                                                        },
                                                                    }
                                                                }
                                                            }
                                                        },
                                                    },
                                                ],
                                            }
                                        ]
                                    }
                                }
                            }
                        }
                    }
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)

    source = NewsSource(
        id=1,
        planet_id=6,
        name="Test X Account",
        url="https://x.com/testuser",
        source_type="subscription_auto",
        max_items=10,
        enabled=True,
    )
    items = asyncio.run(fetch_x_user_timeline(source, "subscriptions", "我的订阅"))
    assert len(items) == 2
    assert items[0].url == "https://x.com/testuser/status/201"
    assert items[0].content_type == "article"
    assert items[1].url == "https://x.com/testuser/status/202"
    assert items[1].content_type == "video"


def test_is_meaningful_subscription_item():
    assert is_meaningful_subscription_item("🤣🤣🤣") is False
    assert is_meaningful_subscription_item("https://t.co/abc123") is False
    assert is_meaningful_subscription_item("RT @alice: https://x.com/alice/status/1") is False
    assert is_meaningful_subscription_item("哈哈哈") is False
    assert is_meaningful_subscription_item("nice!", "RT @bob: ok") is False

    assert (
        is_meaningful_subscription_item(
            "OpenAI 发布了最新的推理模型，支持多模态输入与更长上下文。"
        )
        is True
    )
    assert (
        is_meaningful_subscription_item(
            "OpenAI just released a major update for developers today."
        )
        is True
    )
    assert is_meaningful_subscription_item("Vlog", "", content_type="video") is True
    assert is_meaningful_subscription_item("🤣🤣🤣", "", content_type="video") is True


def test_compute_content_fingerprint():
    fp_rt = compute_content_fingerprint(
        "RT @a: 相同长正文内容用于测试跨账号转发指纹一致 https://t.co/1"
    )
    fp_orig = compute_content_fingerprint(
        "相同长正文内容用于测试跨账号转发指纹一致 https://t.co/2"
    )
    assert fp_rt != ""
    assert fp_rt == fp_orig

    fp_en_1 = compute_content_fingerprint(
        "RT @alice: Major AI announcement coming next week for developers https://t.co/1"
    )
    fp_en_2 = compute_content_fingerprint(
        "major ai announcement coming next week for developers https://t.co/2"
    )
    assert fp_en_1 != ""
    assert fp_en_1 == fp_en_2

    assert compute_content_fingerprint("hi https://t.co/1") == ""


def test_run_daily_fetch_filters_noise_and_duplicate_content(tmp_path: Path, monkeypatch):
    orig_sub_path = settings.subscriptions_config_path
    sub_yaml = tmp_path / "subscriptions.yaml"
    feed_url = "https://example.com/test-sub-filter-rss.xml"
    sub_yaml.write_text(
        "subscriptions:\n"
        "  - name: Test Sub Filter\n"
        f"    url: {feed_url}\n"
        "    type: subscription_feed\n"
        "    max_items: 10\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "subscriptions_config_path", str(sub_yaml))
    monkeypatch.setattr(pipeline_module, "_last_run_monotonic_by_scope", {})

    now_utc = datetime.now(timezone.utc)
    url_noise = "https://x.com/noise/status/9001"
    url_orig = "https://x.com/alice/status/9002"
    url_dup = "https://x.com/bob/status/9003"
    url_video = "https://youtube.com/watch?v=testshort9004"
    url_second_run_dup = "https://x.com/carol/status/9005"

    call_count = {"n": 0}

    async def fake_fetch_source(client, src, planet_slug, planet_name):
        if src.url != feed_url:
            return []
        call_count["n"] += 1
        if call_count["n"] == 1:
            return [
                RawNewsCandidate(
                    planet_id=src.planet_id,
                    planet_slug=planet_slug,
                    planet_name=planet_name,
                    source_name=src.name,
                    url=url_noise,
                    url_hash=compute_url_hash(url_noise),
                    title="🤣🤣🤣",
                    excerpt="https://t.co/onlylink",
                    published_at=now_utc,
                    content_type="article",
                ),
                RawNewsCandidate(
                    planet_id=src.planet_id,
                    planet_slug=planet_slug,
                    planet_name=planet_name,
                    source_name=src.name,
                    url=url_orig,
                    url_hash=compute_url_hash(url_orig),
                    title="深度解析：下一代大模型架构演进与推理优化实践指南",
                    excerpt="",
                    published_at=now_utc,
                    content_type="article",
                ),
                RawNewsCandidate(
                    planet_id=src.planet_id,
                    planet_slug=planet_slug,
                    planet_name=planet_name,
                    source_name=src.name,
                    url=url_dup,
                    url_hash=compute_url_hash(url_dup),
                    title="RT @alice: 深度解析：下一代大模型架构演进与推理优化实践指南 https://t.co/dup",
                    excerpt="",
                    published_at=now_utc,
                    content_type="article",
                ),
                RawNewsCandidate(
                    planet_id=src.planet_id,
                    planet_slug=planet_slug,
                    planet_name=planet_name,
                    source_name=src.name,
                    url=url_video,
                    url_hash=compute_url_hash(url_video),
                    title="Demo",
                    excerpt="",
                    published_at=now_utc,
                    content_type="video",
                ),
            ]
        return [
            RawNewsCandidate(
                planet_id=src.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=src.name,
                url=url_second_run_dup,
                url_hash=compute_url_hash(url_second_run_dup),
                title="RT @bob: 深度解析：下一代大模型架构演进与推理优化实践指南 https://t.co/dup2",
                excerpt="",
                published_at=now_utc,
                content_type="article",
            )
        ]

    monkeypatch.setattr(pipeline_module, "fetch_source", fake_fetch_source)

    init_db()
    run_ids: list[int] = []
    test_hashes = [
        compute_url_hash(u)
        for u in (url_noise, url_orig, url_dup, url_video, url_second_run_dup)
    ]
    try:
        status_1, _, run_1 = asyncio.run(
            pipeline_module.run_daily_fetch(
                planet_slug="subscriptions",
                use_ai=False,
                force=True,
            )
        )
        assert status_1 == "ok"
        assert run_1 is not None
        run_ids.append(run_1.id)
        assert run_1.saved_count == 2

        db = SessionLocal()
        try:
            saved_urls = {
                row.url
                for row in db.query(NewsItem)
                .filter(NewsItem.url_hash.in_(test_hashes))
                .all()
            }
            assert saved_urls == {url_orig, url_video}
        finally:
            db.close()

        status_2, _, run_2 = asyncio.run(
            pipeline_module.run_daily_fetch(
                planet_slug="subscriptions",
                use_ai=False,
                force=True,
            )
        )
        assert status_2 == "ok"
        assert run_2 is not None
        run_ids.append(run_2.id)
        assert run_2.saved_count == 0
    finally:
        db = SessionLocal()
        try:
            db.query(NewsItem).filter(NewsItem.url_hash.in_(test_hashes)).delete(
                synchronize_session=False
            )
            db.query(NewsSource).filter(NewsSource.url == feed_url).delete()
            if run_ids:
                db.query(FetchRun).filter(FetchRun.id.in_(run_ids)).delete(
                    synchronize_session=False
                )
            db.commit()
            sync_sources_from_yaml(db, subscriptions_path=orig_sub_path)
        finally:
            db.close()


def test_is_wechat_album_url():
    assert (
        is_wechat_album_url(
            "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=MzA3&action=getalbum&album_id=123#wechat_redirect"
        )
        is True
    )
    assert is_wechat_album_url("https://MP.WEIXIN.QQ.COM/mp/appmsgalbum?album_id=123") is True
    assert is_wechat_album_url("https://mp.weixin.qq.com/s/abcdefg") is False
    assert is_wechat_album_url("https://example.com/mp/appmsgalbum?album_id=123") is False


def test_fetch_wechat_album_filters_dates_and_handles_single_dict():
    now_ts = int(datetime.now(timezone.utc).timestamp())
    old_ts = int((datetime.now(timezone.utc) - timedelta(days=10)).timestamp())
    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        if "single=1" in str(request.url):
            payload = {
                "base_resp": {"ret": 0},
                "getalbum_resp": {
                    "article_list": {
                        "title": "Single Dict Article",
                        "url": "http://mp.weixin.qq.com/s?__biz=MzA3&mid=200&idx=1&sn=abc",
                        "create_time": str(now_ts),
                    }
                },
            }
        else:
            payload = {
                "base_resp": {"ret": 0},
                "getalbum_resp": {
                    "article_list": [
                        {
                            "title": "Recent WeChat Album Article",
                            "url": "http://mp.weixin.qq.com/s?__biz=MzA3&mid=100&idx=1&sn=xyz&utm_source=wx",
                            "create_time": now_ts,
                        },
                        {
                            "title": "Old WeChat Album Article",
                            "url": "https://mp.weixin.qq.com/s?__biz=MzA3&mid=99&idx=1&sn=old",
                            "create_time": old_ts,
                        },
                    ]
                },
            }
        return httpx.Response(200, json=payload)

    source = NewsSource(
        id=1,
        planet_id=6,
        name="WeChat Album",
        url="https://mp.weixin.qq.com/mp/appmsgalbum?__biz=MzA3&action=getalbum&album_id=123",
        source_type="subscription_auto",
        max_items=8,
    )

    async def run_cases():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            items = await fetch_subscription_auto(client, source, "subscriptions", "我的订阅")
            single_source = NewsSource(
                id=2,
                planet_id=6,
                name="WeChat Album Single",
                url="https://mp.weixin.qq.com/mp/appmsgalbum?__biz=MzA3&album_id=456&single=1",
                source_type="subscription_auto",
                max_items=12,
            )
            single_items = await fetch_wechat_album(client, single_source, "subscriptions", "我的订阅")
        return items, single_items

    items, single_items = asyncio.run(run_cases())

    assert len(captured_urls) == 2
    assert "f=json" in captured_urls[0]
    assert "count=10" in captured_urls[0]
    assert "f=json" in captured_urls[1]
    assert "count=12" in captured_urls[1]

    assert len(items) == 1
    assert items[0].title == "Recent WeChat Album Article"
    assert items[0].url.startswith("https://mp.weixin.qq.com/s?")
    assert "utm_source" not in items[0].url
    assert items[0].published_at == datetime.fromtimestamp(now_ts, tz=timezone.utc)
    assert items[0].content_type == "article"

    assert len(single_items) == 1
    assert single_items[0].title == "Single Dict Article"
    assert single_items[0].url == "https://mp.weixin.qq.com/s?__biz=MzA3&mid=200&idx=1&sn=abc"
    assert single_items[0].published_at == datetime.fromtimestamp(now_ts, tz=timezone.utc)


def test_is_anti_bot_verification_page():
    assert is_anti_bot_verification_page("") is False

    captcha_html = (
        "<html><head><title>验证</title></head>"
        "<body><div>当前环境异常，完成验证后即可继续访问</div>"
        "<script>var url = '/mp/wappoc_appmsgcaptcha?poc_token=abc';</script>"
        "</body></html>"
    )
    assert is_anti_bot_verification_page(captcha_html) is True

    normal_article_html = (
        "<html><body><div id=\"js_content\">"
        + ("这是一篇正常的微信公众号长文章正文内容。" * 120)
        + "</div></body></html>"
    )
    assert len(normal_article_html) > 2000
    assert is_anti_bot_verification_page(normal_article_html) is False


def test_fetch_subscription_article_markdown_blocks_wechat_captcha_without_caching(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
    reset_storage_for_tests()

    captcha_html = (
        "<html><body><p>当前环境异常，完成验证后即可继续访问</p>"
        "<a href='/mp/wappoc_appmsgcaptcha'>去验证</a></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=captcha_html,
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)

    planet = Planet(id=6, slug="subscriptions", name="我的订阅", english_name="Subscriptions")
    item = NewsItem(
        id=1001,
        planet_id=6,
        digest_date="2026-12-02",
        source_name="WeChat Sub",
        url="https://mp.weixin.qq.com/s/blocked-article",
        url_hash="blocked-hash-1001",
        original_title="Blocked WeChat Article",
        title_zh="被验证拦截的微信文章",
        summary_zh="这是原有摘要内容",
        content_type="article",
    )

    md, saved_path = asyncio.run(fetch_subscription_article_markdown(item, planet))
    assert saved_path == ""
    assert list(tmp_path.rglob("*.md")) == []
    assert "被验证拦截的微信文章" in md
    assert "人机安全验证" in md
    assert "这是原有摘要内容" in md
    assert f"[点击打开原文并手动完成验证]({item.url})" in md


def test_fetch_article_full_text_returns_empty_on_wechat_captcha(monkeypatch):
    captcha_html = (
        "<html><body><article><p>当前环境异常，完成验证后即可继续访问</p>"
        "<script>location.href='wappoc_appmsgcaptcha'</script></article></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=captcha_html,
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)

    text = asyncio.run(fetch_article_full_text("https://mp.weixin.qq.com/s/blocked", "WeChat"))
    assert text == ""


def test_media_file_video_range_capping_and_head(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
    reset_storage_for_tests()
    monkeypatch.setattr(settings, "video_range_chunk_bytes", 16)
    monkeypatch.setattr(settings, "app_access_token", "")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)

    video_dir = tmp_path / "youtube"
    video_dir.mkdir(parents=True, exist_ok=True)
    video_path = video_dir / "stream.mp4"
    video_bytes = bytes(range(100))
    video_path.write_bytes(video_bytes)

    with TestClient(app) as client:
        # HEAD returns metadata headers without body
        r_head = client.head("/api/media/file?path=youtube/stream.mp4")
        assert r_head.status_code == 200
        assert r_head.headers.get("accept-ranges") == "bytes"
        assert r_head.headers.get("cache-control") == "private, max-age=86400"
        assert r_head.headers.get("etag")
        assert r_head.headers.get("content-length") == str(len(video_bytes))
        assert r_head.content == b""

        # Open-ended Range is capped to video_range_chunk_bytes
        r_open = client.get(
            "/api/media/file?path=youtube/stream.mp4",
            headers={"Range": "bytes=0-"},
        )
        assert r_open.status_code == 206
        assert r_open.headers.get("content-range") == "bytes 0-15/100"
        assert r_open.headers.get("content-length") == "16"
        assert r_open.headers.get("etag") == r_head.headers.get("etag")
        assert r_open.content == video_bytes[0:16]

        # Continuation Range also capped to 16 bytes
        r_cont = client.get(
            "/api/media/file?path=youtube/stream.mp4",
            headers={"Range": "bytes=16-"},
        )
        assert r_cont.status_code == 206
        assert r_cont.headers.get("content-range") == "bytes 16-31/100"
        assert r_cont.content == video_bytes[16:32]

        # Oversized explicit Range is capped to 16 bytes
        r_big = client.get(
            "/api/media/file?path=youtube/stream.mp4",
            headers={"Range": "bytes=10-80"},
        )
        assert r_big.status_code == 206
        assert r_big.headers.get("content-range") == "bytes 10-25/100"
        assert r_big.content == video_bytes[10:26]

        # Short explicit Range is honored as requested
        r_short = client.get(
            "/api/media/file?path=youtube/stream.mp4",
            headers={"Range": "bytes=0-1"},
        )
        assert r_short.status_code == 206
        assert r_short.headers.get("content-range") == "bytes 0-1/100"
        assert r_short.content == video_bytes[0:2]


def test_rate_limit_exempts_media_file_and_security_headers_present():
    from fastapi import FastAPI
    from app.security import RateLimitMiddleware, SecurityHeadersMiddleware

    sub_app = FastAPI()
    sub_app.add_middleware(SecurityHeadersMiddleware)
    sub_app.add_middleware(RateLimitMiddleware, max_requests_per_minute=2)

    @sub_app.get("/api/media/file")
    def fake_media():
        return {"ok": True}

    @sub_app.get("/api/other")
    def fake_other():
        return {"ok": True}

    with TestClient(sub_app) as client:
        for _ in range(4):
            r_media = client.get("/api/media/file")
            assert r_media.status_code == 200
            assert r_media.headers.get("x-content-type-options") == "nosniff"
            assert r_media.headers.get("x-frame-options") == "DENY"
            assert r_media.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
            assert r_media.headers.get("permissions-policy") == "camera=(), microphone=(), geolocation=()"
            assert "default-src 'self'" in (r_media.headers.get("content-security-policy") or "")

        assert client.get("/api/other").status_code == 200
        assert client.get("/api/other").status_code == 200
        r_limited = client.get("/api/other")
        assert r_limited.status_code == 429
        assert r_limited.headers.get("retry-after") == "60"


def test_remux_mp4_faststart_success_and_fallback(tmp_path: Path, monkeypatch):
    import shutil
    from app.services import article_summarizer as summarizer_mod

    video_path = tmp_path / "clip.mp4"
    original_bytes = b"original-mp4-bytes"
    video_path.write_bytes(original_bytes)

    monkeypatch.setattr(shutil, "which", lambda _bin: "/usr/bin/ffmpeg")

    # 1. Success replaces original atomically and cleans up temp file
    class FakeSuccessProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_exec_success(*cmd, **_kwargs):
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"faststart-mp4-bytes")
        return FakeSuccessProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_success)
    result = asyncio.run(summarizer_mod._remux_mp4_faststart(video_path))
    assert result == video_path
    assert video_path.read_bytes() == b"faststart-mp4-bytes"
    assert not video_path.with_name("clip.faststart.tmp.mp4").exists()

    # 2. Failure preserves original and cleans up temp file
    video_path.write_bytes(original_bytes)

    class FakeFailProc:
        returncode = 1

        async def communicate(self):
            return b"", b"remux error"

    async def fake_exec_fail(*cmd, **_kwargs):
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"partial-corrupt")
        return FakeFailProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_fail)
    result_fail = asyncio.run(summarizer_mod._remux_mp4_faststart(video_path))
    assert result_fail == video_path
    assert video_path.read_bytes() == original_bytes
    assert not video_path.with_name("clip.faststart.tmp.mp4").exists()


def test_is_meaningful_subscription_item_cjk_and_short_noise():
    # Chinese short titles (>= 4 CJK chars) are preserved
    assert is_meaningful_subscription_item("那些绝美的诗句【五】") is True
    assert is_meaningful_subscription_item("今日分享") is True

    # Very short Chinese noise (<= 3 CJK chars) and short English noise are filtered
    assert is_meaningful_subscription_item("打卡") is False
    assert is_meaningful_subscription_item("早安呀") is False
    assert is_meaningful_subscription_item("gm") is False
    assert is_meaningful_subscription_item("RT @alice: https://t.co/xyz nice") is False

    # Longer English content and video items are preserved
    assert is_meaningful_subscription_item("OpenAI releases new model") is True
    assert is_meaningful_subscription_item("gm", content_type="video") is True


def test_curate_planet_news_keep_all_batches_and_backfills_missing(monkeypatch):
    import json
    import shutil
    from app.services import ai_processor

    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(shutil, "which", lambda _bin: "/usr/bin/agy")

    candidates = [
        RawNewsCandidate(
            planet_id=6,
            planet_slug="subscriptions",
            planet_name="我的订阅",
            source_name="XHS Sub",
            url=f"https://www.xiaohongshu.com/explore/{i}",
            url_hash=f"hash-{i}",
            title=f"测试笔记标题 {i}",
            excerpt=f"测试笔记摘要内容 {i}",
            published_at=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
            base_score=50 + i,
            content_type="article",
        )
        for i in range(30)
    ]

    batch_sizes: list[int] = []

    class FakeProc:
        def __init__(self, stdout_data: bytes):
            self.returncode = 0
            self._stdout_data = stdout_data

        async def communicate(self):
            return self._stdout_data, b""

    async def fake_exec(*cmd, **_kwargs):
        prompt = cmd[-1]
        marker = "<UNTRUSTED_NEWS_DATA>\n"
        start = prompt.index(marker) + len(marker)
        end = prompt.index("\n</UNTRUSTED_NEWS_DATA>")
        payload = json.loads(prompt[start:end])
        batch_sizes.append(len(payload))

        # Deliberately omit the last item(s) in each batch to verify fallback backfill
        keep_count = len(payload) - 2 if len(payload) == 25 else len(payload) - 1
        items = [
            {
                "id": row["id"],
                "title_zh": f"AI整理-{row['title']}",
                "summary_zh": f"AI摘要-{row['id']}",
                "hot_score": 90 - row["id"],
                "tags": ["订阅"],
            }
            for row in payload[:keep_count]
        ]
        return FakeProc(json.dumps({"items": items}, ensure_ascii=False).encode("utf-8"))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    curated, ai_used = asyncio.run(
        ai_processor.curate_planet_news(
            planet_name="我的订阅",
            planet_description="个人订阅动态",
            candidates=candidates,
            use_ai=True,
            keep_all=True,
        )
    )

    assert ai_used is True
    assert batch_sizes == [25, 5]
    assert len(curated) == 30
    assert {item.candidate.url_hash for item in curated} == {c.url_hash for c in candidates}

    ai_items = [item for item in curated if item.ai_processed]
    fallback_items = [item for item in curated if not item.ai_processed]
    assert len(ai_items) == 27
    assert len(fallback_items) == 3
    assert [item.hot_score for item in curated] == sorted(
        (item.hot_score for item in curated), reverse=True
    )
