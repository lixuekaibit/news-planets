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
from app.models import NewsItem, NewsSource, Planet
from app.services.article_summarizer import (
    fetch_subscription_article_markdown,
    rewrite_markdown_media_urls,
)
from app.services.cookie_store import (
    build_ytdlp_cookie_args,
    load_httpx_cookies,
    resolve_cookie_file,
)
from app.services.source_loader import sync_sources_from_yaml
from app.services.subscription_fetcher import is_within_recent_two_days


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
    saved_file = Path(saved_path)
    assert saved_file.is_file()
    assert "](assets/2026-11-30_测试订阅图文_999/img_01.png)" in md

    downloaded_img = saved_file.parent / "assets" / "2026-11-30_测试订阅图文_999" / "img_01.png"
    assert downloaded_img.is_file()
    assert downloaded_img.read_bytes() == fake_png

    rewritten = rewrite_markdown_media_urls(md, saved_path)
    assert "](/api/media/file?path=wechat/assets/2026-11-30_%E6%B5%8B%E8%AF%95%E8%AE%A2%E9%98%85%E5%9B%BE%E6%96%87_999/img_01.png)" in rewritten


def test_media_file_endpoint_image_range_and_traversal(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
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
