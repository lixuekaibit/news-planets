from __future__ import annotations

import asyncio
import sys
import types
from datetime import datetime, timedelta
from http.cookiejar import Cookie, MozillaCookieJar
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.config import settings
from app.database import init_db
from app.main import app
from app.models import NewsSource
from app.services import cookie_alerts, subscription_fetcher
from app.services.douyin_fetcher import (
    extract_douyin_sec_uid,
    fetch_douyin_user_timeline,
    is_douyin_url,
    netscape_jar_to_playwright_cookies,
    parse_douyin_aweme_list,
)


def _make_source(
    url: str = "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
    source_type: str = "subscription_video",
    max_items: int = 10,
) -> NewsSource:
    return NewsSource(
        id=1,
        planet_id=6,
        name="浙大猫学长",
        url=url,
        source_type=source_type,
        max_items=max_items,
        enabled=True,
    )


def test_is_douyin_url_and_extract_sec_uid():
    assert is_douyin_url("https://www.douyin.com/user/MS4wLjABAAAA123") is True
    assert is_douyin_url("https://v.douyin.com/iRNB2abc/") is True
    assert is_douyin_url("https://www.iesdouyin.com/share/user/MS4wLjABAAAA_xyz") is True
    assert is_douyin_url("https://sub.douyin.com/video/123") is True
    assert is_douyin_url("https://notdouyin.com/user/MS4wLjABAAAA123") is False
    assert is_douyin_url("https://example.com/") is False

    assert (
        extract_douyin_sec_uid("https://www.douyin.com/user/MS4wLjABAAAA_gr4GldpYARx-VmGCOQ")
        == "MS4wLjABAAAA_gr4GldpYARx-VmGCOQ"
    )
    assert (
        extract_douyin_sec_uid("https://www.iesdouyin.com/share/user/MS4wLjABAAAA_xyz123?from=1")
        == "MS4wLjABAAAA_xyz123"
    )
    assert extract_douyin_sec_uid("https://www.douyin.com/video/7400000000") is None
    assert extract_douyin_sec_uid("https://example.com/user/abc") is None


def test_netscape_jar_to_playwright_cookies():
    assert netscape_jar_to_playwright_cookies(None) == []

    jar = MozillaCookieJar()
    jar.set_cookie(
        Cookie(
            version=0,
            name="sessionid",
            value="abc123",
            port=None,
            port_specified=False,
            domain=".douyin.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=2147483647,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
        )
    )
    jar.set_cookie(
        Cookie(
            version=0,
            name="ttwid",
            value="xyz",
            port=None,
            port_specified=False,
            domain=".douyin.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
        )
    )

    pw_cookies = netscape_jar_to_playwright_cookies(jar)
    assert len(pw_cookies) == 2
    assert pw_cookies[0] == {
        "name": "sessionid",
        "value": "abc123",
        "domain": ".douyin.com",
        "path": "/",
        "secure": True,
        "httpOnly": False,
        "expires": 2147483647,
    }
    assert pw_cookies[1] == {
        "name": "ttwid",
        "value": "xyz",
        "domain": ".douyin.com",
        "path": "/",
        "secure": False,
        "httpOnly": False,
    }


def test_parse_douyin_aweme_list():
    tz = ZoneInfo(settings.scheduler_timezone)
    now_local = datetime.now(tz)
    today_ts = int(now_local.timestamp())
    yesterday_ts = int((now_local - timedelta(days=1)).timestamp())
    old_ts = int((now_local - timedelta(days=4)).timestamp())
    ref_date = now_local.date().isoformat()

    aweme_list = [
        # Too old -> skipped
        {
            "aweme_id": "1000",
            "desc": "Old post",
            "create_time": old_ts,
            "aweme_type": 4,
        },
        # Video today
        {
            "aweme_id": "2001",
            "desc": "今日AI大模型实测",
            "create_time": today_ts,
            "aweme_type": 4,
        },
        # Duplicate of 2001 -> deduplicated
        {
            "aweme_id": "2001",
            "desc": "Duplicate",
            "create_time": today_ts,
            "aweme_type": 4,
        },
        # Image note via aweme_type == 68
        {
            "aweme_id": "2002",
            "desc": "图文笔记测试",
            "create_time": yesterday_ts,
            "aweme_type": 68,
        },
        # Image note via images list + empty desc fallback
        {
            "aweme_id": "2003",
            "desc": "",
            "create_time": today_ts,
            "images": [{"url_list": ["https://img.example.com/1.jpg"]}],
        },
        # Extra video beyond max_items=3
        {
            "aweme_id": "2004",
            "desc": "Fourth item",
            "create_time": today_ts,
            "aweme_type": 4,
        },
    ]

    items = parse_douyin_aweme_list(
        aweme_list,
        _make_source(max_items=3),
        "subscriptions",
        "我的订阅",
        reference_date=ref_date,
    )

    assert len(items) == 3

    assert items[0].url == "https://www.douyin.com/video/2001"
    assert items[0].content_type == "video"
    assert items[0].title == "今日AI大模型实测"

    assert items[1].url == "https://www.douyin.com/note/2002"
    assert items[1].content_type == "article"
    assert items[1].title == "图文笔记测试"

    assert items[2].url == "https://www.douyin.com/note/2003"
    assert items[2].content_type == "article"
    assert items[2].title == "抖音作品 2003"


