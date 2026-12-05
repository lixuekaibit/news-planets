from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.models import NewsItem, NewsSource, Planet
from app.services.article_summarizer import fetch_subscription_article_markdown
from app.services.cookie_alerts import clear_cookie_alert, list_cookie_alerts
from app.services.fetcher import compute_url_hash
from app.services.storage import reset_storage_for_tests
from app.services.subscription_fetcher import fetch_subscription_auto
from app.services.xhs_fetcher import (
    _parse_xhs_note_timestamp,
    extract_xhs_note_id,
    extract_xhs_user_id,
    fetch_xhs_note_detail,
    fetch_xhs_user_timeline,
    is_xhs_url,
    parse_xhs_initial_state,
)


def _write_xhs_cookie_file(cookies_dir: Path, web_session: str | None = "valid_xhs_session") -> Path:
    cookies_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = cookies_dir / "xhs.txt"
    lines = ["# Netscape HTTP Cookie File"]
    if web_session is not None:
        lines.append(f".xiaohongshu.com\tTRUE\t/\tTRUE\t2147483647\tweb_session\t{web_session}")
    else:
        lines.append(".xiaohongshu.com\tTRUE\t/\tTRUE\t2147483647\ta1\tdummy_a1")
    cookie_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cookie_path


def _wrap_xhs_html(state_js: str) -> str:
    return (
        "<!DOCTYPE html><html><head></head><body>"
        f"<script>window.__INITIAL_STATE__={state_js};</script>"
        "</body></html>"
    )


def _make_source(
    url: str = "https://www.xiaohongshu.com/user/profile/5f1234567890abcdef123456",
    max_items: int = 10,
) -> NewsSource:
    return NewsSource(
        id=1,
        planet_id=6,
        name="小红书测试博主",
        url=url,
        source_type="subscription_auto",
        max_items=max_items,
        enabled=True,
    )


def _hex_note_id(ts_sec: int, suffix: str = "0000000000000001") -> str:
    return f"{ts_sec:08x}{suffix}"