def test_cookie_alerts_record_list_clear_and_memory_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    assert cookie_alerts.list_cookie_alerts() == []

    recorded = cookie_alerts.record_cookie_alert(
        "douyin",
        "missing_cookie",
        "未找到抖音 Cookie 文件",
        cookie_path="backend/data/cookies/douyin.txt",
        source_name="浙大猫学长",
    )
    assert recorded["platform"] == "douyin"
    assert recorded["platform_label"] == "抖音"
    assert recorded["reason"] == "missing_cookie"
    assert recorded["updated_at"]

    alerts = cookie_alerts.list_cookie_alerts()
    assert len(alerts) == 1
    assert alerts[0]["source_name"] == "浙大猫学长"
    assert (tmp_path / "cookie_alerts.json").is_file()

    cookie_alerts.clear_cookie_alert("douyin")
    assert cookie_alerts.list_cookie_alerts() == []

    # Fallback to in-memory store when cookies_dir is unwritable (e.g., points to a regular file)
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("x", encoding="utf-8")
    monkeypatch.setattr(settings, "cookies_dir", str(blocker_file))

    cookie_alerts.record_cookie_alert("x", "expired", "X Cookie expired")
    mem_alerts = cookie_alerts.list_cookie_alerts()
    assert len(mem_alerts) == 1
    assert mem_alerts[0]["platform_label"] == "X"
    cookie_alerts.clear_cookie_alert("x")
    assert cookie_alerts.list_cookie_alerts() == []


def test_cookie_alerts_auto_clear_when_cookie_file_updated(tmp_path: Path, monkeypatch):
    import os
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))

    cookie_alerts.record_cookie_alert(
        "douyin",
        "verification_required",
        "抖音 Cookie 已失效",
        cookie_path="backend/data/cookies/douyin.txt",
        source_name="浙大猫学长",
    )
    assert len(cookie_alerts.list_cookie_alerts()) == 1

    # Write a newer non-empty douyin.txt -> alert should auto-clear on next list_cookie_alerts()
    cookie_file = tmp_path / "douyin.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsid\tabc\n", encoding="utf-8")
    future_ts = cookie_file.stat().st_mtime + 5.0
    os.utime(cookie_file, (future_ts, future_ts))

    assert cookie_alerts.list_cookie_alerts() == []
    # Also verify persisted cookie_alerts.json is cleaned
    assert (tmp_path / "cookie_alerts.json").read_text(encoding="utf-8").strip() == "{}"


def test_parse_douyin_search_payload():
    from app.services.douyin_fetcher import parse_douyin_search_payload

    payload = {
        "status_code": 0,
        "data": [
            {
                "type": 1,
                "aweme_info": {
                    "aweme_id": "75000001",
                    "desc": "AI 编程实战教程",
                    "author": {"nickname": "码农小王"},
                    "statistics": {"digg_count": 3200},
                    "create_time": 1764800000,
                    "video": {"duration": 62000},
                },
            },
            {
                "aweme_id": "75000001",
                "desc": "重复项应去重",
            },
            {
                "aweme_id": "75000002",
                "desc": "Vibe Coding 提效指南",
                "author": {"nickname": "AI探索者"},
                "statistics": {"digg_count": 1500},
                "create_time": 1764801000,
                "duration": 45000,
            },
        ],
    }

    parsed = parse_douyin_search_payload(payload, max_items=10)
    assert len(parsed) == 2
    assert parsed[0]["item_id"] == "75000001"
    assert parsed[0]["nickname"] == "码农小王"
    assert parsed[0]["digg_count"] == 3200
    assert parsed[0]["duration_ms"] == 62000
    assert parsed[0]["link"] == "https://www.douyin.com/video/75000001"
    assert parsed[1]["item_id"] == "75000002"