def test_xhs_url_user_id_and_note_id_parsing():
    assert is_xhs_url("https://www.xiaohongshu.com/user/profile/5f1234567890abcdef123456") is True
    assert is_xhs_url("https://xiaohongshu.com/explore/674d1234000000001a02b3c4") is True
    assert is_xhs_url("http://xhslink.com/a/AbCdEf") is True
    assert is_xhs_url("https://notxiaohongshu.com/user/profile/123") is False
    assert is_xhs_url("https://example.com/") is False

    assert (
        extract_xhs_user_id("https://www.xiaohongshu.com/user/profile/5f1234567890abcdef123456?xsec_source=pc")
        == "5f1234567890abcdef123456"
    )
    assert extract_xhs_user_id("https://www.xiaohongshu.com/explore/674d1234000000001a02b3c4") is None
    assert extract_xhs_user_id("https://example.com/user/profile/123") is None

    note_id = "674d1234000000001a02b3c4"
    assert extract_xhs_note_id(f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=abc") == note_id
    assert extract_xhs_note_id(f"https://www.xiaohongshu.com/discovery/item/{note_id}") == note_id
    assert (
        extract_xhs_note_id(f"https://www.xiaohongshu.com/user/profile/5f1234567890abcdef123456/{note_id}")
        == note_id
    )
    assert extract_xhs_note_id("https://www.xiaohongshu.com/explore/not_a_24_hex_id") is None


def test_parse_xhs_initial_state_sanitizes_js_literals_outside_strings():
    raw_js = (
        '{"user":{"loggedIn":true,"empty":undefined,"badNum":NaN,'
        '"inf":Infinity,"negInf":-Infinity,"voidVal":void 0,'
        '"keepText":"literal undefined and NaN and Infinity inside string"}}'
    )
    parsed = parse_xhs_initial_state(_wrap_xhs_html(raw_js))
    assert parsed is not None
    user = parsed["user"]
    assert user["loggedIn"] is True
    assert user["empty"] is None
    assert user["badNum"] is None
    assert user["inf"] is None
    assert user["negInf"] is None
    assert user["voidVal"] is None
    assert user["keepText"] == "literal undefined and NaN and Infinity inside string"


def test_parse_xhs_note_timestamp_prefers_ms_then_note_id_hex_fallback():
    ts_card_ms = 1733155200000  # 2024-12-02T16:00:00Z
    ts_id_sec = 1700000000
    note_id = _hex_note_id(ts_id_sec)

    dt_from_card = _parse_xhs_note_timestamp({"time": ts_card_ms}, note_id)
    assert dt_from_card == datetime.fromtimestamp(ts_card_ms / 1000.0, tz=timezone.utc)

    dt_from_id = _parse_xhs_note_timestamp({}, note_id)
    assert dt_from_id == datetime.fromtimestamp(ts_id_sec, tz=timezone.utc)

    assert _parse_xhs_note_timestamp({}, "invalid_id") is None


def test_fetch_xhs_user_timeline_window_dedup_types_and_alerts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))
    clear_cookie_alert("xhs")

    # 1. Missing cookie file -> records xhs alert
    missing_items = asyncio.run(
        fetch_xhs_user_timeline(_make_source(), "subscriptions", "我的订阅")
    )
    assert missing_items == []
    alerts = list_cookie_alerts()
    assert any(a["platform"] == "xhs" and a["platform_label"] == "小红书" and a["reason"] == "missing_cookie" for a in alerts)

    # 2. Valid cookie, but redirected to rednote.com -> records invalid_cookie alert
    _write_xhs_cookie_file(tmp_path, "sess_ok")

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.xiaohongshu.com":
            return httpx.Response(302, headers={"Location": "https://www.rednote.com/login"})
        return httpx.Response(200, text="<html>login</html>")

    async def _run_redirect():
        transport = httpx.MockTransport(redirect_handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await fetch_xhs_user_timeline(_make_source(), "subscriptions", "我的订阅", client=client)

    assert asyncio.run(_run_redirect()) == []
    alerts = list_cookie_alerts()
    assert any(a["platform"] == "xhs" and a["reason"] == "invalid_cookie" for a in alerts)

    # 3. Successful SSR response -> clears xhs alert, filters old pinned, distinguishes article/video, decouples url_hash
    tz = ZoneInfo(settings.scheduler_timezone)
    now_local = datetime.now(tz)
    today_sec = int(now_local.timestamp())
    yesterday_ms = int((now_local - timedelta(days=1)).timestamp() * 1000)
    old_ms = int((now_local - timedelta(days=5)).timestamp() * 1000)

    old_id = _hex_note_id(int((now_local - timedelta(days=5)).timestamp()), "0000000000000001")
    video_id = _hex_note_id(today_sec, "0000000000000002")
    article_id = _hex_note_id(today_sec, "0000000000000003")

    state_payload = {
        "user": {
            "loggedIn": True,
            "userPageData": {"basicInfo": {"nickname": "测试作者"}},
            "notes": [
                [
                    {
                        "noteId": old_id,
                        "xsecToken": "tok_old",
                        "noteCard": {"type": "normal", "displayTitle": "置顶旧帖", "time": old_ms},
                    },
                    {
                        "noteId": video_id,
                        "xsecToken": "tok_vid_1",
                        "noteCard": {"type": "video", "displayTitle": "今日视频笔记", "time": today_sec * 1000},
                    },
                    # Same noteId with different xsecToken -> must deduplicate via paramless url_hash
                    {
                        "noteId": video_id,
                        "xsecToken": "tok_vid_2",
                        "noteCard": {"type": "video", "displayTitle": "重复视频笔记", "time": today_sec * 1000},
                    },
                    {
                        "noteId": article_id,
                        "xsecToken": "tok_art_1",
                        "noteCard": {"type": "normal", "displayTitle": "昨日图文笔记", "time": yesterday_ms},
                    },
                ]
            ],
        }
    }
    html_body = _wrap_xhs_html(json.dumps(state_payload))

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})

    async def _run_ok():
        transport = httpx.MockTransport(ok_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_xhs_user_timeline(_make_source(max_items=5), "subscriptions", "我的订阅", client=client)

    items = asyncio.run(_run_ok())
    assert [a for a in list_cookie_alerts() if a["platform"] == "xhs"] == []
    assert len(items) == 2

    assert items[0].content_type == "video"
    assert items[0].title == "今日视频笔记"
    assert "xsec_token=tok_vid_1" in items[0].url
    assert items[0].url_hash == compute_url_hash(f"https://www.xiaohongshu.com/explore/{video_id}")

    assert items[1].content_type == "article"
    assert items[1].title == "昨日图文笔记"
    assert "xsec_token=tok_art_1" in items[1].url
    assert items[1].url_hash == compute_url_hash(f"https://www.xiaohongshu.com/explore/{article_id}")


def test_fetch_xhs_note_detail_extracts_text_images_and_video(tmp_path: Path, monkeypatch):
    _write_xhs_cookie_file(tmp_path, "sess_ok")
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    note_id = "674d1234000000001a02b3c4"
    detail_state = {
        "note": {
            "noteDetailMap": {
                note_id: {
                    "note": {
                        "title": "笔记标题",
                        "desc": "这是小红书正文内容。\n第二段详情。",
                        "imageList": [
                            {"urlDefault": "http://sns-img.xhscdn.com/img1.jpg"},
                            {
                                "infoList": [
                                    {"imageScene": "WB_PRV", "url": "https://sns-img.xhscdn.com/img2_prv.jpg"},
                                    {"imageScene": "WB_DFT", "url": "https://sns-img.xhscdn.com/img2_dft.jpg"},
                                ]
                            },
                        ],
                        "video": {
                            "media": {
                                "stream": {
                                    "h264": [{"masterUrl": "http://sns-video.xhscdn.com/v1.mp4"}]
                                }
                            }
                        },
                    }
                }
            }
        }
    }
    html_body = _wrap_xhs_html(json.dumps(detail_state))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_xhs_note_detail(
                f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=abc",
                "小红书测试博主",
                client=client,
            )

    detail = asyncio.run(_run())
    assert detail is not None
    full_text, image_urls, video_url = detail
    assert full_text == "笔记标题\n\n这是小红书正文内容。\n第二段详情。"
    assert image_urls == [
        "https://sns-img.xhscdn.com/img1.jpg",
        "https://sns-img.xhscdn.com/img2_dft.jpg",
    ]
    assert video_url == "https://sns-video.xhscdn.com/v1.mp4"


def test_subscription_auto_routes_xhs_url(monkeypatch):
    called: list[str] = []

    async def fake_xhs_timeline(source: NewsSource, planet_slug: str, planet_name: str):
        called.append(source.url)
        return []

    monkeypatch.setattr("app.services.subscription_fetcher.fetch_xhs_user_timeline", fake_xhs_timeline)

    source = _make_source()

    async def _run():
        async with httpx.AsyncClient() as client:
            return await fetch_subscription_auto(client, source, "subscriptions", "我的订阅")

    res = asyncio.run(_run())
    assert res == []
    assert called == [source.url]


def test_fetch_subscription_article_markdown_xhs_archive(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path))
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path / "cookies"))
    reset_storage_for_tests()
    try:
        note_url = "https://www.xiaohongshu.com/explore/674d1234000000001a02b3c4?xsec_token=tok123"

        async def fake_detail(url: str, source_name: str = ""):
            return (
                "小红书完整正文内容",
                ["https://sns-img.xhscdn.com/p1.jpg"],
                "",
            )

        async def fake_download_images(client, image_urls, referer_url, assets_dir, rel_prefix):
            return {"https://sns-img.xhscdn.com/p1.jpg": f"{rel_prefix}/01.jpg"}

        monkeypatch.setattr("app.services.article_summarizer.fetch_xhs_note_detail", fake_detail)
        monkeypatch.setattr("app.services.article_summarizer._download_article_images", fake_download_images)

        planet = Planet(id=6, slug="subscriptions", name="我的订阅", description="", sort_order=6)
        item = NewsItem(
            id=99,
            planet_id=6,
            source_name="小红书测试博主",
            original_title="测试图文",
            url=note_url,
            url_hash=compute_url_hash("https://www.xiaohongshu.com/explore/674d1234000000001a02b3c4"),
            digest_date="2026-12-03",
            title_zh="测试图文",
            summary_zh="摘要",
            raw_excerpt="摘录",
            content_type="article",
        )

        md, saved_path = asyncio.run(fetch_subscription_article_markdown(item, planet))
        assert "小红书完整正文内容" in md
        assert "![小红书配图](assets/2026-12-03_测试图文_99/01.jpg)" in md
        assert f"[点击阅读原文]({note_url})" in md
        assert (tmp_path / saved_path).is_file()
        assert Path(saved_path).parent.name == "xhs"
    finally:
        reset_storage_for_tests()