def test_api_status_includes_cookie_alerts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))
    monkeypatch.setattr(settings, "app_access_token", "test-secret-passcode")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)
    monkeypatch.setattr(settings, "cookie_secure", False)

    init_db()
    cookie_alerts.record_cookie_alert(
        "douyin",
        "verification_required",
        "抖音 Cookie 已失效",
        cookie_path="backend/data/cookies/douyin.txt",
        source_name="浙大猫学长",
    )

    with TestClient(app) as client:
        login_res = client.post("/api/auth/login", json={"passcode": "test-secret-passcode"})
        assert login_res.status_code == 200

        status_res = client.get("/api/status")
        assert status_res.status_code == 200
        body = status_res.json()
        assert "cookie_alerts" in body
        assert len(body["cookie_alerts"]) == 1
        assert body["cookie_alerts"][0]["platform"] == "douyin"
        assert body["cookie_alerts"][0]["platform_label"] == "抖音"


def test_subscription_fetcher_routes_douyin_urls(monkeypatch):
    called: list[str] = []

    async def _fake_fetch_douyin(source: NewsSource, planet_slug: str, planet_name: str):
        called.append(f"{source.source_type}:{source.url}")
        return []

    monkeypatch.setattr(subscription_fetcher, "fetch_douyin_user_timeline", _fake_fetch_douyin)

    video_src = _make_source(source_type="subscription_video")
    auto_src = _make_source(source_type="subscription_auto")

    asyncio.run(
        subscription_fetcher.fetch_subscription_video(None, video_src, "subscriptions", "我的订阅")
    )
    asyncio.run(
        subscription_fetcher.fetch_subscription_auto(None, auto_src, "subscriptions", "我的订阅")
    )

    assert called == [
        "subscription_video:https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        "subscription_auto:https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
    ]


def test_douyin_timeline_aborts_stylesheet_and_uses_commit_wait(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path))
    cookie_file = tmp_path / "douyin.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tabc123\n",
        encoding="utf-8",
    )

    route_actions: list[tuple[str, str]] = []
    goto_calls: list[dict] = []

    class _FakeRoute:
        def __init__(self, resource_type: str):
            self.request = types.SimpleNamespace(resource_type=resource_type)

        async def abort(self):
            route_actions.append((self.request.resource_type, "abort"))

        async def continue_(self):
            route_actions.append((self.request.resource_type, "continue"))

    class _FakeResponse:
        url = "https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id=MS4wLjABAAAA_test_uid"

        async def json(self):
            return {"status_code": 0, "aweme_list": []}

    class _FakePage:
        def __init__(self):
            self._route_handler = None
            self._response_handlers = []

        async def route(self, pattern: str, handler):
            self._route_handler = handler

        def on(self, event: str, handler):
            if event == "response":
                self._response_handlers.append(handler)

        async def goto(self, url: str, **kwargs):
            goto_calls.append({"url": url, **kwargs})
            for rtype in ("image", "media", "font", "stylesheet", "xhr", "document"):
                await self._route_handler(_FakeRoute(rtype))
            for cb in self._response_handlers:
                await cb(_FakeResponse())

        async def title(self):
            return "抖音"

    class _FakeContext:
        async def add_cookies(self, cookies):
            return None

        async def new_page(self):
            return _FakePage()

        async def close(self):
            return None

    class _FakeBrowser:
        async def new_context(self, **kwargs):
            return _FakeContext()

        async def close(self):
            return None

    class _FakeChromium:
        async def launch(self, **kwargs):
            return _FakeBrowser()

    class _FakePlaywrightCM:
        async def __aenter__(self):
            return types.SimpleNamespace(chromium=_FakeChromium())

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_pw_module = types.ModuleType("playwright.async_api")
    fake_pw_module.async_playwright = lambda: _FakePlaywrightCM()
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_module)

    items = asyncio.run(
        fetch_douyin_user_timeline(_make_source(), "subscriptions", "我的订阅")
    )
    assert items == []
    assert len(goto_calls) == 1
    assert goto_calls[0]["wait_until"] == "commit"
    assert ("stylesheet", "abort") in route_actions
    assert ("image", "abort") in route_actions
    assert ("media", "abort") in route_actions
    assert ("font", "abort") in route_actions
    assert ("xhr", "continue") in route_actions
    assert ("document", "continue") in route_actions
