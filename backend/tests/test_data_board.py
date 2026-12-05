from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal, init_db
from app.main import app
from app.services import data_board
from app.services.data_board import (
    DataProviderError,
    DataTabNotFoundError,
    clear_data_cache,
    get_data_config,
    read_data_content,
    refresh_data_content,
    resolve_archive_path,
)
from app.services.douyin_cli_client import DouyinCliAuthError, DouyinComment, DouyinVideoItem
from app.services.source_loader import sync_sources_from_yaml
from app.services.storage import reset_storage_for_tests


@pytest.fixture()
def data_env(tmp_path, monkeypatch):
    archive_dir = tmp_path / "res"
    archive_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "md_archive_dir", str(archive_dir))
    clear_data_cache()
    reset_storage_for_tests()
    yield archive_dir
    clear_data_cache()
    reset_storage_for_tests()


@pytest.fixture()
def client(data_env, monkeypatch):
    monkeypatch.setattr(settings, "app_access_token", "test-secret-passcode")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)

    init_db()
    db = SessionLocal()
    try:
        sync_sources_from_yaml(db)
    finally:
        db.close()

    with TestClient(app) as tc:
        yield tc


def test_load_data_config_filters_disabled(tmp_path, monkeypatch):
    cfg_file = tmp_path / "data_tabs.yaml"
    cfg_file.write_text(
        """
sources:
  - id: douyu
    name: 斗鱼
    description: 斗鱼榜单
    enabled: true
    categories:
      - id: daily
        name: 日排名
        provider: douyu_bear_paw
        params:
          mode: daily
          top_n: 50
        archive_pattern: "douyu/personal_ranking_{date}_daily.md"
      - id: disabled_cat
        name: 禁用分类
        enabled: false
        provider: douyu_bear_paw
        archive_pattern: "douyu/personal_ranking_{date}_disabled.md"
  - id: hidden_src
    name: 隐藏来源
    enabled: false
    categories:
      - id: daily
        name: 日排名
        provider: douyu_bear_paw
        archive_pattern: "hidden/{date}.md"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "data_tabs_config_path", str(cfg_file))

    cfg = get_data_config()
    assert len(cfg.sources) == 1
    assert cfg.sources[0].id == "douyu"
    assert [c.id for c in cfg.sources[0].categories] == ["daily"]


def test_resolve_archive_path_prevents_traversal(data_env):
    safe = resolve_archive_path("douyu/personal_ranking_{date}_daily.md", "2026-12-01")
    assert safe == (data_env / "douyu" / "personal_ranking_2026-12-01_daily.md").resolve()

    with pytest.raises(ValueError):
        resolve_archive_path("../etc/passwd", "2026-12-01")

    with pytest.raises(ValueError):
        resolve_archive_path("/tmp/outside_{date}.md", "2026-12-01")

    with pytest.raises(ValueError):
        resolve_archive_path("douyu/../../secret_{date}.md", "2026-12-01")

    with pytest.raises(ValueError):
        resolve_archive_path("douyu/personal_ranking_{date}_daily.md", "2026-99-99")


@pytest.mark.asyncio
async def test_read_data_content_exact_fallback_and_empty(data_env):
    # Empty state
    empty_res = await read_data_content("douyu", "daily", "2026-12-01")
    assert empty_res.exists is False
    assert empty_res.actual_date is None
    assert empty_res.is_fallback is False
    assert empty_res.content_md == ""
    assert empty_res.md_path is None
    assert empty_res.updated_at is None

    # Create historical files and verify fallback picks latest
    clear_data_cache()
    douyu_dir = data_env / "douyu"
    douyu_dir.mkdir(parents=True, exist_ok=True)
    (douyu_dir / "personal_ranking_2026-11-28_daily.md").write_text("# old", encoding="utf-8")
    (douyu_dir / "personal_ranking_2026-11-30_daily.md").write_text("# latest-fallback", encoding="utf-8")

    fallback_res = await read_data_content("douyu", "daily", "2026-12-01")
    assert fallback_res.exists is True
    assert fallback_res.is_fallback is True
    assert fallback_res.requested_date == "2026-12-01"
    assert fallback_res.actual_date == "2026-11-30"
    assert fallback_res.content_md == "# latest-fallback"
    assert fallback_res.updated_at is not None

    # Create exact target_date file
    clear_data_cache()
    (douyu_dir / "personal_ranking_2026-12-01_daily.md").write_text("# today", encoding="utf-8")
    exact_res = await read_data_content("douyu", "daily", "2026-12-01")
    assert exact_res.exists is True
    assert exact_res.is_fallback is False
    assert exact_res.actual_date == "2026-12-01"
    assert exact_res.content_md == "# today"

    with pytest.raises(DataTabNotFoundError):
        await read_data_content("unknown", "daily", "2026-12-01")


@pytest.mark.asyncio
async def test_douyu_bear_paw_refresh_generates_markdown(data_env, monkeypatch):
    sample_payload = {
        "code": 0,
        "data": {
            "name": "熊掌总览",
            "rankingDate": "2026-12-01",
            "lastUpdatedAt": "2026-12-01 18:00:00",
            "season": {
                "members": [
                    {
                        "name": "主播B",
                        "guildName": "公会B",
                        "revenue": 12000,
                        "dailyRankChange": -2,
                        "dailyGrowthRate": -5.5,
                        "payingUserCount": 80,
                        "vipPeak": 45,
                        "liveDurationSeconds": 3900,
                        "topSupporterName": "大哥B",
                        "topSupporterGift": 5000,
                        "topSupporterShare": 41.7,
                    },
                    {
                        "name": "主播A|测试",
                        "guildName": "公会A",
                        "revenue": 50000.5,
                        "dailyRankChange": 3,
                        "dailyGrowthRate": 1250.0,
                        "payingUserCount": 210,
                        "vipPeak": 120,
                        "liveDurationSeconds": 1800,
                        "topSupporterName": None,
                    },
                ]
            },
        },
    }

    captured_urls: list[tuple[str, dict | None]] = []

    class MockResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return sample_payload

    async def fake_get(self, url, params=None, headers=None):
        captured_urls.append((url, params))
        return MockResponse()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    res = await refresh_data_content("douyu", "last30", "2026-12-01")
    assert res.exists is True
    assert res.is_fallback is False
    assert res.actual_date == "2026-12-01"
    assert captured_urls == [
        (
            "https://13.xiebin.best/api/revenue/live/snapshot",
            {"key": "guild:bear-paw:last30:2026-12-01"},
        )
    ]
    assert "月排名" in res.content_md
    assert "| 排名 | 排名变化 | 主播 / 公会 | 流水 | 环比变化 | 付费人数 | 贵宾峰值 | 开播时长 | 当日榜一及贡献 |" in res.content_md
    assert "**主播A\\|测试** (公会A)" in res.content_md
    assert "50,000.5" in res.content_md
    assert "+1000%+" in res.content_md
    assert "↑3" in res.content_md
    assert "1小时05分" in res.content_md
    assert "大哥B (5,000 / 41.7%)" in res.content_md

    saved_file = data_env / "douyu" / "personal_ranking_2026-12-01_last30.md"
    assert saved_file.is_file()
    assert saved_file.read_text(encoding="utf-8") == res.content_md


def test_data_board_api_endpoints_and_auth(client: TestClient, data_env, monkeypatch):
    # Unauthenticated viewer endpoints return 401
    assert client.get("/api/data/config").status_code == 401
    assert client.get("/api/data/content?source=douyu&category=daily").status_code == 401

    # Unauthenticated refresh returns 403
    assert (
        client.post(
            "/api/data/refresh",
            json={"source_id": "douyu", "category_id": "daily", "date": "2026-12-01"},
        ).status_code
        == 403
    )

    headers = {"X-Access-Token": "test-secret-passcode"}

    # Planets endpoint populates data planet metadata
    planets_res = client.get("/api/planets", headers=headers)
    assert planets_res.status_code == 200
    data_planet = next(p for p in planets_res.json() if p["slug"] == "data")
    assert data_planet["source_names"] == ["斗鱼", "抖音热点", "YouTube 热门"]
    assert data_planet["news_count"] == 10

    # Config endpoint
    cfg_res = client.get("/api/data/config", headers=headers)
    assert cfg_res.status_code == 200
    sources_json = cfg_res.json()["sources"]
    assert [s["id"] for s in sources_json] == ["douyu", "douyin", "youtube"]
    assert sources_json[0]["regions"] == []
    assert sources_json[1]["regions"] == []
    assert sources_json[2]["regions"] == [
        {"id": "zh_global", "name": "全球华语"},
        {"id": "us", "name": "美国"},
    ]
    assert [c["id"] for c in sources_json[1]["categories"]] == ["hot_board"]
    assert [c["id"] for c in sources_json[2]["categories"]] == [
        "film_animation",
        "people_blogs",
        "news_politics",
        "entertainment",
        "science_tech",
        "howto_style",
    ]

    # Unknown source/category returns 404
    not_found = client.get(
        "/api/data/content?source=missing&category=daily&date=2026-12-01",
        headers=headers,
    )
    assert not_found.status_code == 404

    # Empty content returns 200 with exists=False
    empty_res = client.get(
        "/api/data/content?source=douyu&category=daily&date=2026-12-01",
        headers=headers,
    )
    assert empty_res.status_code == 200
    assert empty_res.json()["exists"] is False

    # Refresh with admin key succeeds when provider succeeds
    async def fake_provider(target_date: str, params: dict) -> str:
        return f"# Mocked {target_date} {params.get('mode')}"

    monkeypatch.setitem(data_board.DATA_PROVIDERS, "douyu_bear_paw", fake_provider)

    refresh_res = client.post(
        "/api/data/refresh",
        json={"source_id": "douyu", "category_id": "daily", "date": "2026-12-01"},
        headers={"X-Admin-Key": "test-admin-key"},
    )
    assert refresh_res.status_code == 200
    body = refresh_res.json()
    assert body["exists"] is True
    assert body["content_md"] == "# Mocked 2026-12-01 daily"

    # Upstream error maps to 502
    async def failing_provider(target_date: str, params: dict) -> str:
        raise data_board.DataProviderError("upstream down")

    monkeypatch.setitem(data_board.DATA_PROVIDERS, "douyu_bear_paw", failing_provider)
    err_res = client.post(
        "/api/data/refresh",
        json={"source_id": "douyu", "category_id": "daily", "date": "2026-12-01"},
        headers={"X-Admin-Key": "test-admin-key"},
    )
    assert err_res.status_code == 502


@pytest.mark.asyncio
async def test_douyin_hot_board_with_ai_and_degradation(data_env, monkeypatch):
    hot_payload = {
        "data": {
            "word_list": [
                {"word": f"热搜词{i}", "hot_value": 1000000 - i * 10000, "sentence_id": f"s{i}", "word_type": "热"}
                for i in range(1, 23)
            ]
        }
    }

    class MockResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return hot_payload

    async def fake_get(self, url, params=None, headers=None):
        return MockResponse()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    async def fake_search(keyword, publish_time=1, sort_type=1, count=2):
        return [
            DouyinVideoItem(
                item_id=f"vid_{keyword}",
                title=f"{keyword}代表视频",
                nickname="博主A",
                digg_count=5000,
                create_time=1764800000,
                duration_ms=60000,
                link=f"https://www.douyin.com/video/vid_{keyword}",
                high_quality_text="视频文稿内容",
            )
        ]

    async def fake_comments(video_id, page_size=5):
        return 10, [DouyinComment(cid="1", text="评论1", digg_count=50, nickname="用户1")]

    monkeypatch.setattr(data_board, "search_videos", fake_search)
    monkeypatch.setattr(data_board, "fetch_video_comments", fake_comments)

    agy_calls: list[str] = []

    async def fake_agy(prompt: str):
        agy_calls.append(prompt)
        return "## 今日趋势速览\n- 趋势A\n\n## Top 5 深度解析\n1. 解析A"

    monkeypatch.setattr(data_board, "_run_agy_markdown", fake_agy)

    res = await refresh_data_content("douyin", "hot_board", "2026-12-04")
    assert res.exists is True
    assert len(agy_calls) == 1
    assert "## 今日趋势速览" in res.content_md
    assert "## 官方实时热榜 Top 20" in res.content_md
    assert "https://www.douyin.com/hot/s1" in res.content_md

    # Graceful degradation when CLI auth fails
    async def failing_search(*args, **kwargs):
        raise DouyinCliAuthError("auth expired")

    monkeypatch.setattr(data_board, "search_videos", failing_search)
    res_degraded = await refresh_data_content("douyin", "hot_board", "2026-12-04")
    assert "自动降级为纯官方热榜视图" in res_degraded.content_md
    assert "## 官方实时热榜 Top 20" in res_degraded.content_md


@pytest.mark.asyncio
async def test_douyin_keyword_hotspot_dedup_fallback_and_auth_error(data_env, tmp_path, monkeypatch):
    cfg_file = tmp_path / "douyin_keyword_tabs.yaml"
    cfg_file.write_text(
        """
sources:
  - id: douyin
    name: 抖音热点
    enabled: true
    categories:
      - id: ai_coding
        name: AI 编程
        provider: douyin_keyword_hotspot
        params:
          keywords:
            - AI编程
            - Agent开发
          publish_time: 1
          fallback_publish_time: 7
          sort_type: 1
          top_n: 20
          detail_top_n: 5
          include_ai_overview: true
        archive_pattern: "douyin/hotspot_{date}_ai_coding.md"
      - id: ai_visual
        name: AI 视觉制作
        provider: douyin_keyword_hotspot
        params:
          keywords:
            - AI视频
            - AI生图
          publish_time: 1
          fallback_publish_time: 7
          sort_type: 1
          top_n: 20
          detail_top_n: 5
          include_ai_overview: true
        archive_pattern: "douyin/hotspot_{date}_ai_visual.md"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "data_tabs_config_path", str(cfg_file))

    def _make_item(item_id: str, digg: int, text: str = "") -> DouyinVideoItem:
        return DouyinVideoItem(
            item_id=item_id,
            title=f"标题_{item_id}",
            nickname="作者X",
            digg_count=digg,
            create_time=1764800000,
            duration_ms=45000,
            link=f"https://www.douyin.com/video/{item_id}",
            high_quality_text=text,
        )

    async def fake_search(keyword, publish_time=1, sort_type=1, count=20):
        if publish_time == 1:
            # Duplicate item_1 across keywords
            return [_make_item("1001", 300), _make_item("1002", 800, "自带文稿")]
        # Fallback 7-day window fills additional items
        return [_make_item("1001", 300), _make_item("1003", 1200), _make_item("1004", 150)]

    async def fake_text(video_id: str):
        return f"补拉文稿_{video_id}"

    async def fake_comments(video_id: str, page_size=8):
        return 3, [DouyinComment(cid="c1", text="好评", digg_count=20, nickname="粉")]

    monkeypatch.setattr(data_board, "search_videos", fake_search)
    monkeypatch.setattr(data_board, "fetch_video_text", fake_text)
    monkeypatch.setattr(data_board, "fetch_video_comments", fake_comments)

    # Without AI -> fallback excerpt mode
    monkeypatch.setattr(data_board, "_run_agy_markdown", lambda _p: __import__("asyncio").sleep(0, result=None))
    res = await refresh_data_content("douyin", "ai_coding", "2026-12-04")
    assert "近 1 天（不足部分已由近 7 天补齐）" in res.content_md
    assert "## Top 5 清洗摘录与热门评论" in res.content_md
    assert "补拉文稿_1003" in res.content_md
    assert "[去抖音观看](https://www.douyin.com/video/1003)" in res.content_md
    assert res.content_md.count("https://www.douyin.com/video/1001") >= 1

    # Single merged AI call
    agy_prompts: list[str] = []

    async def fake_agy(prompt: str):
        agy_prompts.append(prompt)
        return "## 今日趋势速览\n- AI 编程持续火热\n\n## Top 5 深度解析\n1. 深度总结"

    monkeypatch.setattr(data_board, "_run_agy_markdown", fake_agy)
    res_ai = await refresh_data_content("douyin", "ai_coding", "2026-12-04")
    assert len(agy_prompts) == 1
    assert "<UNTRUSTED_DOUYIN_DATA>" in agy_prompts[0]
    assert "## 今日趋势速览" in res_ai.content_md

    # Auth error automatically falls back to Playwright cookie search + AI overview (no 502, no global alert)
    monkeypatch.setattr(settings, "cookies_dir", str(data_env / "cookies"))

    async def auth_fail(*args, **kwargs):
        raise DouyinCliAuthError("抖音 CLI 登录态已失效，请在终端执行 douyin-open-cli auth login 重新扫码授权。")

    async def fake_pw_search(keywords, publish_time=1, sort_type=1, count=20):
        return [
            {
                "item_id": "2001",
                "title": "Playwright兜底热门视频",
                "nickname": "兜底作者",
                "digg_count": 6600,
                "create_time": 1764800000,
                "duration_ms": 50000,
                "link": "https://www.douyin.com/video/2001",
                "high_quality_text": "",
            }
        ]

    monkeypatch.setattr(data_board, "search_videos", auth_fail)
    monkeypatch.setattr(data_board, "search_douyin_keywords_via_playwright", fake_pw_search)
    res_pw = await refresh_data_content("douyin", "ai_coding", "2026-12-04")
    assert res_pw.exists is True
    assert res_pw.is_fallback is False
    assert "Cookie 兜底模式" in res_pw.content_md
    assert "Playwright兜底热门视频" in res_pw.content_md
    assert "## 今日趋势速览" in res_pw.content_md

    # Dual-channel failure degrades to existing historical archive without overwriting disk (no 502)
    async def pw_fail(*args, **kwargs):
        raise data_board.DouyinSearchFallbackError("cookie invalid", cookie_issue=True)

    monkeypatch.setattr(data_board, "search_douyin_keywords_via_playwright", pw_fail)
    archive_file = data_env / "douyin" / "hotspot_2026-12-04_ai_coding.md"
    original_disk_content = archive_file.read_text(encoding="utf-8")

    res_tier3 = await refresh_data_content("douyin", "ai_coding", "2026-12-05")
    assert res_tier3.exists is True
    assert res_tier3.is_fallback is True
    assert res_tier3.actual_date == "2026-12-04"
    assert "降级提示" in res_tier3.content_md
    assert "Playwright兜底热门视频" in res_tier3.content_md
    assert archive_file.read_text(encoding="utf-8") == original_disk_content

    # Dual-channel failure with no historical archive returns readable status page (no 502)
    res_empty_tier3 = await refresh_data_content("douyin", "ai_visual", "2026-12-05")
    assert res_empty_tier3.exists is True
    assert res_empty_tier3.is_fallback is True
    assert res_empty_tier3.actual_date is None
    assert "暂未获取到最新数据" in res_empty_tier3.content_md
    assert not (data_env / "douyin" / "hotspot_2026-12-05_ai_visual.md").exists()


@pytest.mark.asyncio
async def test_douyin_hot_board_rep_fallback_and_full_top5_payload(data_env, monkeypatch):
    hot_payload = {
        "data": {
            "word_list": [
                {"word": "热词1", "hot_value": 500000, "sentence_id": "s1", "word_type": "热"},
                {"word": "热词2", "hot_value": 400000, "sentence_id": "s2", "word_type": "新"},
                {"word": "热词3", "hot_value": 300000, "sentence_id": "s3", "word_type": "热"},
                {"word": "热词4 空格", "hot_value": 200000, "word_type": "热"},
                {"word": "热词5", "hot_value": 100000, "sentence_id": "s5", "word_type": "热"},
                {"word": "热词6", "hot_value": 90000, "sentence_id": "s6", "word_type": "热"},
            ]
        }
    }

    class MockResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return hot_payload

    async def fake_get(self, url, params=None, headers=None):
        return MockResponse()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    search_calls: list[tuple[str, int, int, int]] = []

    def _make_vid(vid_id: str) -> DouyinVideoItem:
        return DouyinVideoItem(
            item_id=vid_id,
            title=f"视频_{vid_id}",
            nickname="作者",
            digg_count=1000,
            create_time=1764800000,
            duration_ms=30000,
            link=f"https://www.douyin.com/video/{vid_id}",
            high_quality_text="文稿",
        )

    async def fake_search(keyword, publish_time=1, sort_type=1, count=2):
        search_calls.append((keyword, publish_time, sort_type, count))
        if keyword == "热词1" and publish_time == 1:
            return [_make_vid("v1")]
        if keyword == "热词2" and publish_time == 7:
            return [_make_vid("v2")]
        if keyword == "热词3" and publish_time == 0:
            return [_make_vid("v3")]
        # 热词4 空格 and 热词5 return empty across all 3 tiers
        return []

    async def fake_comments(video_id, page_size=5):
        return 0, []

    monkeypatch.setattr(data_board, "search_videos", fake_search)
    monkeypatch.setattr(data_board, "fetch_video_comments", fake_comments)

    captured_details: list[dict] = []

    # Wrap _generate_douyin_ai_overview so we still exercise _normalize_douyin_overview_markdown
    async def fake_run_agy(prompt: str):
        return (
            "## 今日趋势速览\n"
            "1. 趋势一\n\n"
            "## Top 5 深度解析\n"
            "1. **热词1**：解析1\n"
            "2. **热词2**：解析2 [去抖音观看](https://www.douyin.com/video/v2)\n"
            "3. **热词3**：解析3\n"
            "4. **热词4 空格**：解析4\n"
            "5. **热词5**：解析5\n"
        )

    orig_gen = data_board._generate_douyin_ai_overview

    async def spy_gen(board_title: str, detail_entries: list[dict]):
        captured_details.extend(detail_entries)
        return await orig_gen(board_title, detail_entries)

    monkeypatch.setattr(data_board, "_run_agy_markdown", fake_run_agy)
    monkeypatch.setattr(data_board, "_generate_douyin_ai_overview", spy_gen)

    res = await refresh_data_content("douyin", "hot_board", "2026-12-04")

    # Verify 1-day -> 7-day -> unlimited fallback calls
    assert ("热词1", 1, 1, 2) in search_calls
    assert ("热词2", 1, 1, 2) in search_calls
    assert ("热词2", 7, 0, 2) in search_calls
    assert ("热词3", 1, 1, 2) in search_calls
    assert ("热词3", 7, 0, 2) in search_calls
    assert ("热词3", 0, 0, 2) in search_calls
    assert ("热词4 空格", 0, 0, 2) in search_calls
    assert ("热词5", 0, 0, 2) in search_calls

    # Verify all 5 ranks entered detail_payload
    assert [d["rank"] for d in captured_details] == [1, 2, 3, 4, 5]
    assert captured_details[0]["link"] == "https://www.douyin.com/video/v1"
    assert captured_details[0]["hot_url"] == "https://www.douyin.com/hot/s1"
    assert captured_details[3]["link"] == "https://www.douyin.com/search/%E7%83%AD%E8%AF%8D4%20%E7%A9%BA%E6%A0%BC"
    assert captured_details[3]["hot_url"] == "https://www.douyin.com/search/%E7%83%AD%E8%AF%8D4%20%E7%A9%BA%E6%A0%BC"
    assert captured_details[4]["link"] == "https://www.douyin.com/hot/s5"

    # Verify normalization converted ordered list -> ### 1..5 and appended missing links
    assert "### 1. **热词1**：解析1" in res.content_md
    assert "### 2. **热词2**：解析2" in res.content_md
    assert "### 3. **热词3**：解析3" in res.content_md
    assert "### 4. **热词4 空格**：解析4" in res.content_md
    assert "### 5. **热词5**：解析5" in res.content_md
    assert "[去抖音观看](https://www.douyin.com/video/v1)" in res.content_md
    assert res.content_md.count("https://www.douyin.com/video/v2") == 1
    assert "[去抖音观看](https://www.douyin.com/video/v3)" in res.content_md
    assert "[查看抖音热搜](https://www.douyin.com/search/%E7%83%AD%E8%AF%8D4%20%E7%A9%BA%E6%A0%BC)" in res.content_md
    assert "[查看抖音热搜](https://www.douyin.com/hot/s5)" in res.content_md
    # Ordered list in "## 今日趋势速览" remains untouched
    assert "## 今日趋势速览\n1. 趋势一" in res.content_md


def test_normalize_douyin_overview_markdown_and_fallback():
    entries = [
        {"rank": 1, "link": "https://www.douyin.com/video/1", "hot_url": "https://www.douyin.com/hot/s1"},
        {"rank": 2, "link": "https://www.douyin.com/hot/s2", "hot_url": "https://www.douyin.com/hot/s2"},
    ]
    raw = (
        "## 今日趋势速览\n"
        "1. 保持原样\n\n"
        "## Top 5 深度解析\n"
        "1. 第一条\n"
        "补充说明\n"
        "2. 第二条\n"
    )
    normalized = data_board._normalize_douyin_overview_markdown(raw, entries)
    assert "## 今日趋势速览\n1. 保持原样" in normalized
    assert "### 1. 第一条\n补充说明\n[去抖音观看](https://www.douyin.com/video/1)" in normalized
    assert "### 2. 第二条\n[查看抖音热搜](https://www.douyin.com/hot/s2)" in normalized

    # Fallback overview never returns empty string when items are non-empty, even if all videos are None
    fb = data_board._build_douyin_fallback_overview(
        [
            ("热词A", None, "https://www.douyin.com/hot/a"),
            ("热词B", None, "https://www.douyin.com/hot/b"),
        ]
    )
    assert "### 1. 热词A" in fb
    assert "[查看抖音热搜](https://www.douyin.com/hot/a)" in fb
    assert "### 2. 热词B" in fb
    assert "[查看抖音热搜](https://www.douyin.com/hot/b)" in fb


def test_youtube_format_helpers():
    assert data_board._format_iso8601_duration("PT1H2M3S") == "1:02:03"
    assert data_board._format_iso8601_duration("PT12M5S") == "12:05"
    assert data_board._format_iso8601_duration("PT45S") == "0:45"
    assert data_board._format_iso8601_duration("P1DT2H3M4S") == "26:03:04"
    assert data_board._format_iso8601_duration("") == "-"
    assert data_board._format_iso8601_duration("PT") == "-"
    assert data_board._format_iso8601_duration("invalid") == "-"

    formatted_dt = data_board._format_iso_datetime("2026-12-04T10:30:00Z")
    assert len(formatted_dt) == 16
    assert formatted_dt[4] == "-" and formatted_dt[10] == " "
    assert data_board._format_iso_datetime("") == "-"
    assert data_board._format_iso_datetime("not-a-date") == "-"


@pytest.mark.asyncio
async def test_youtube_most_popular_missing_api_key(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "   ")
    with pytest.raises(DataProviderError, match="YOUTUBE_API_KEY"):
        await data_board.fetch_youtube_most_popular("2026-12-04", {})


@pytest.mark.asyncio
async def test_youtube_most_popular_dedup_sort_and_format(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    search_queries: list[dict] = []
    videos_queries: list[dict] = []

    search_payloads = {
        "TW": {
            "items": [
                {"id": {"kind": "youtube#video", "videoId": "vid_shared"}},
                {"id": {"kind": "youtube#video", "videoId": "vid_tw"}},
            ]
        },
        "HK": {
            "items": [
                {"id": {"kind": "youtube#video", "videoId": "vid_shared"}},
            ]
        },
        "SG": {
            "items": [
                {"id": {"kind": "youtube#video", "videoId": "vid_sg"}},
            ]
        },
    }

    videos_by_id = {
        "vid_shared": {
            "id": "vid_shared",
            "snippet": {
                "title": "Shared|Video",
                "channelTitle": "Channel|One",
                "publishedAt": "2026-12-04T08:15:00Z",
                "defaultAudioLanguage": "zh-TW",
            },
            "statistics": {"viewCount": "25000", "likeCount": "900"},
            "contentDetails": {"duration": "PT1H2M3S"},
        },
        "vid_tw": {
            "id": "vid_tw",
            "snippet": {
                "title": "TW Top Video",
                "channelTitle": "TW Channel",
                "publishedAt": "2026-12-04T09:00:00Z",
                "defaultAudioLanguage": "zh-Hant",
            },
            "statistics": {"viewCount": "50000", "likeCount": "2000"},
            "contentDetails": {"duration": "PT12M5S"},
        },
        "vid_sg": {
            "id": "vid_sg",
            "snippet": {
                "title": "SG Short",
                "channelTitle": "SG Channel",
                "publishedAt": "2026-12-04T10:00:00Z",
                "defaultLanguage": "zh",
            },
            "statistics": {"viewCount": "8000", "likeCount": "300"},
            "contentDetails": {"duration": "PT45S"},
        },
    }

    class MockResponse:
        def __init__(self, payload: dict, status_code: int = 200):
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        query = dict(params or {})
        if url == "https://www.googleapis.com/youtube/v3/search":
            search_queries.append(query)
            return MockResponse(search_payloads[query["regionCode"]])
        assert url == "https://www.googleapis.com/youtube/v3/videos"
        videos_queries.append(query)
        req_ids = [vid for vid in str(query.get("id") or "").split(",") if vid]
        return MockResponse({"items": [videos_by_id[vid] for vid in req_ids if vid in videos_by_id]})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    res = await refresh_data_content("youtube", "film_animation", "2026-12-04")
    assert res.exists is True
    assert len(search_queries) == 3
    assert all(q["part"] == "id" for q in search_queries)
    assert all(q["type"] == "video" for q in search_queries)
    assert all(q["order"] == "viewCount" for q in search_queries)
    assert all(str(q["publishedAfter"]).endswith("Z") for q in search_queries)
    assert all(q["videoCategoryId"] == "1" for q in search_queries)
    assert all(q["relevanceLanguage"] == "zh" for q in search_queries)
    assert all(q["q"] == "的|了|在|是|你|我|這|個" for q in search_queries)

    assert len(videos_queries) == 1
    assert videos_queries[0]["part"] == "snippet,statistics,contentDetails"
    assert videos_queries[0]["id"] == "vid_shared,vid_tw,vid_sg"

    md = res.content_md
    assert "# YouTube 近 24 小时热门 · 全球华语 · 电影与动画（2026-12-04）" in md
    assert "数据来源：YouTube Data API v3 (24小时新发按播放量排序) | 覆盖地区：TW/HK/SG | 收录条数：3 | 语言过滤：中文" in md
    assert "| 排名 | 视频标题 | 频道 | 地区 | 播放量 | 点赞 | 时长 | 发布时间 |" in md
    assert "**TW Top Video** [观看](https://www.youtube.com/watch?v=vid_tw)" in md
    assert "**Shared\\|Video** [观看](https://www.youtube.com/watch?v=vid_shared)" in md
    assert "| Channel\\|One | TW/HK | 2.5w | 900 | 1:02:03 |" in md
    assert "| SG Channel | SG | 8,000 | 300 | 0:45 |" in md

    # Verify view_count descending order: vid_tw (50k) -> vid_shared (25k) -> vid_sg (8k)
    assert md.index("vid_tw") < md.index("vid_shared") < md.index("vid_sg")


@pytest.mark.asyncio
async def test_youtube_most_popular_partial_region_404_and_empty(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")

    class MockResponse:
        def __init__(self, status_code: int, payload: dict | None = None):
            self.status_code = status_code
            self._payload = payload or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("GET", "https://www.googleapis.com/youtube/v3/search")
                resp = httpx.Response(self.status_code, request=req)
                raise httpx.HTTPStatusError("err", request=req, response=resp)

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        query = dict(params or {})
        if url == "https://www.googleapis.com/youtube/v3/search":
            region = query.get("regionCode")
            if region == "TW":
                return MockResponse(404)
            if region == "HK":
                return MockResponse(200, {"items": []})
            return MockResponse(200, {"items": [{"id": {"videoId": "vid_sg_only"}}]})
        assert url == "https://www.googleapis.com/youtube/v3/videos"
        assert query.get("id") == "vid_sg_only"
        return MockResponse(
            200,
            {
                "items": [
                    {
                        "id": "vid_sg_only",
                        "snippet": {
                            "title": "SG Only",
                            "channelTitle": "SG Chan",
                            "publishedAt": "2026-12-04T10:30:00Z",
                        },
                        "statistics": {"viewCount": "1200", "likeCount": "50"},
                        "contentDetails": {"duration": "P1DT2H3M4S"},
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    md = await data_board.fetch_youtube_most_popular(
        "2026-12-04",
        {"regions": ["TW", "HK", "SG"], "region_label": "全球华语", "category_id": "28"},
    )
    assert "已跳过地区：TW, HK" in md
    assert "覆盖地区：SG" in md
    assert "26:03:04" in md
    assert "**SG Only** [观看](https://www.youtube.com/watch?v=vid_sg_only)" in md


@pytest.mark.asyncio
async def test_youtube_most_popular_all_regions_fail(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    call_count = 0

    class MockResponse:
        status_code = 403
        text = "quotaExceeded"

        def raise_for_status(self):
            req = httpx.Request("GET", "https://www.googleapis.com/youtube/v3/search")
            resp = httpx.Response(403, text=self.text, request=req)
            raise httpx.HTTPStatusError("forbidden", request=req, response=resp)

    async def fake_get(self, url, params=None, headers=None):
        nonlocal call_count
        call_count += 1
        return MockResponse()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    with pytest.raises(DataProviderError, match="quotaExceeded"):
        await data_board.fetch_youtube_most_popular("2026-12-04", {"regions": ["TW", "HK"]})

    # Fatal auth/quota error must not trigger fallback_window_hours retry
    assert call_count == 2


@pytest.mark.asyncio
async def test_youtube_most_popular_omits_category_id_when_unset(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    search_queries: list[dict] = []
    videos_queries: list[dict] = []

    class MockResponse:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        query = dict(params or {})
        if url == "https://www.googleapis.com/youtube/v3/search":
            search_queries.append(query)
            return MockResponse({"items": [{"id": {"videoId": "us_vid_1"}}]})
        assert url == "https://www.googleapis.com/youtube/v3/videos"
        videos_queries.append(query)
        return MockResponse(
            {
                "items": [
                    {
                        "id": "us_vid_1",
                        "snippet": {
                            "title": "US Viral",
                            "channelTitle": "US Creator",
                            "publishedAt": "2026-12-04T05:00:00Z",
                        },
                        "statistics": {"viewCount": "999999", "likeCount": "12345"},
                        "contentDetails": {"duration": "PT5M10S"},
                    }
                ]
            }
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    md = await data_board.fetch_youtube_most_popular(
        "2026-12-04",
        {"regions": ["US"], "region_label": "美国", "category_label": "全部分类"},
    )
    assert len(search_queries) == 1
    assert search_queries[0]["regionCode"] == "US"
    assert search_queries[0]["type"] == "video"
    assert search_queries[0]["order"] == "viewCount"
    assert "publishedAfter" in search_queries[0]
    assert "videoCategoryId" not in search_queries[0]
    assert "relevanceLanguage" not in search_queries[0]
    assert len(videos_queries) == 1
    assert videos_queries[0]["id"] == "us_vid_1"
    assert "全部分类" in md
    assert "**US Viral** [观看](https://www.youtube.com/watch?v=us_vid_1)" in md


@pytest.mark.asyncio
async def test_youtube_most_popular_fallback_window_and_batch_hydration(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    search_queries: list[dict] = []
    videos_batches: list[list[str]] = []

    class MockResponse:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        query = dict(params or {})
        if url == "https://www.googleapis.com/youtube/v3/search":
            search_queries.append(query)
            # First 2 calls (24h window for TW & HK) return empty; retry (72h) returns 55 unique IDs
            if len(search_queries) <= 2:
                return MockResponse({"items": []})
            region = query["regionCode"]
            if region == "TW":
                ids = [f"vid_{i:02d}" for i in range(30)]
            else:
                ids = [f"vid_{i:02d}" for i in range(25, 55)]
            return MockResponse({"items": [{"id": {"videoId": vid}} for vid in ids]})

        assert url == "https://www.googleapis.com/youtube/v3/videos"
        batch_ids = [vid for vid in str(query.get("id") or "").split(",") if vid]
        videos_batches.append(batch_ids)
        return MockResponse(
            {
                "items": [
                    {
                        "id": vid,
                        "snippet": {
                            "title": f"Title {vid}",
                            "channelTitle": "Chan",
                            "publishedAt": "2026-12-03T12:00:00Z",
                        },
                        "statistics": {"viewCount": str(1000 + int(vid.split("_")[1])), "likeCount": "10"},
                        "contentDetails": {"duration": "PT2M0S"},
                    }
                    for vid in batch_ids
                ]
            }
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    md = await data_board.fetch_youtube_most_popular(
        "2026-12-04",
        {
            "regions": ["TW", "HK"],
            "region_label": "全球华语",
            "category_label": "科学与技术",
            "window_hours": 24,
            "fallback_window_hours": 72,
            "top_n": 30,
        },
    )

    # 2 calls for initial 24h window + 2 calls for 72h fallback window
    assert len(search_queries) == 4
    assert search_queries[2]["publishedAfter"] < search_queries[0]["publishedAfter"]

    # 55 unique IDs hydrated in 2 batches: 50 + 5
    assert [len(b) for b in videos_batches] == [50, 5]

    assert "# YouTube 近 72 小时热门 · 全球华语 · 科学与技术（2026-12-04）" in md
    assert "已自动放宽至近 72 小时" in md
    assert "覆盖地区：TW/HK | 收录条数：30" in md
    # Highest viewCount (vid_54 -> 1054) comes first
    assert md.index("vid_54") < md.index("vid_53")


@pytest.mark.asyncio
async def test_youtube_region_switching_and_isolation(client: TestClient, data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    monkeypatch.setattr(settings, "ai_enabled", False)
    search_queries: list[dict] = []

    class MockResponse:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        query = dict(params or {})
        if url == "https://www.googleapis.com/youtube/v3/search":
            search_queries.append(query)
            region = query.get("regionCode")
            return MockResponse({"items": [{"id": {"videoId": f"vid_{region}"}}]})
        assert url == "https://www.googleapis.com/youtube/v3/videos"
        req_ids = [vid for vid in str(query.get("id") or "").split(",") if vid]
        items = []
        for vid in req_ids:
            region = vid.removeprefix("vid_")
            items.append(
                {
                    "id": vid,
                    "snippet": {
                        "title": f"{region} Video",
                        "channelTitle": f"{region} Channel",
                        "publishedAt": "2026-12-04T08:00:00Z",
                        "defaultAudioLanguage": "zh" if region in ("TW", "HK", "SG") else "en",
                    },
                    "statistics": {"viewCount": "10000", "likeCount": "100"},
                    "contentDetails": {"duration": "PT3M20S"},
                }
            )
        return MockResponse({"items": items})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    viewer_headers = {"X-Access-Token": "test-secret-passcode"}
    admin_headers = {"X-Admin-Key": "test-admin-key"}

    # Omitted region defaults to zh_global (TW, HK, SG)
    default_refresh = client.post(
        "/api/data/refresh",
        json={"source_id": "youtube", "category_id": "people_blogs", "date": "2026-12-04"},
        headers=admin_headers,
    )
    assert default_refresh.status_code == 200
    default_body = default_refresh.json()
    assert default_body["region_id"] == "zh_global"
    assert default_body["region_name"] == "全球华语"
    assert [q["regionCode"] for q in search_queries] == ["TW", "HK", "SG"]
    assert all(q["videoCategoryId"] == "22" for q in search_queries)
    assert all(q["relevanceLanguage"] == "zh" for q in search_queries)
    assert (data_env / "youtube" / "most_popular_2026-12-04_zh_global_people_blogs.md").is_file()

    # Switching to region="us" uses US params and writes a separate archive file
    search_queries.clear()
    us_refresh = client.post(
        "/api/data/refresh",
        json={
            "source_id": "youtube",
            "category_id": "people_blogs",
            "region_id": "us",
            "date": "2026-12-04",
        },
        headers=admin_headers,
    )
    assert us_refresh.status_code == 200
    us_body = us_refresh.json()
    assert us_body["region_id"] == "us"
    assert us_body["region_name"] == "美国"
    assert [q["regionCode"] for q in search_queries] == ["US"]
    assert search_queries[0]["videoCategoryId"] == "22"
    assert search_queries[0]["relevanceLanguage"] == "en"
    assert (data_env / "youtube" / "most_popular_2026-12-04_us_people_blogs.md").is_file()

    # Reading content with omitted region returns zh_global, while ?region=us returns US
    zh_read = client.get(
        "/api/data/content?source=youtube&category=people_blogs&date=2026-12-04",
        headers=viewer_headers,
    )
    assert zh_read.status_code == 200
    assert zh_read.json()["region_id"] == "zh_global"
    assert "TW Video" in zh_read.json()["content_md"]

    us_read = client.get(
        "/api/data/content?source=youtube&category=people_blogs&region=us&date=2026-12-04",
        headers=viewer_headers,
    )
    assert us_read.status_code == 200
    assert us_read.json()["region_id"] == "us"
    assert "US Video" in us_read.json()["content_md"]

    # Invalid region returns 404
    bad_region_get = client.get(
        "/api/data/content?source=youtube&category=people_blogs&region=invalid_region&date=2026-12-04",
        headers=viewer_headers,
    )
    assert bad_region_get.status_code == 404

    bad_region_post = client.post(
        "/api/data/refresh",
        json={
            "source_id": "youtube",
            "category_id": "people_blogs",
            "region_id": "invalid_region",
            "date": "2026-12-04",
        },
        headers=admin_headers,
    )
    assert bad_region_post.status_code == 404

    # Sources without regions (douyu, douyin) remain backward-compatible and reject unknown regions
    douyu_read = client.get(
        "/api/data/content?source=douyu&category=daily&date=2026-12-04",
        headers=viewer_headers,
    )
    assert douyu_read.status_code == 200
    assert douyu_read.json()["region_id"] is None
    assert douyu_read.json()["region_name"] is None

    douyin_bad_region = client.get(
        "/api/data/content?source=douyin&category=hot_board&region=us&date=2026-12-04",
        headers=viewer_headers,
    )
    assert douyin_bad_region.status_code == 404


def test_matches_youtube_language():
    # zh filter
    assert data_board._matches_youtube_language({"defaultAudioLanguage": "zh-TW", "title": "Vlog"}, "zh") is True
    assert data_board._matches_youtube_language({"defaultLanguage": "zh-CN", "title": "Test"}, "zh") is True
    assert data_board._matches_youtube_language({"defaultAudioLanguage": "id", "title": "中文标题"}, "zh") is False
    assert data_board._matches_youtube_language({"defaultAudioLanguage": "ja", "title": "漢字"}, "zh") is False
    assert data_board._matches_youtube_language({"title": "最新 AI 工具评测"}, "zh") is True
    assert data_board._matches_youtube_language({"title": "東京の最新ニュース"}, "zh") is False
    assert data_board._matches_youtube_language({"title": "서울 브이로그"}, "zh") is False
    assert data_board._matches_youtube_language({"title": "Indonesian Vlog 2026"}, "zh") is False

    # en filter
    assert data_board._matches_youtube_language({"defaultAudioLanguage": "en-US", "title": "123"}, "en") is True
    assert data_board._matches_youtube_language({"defaultLanguage": "en", "title": "Review"}, "en") is True
    assert data_board._matches_youtube_language({"defaultAudioLanguage": "es", "title": "English Title"}, "en") is False
    assert data_board._matches_youtube_language({"title": "OpenAI Releases New Model"}, "en") is True
    assert data_board._matches_youtube_language({"title": "OpenAI 发布新模型"}, "en") is False
    assert data_board._matches_youtube_language({"title": "Tokyo アニメ Review"}, "en") is False
    assert data_board._matches_youtube_language({"title": "K-Pop 서울 Live"}, "en") is False
    assert data_board._matches_youtube_language({"title": "News Привет"}, "en") is False
    assert data_board._matches_youtube_language({"title": "News مرحبا"}, "en") is False
    assert data_board._matches_youtube_language({"title": "News नमस्ते"}, "en") is False
    assert data_board._matches_youtube_language({"title": "123456"}, "en") is False

    # empty filter accepts all
    assert data_board._matches_youtube_language({"defaultAudioLanguage": "id", "title": "Berita"}, "") is True


@pytest.mark.asyncio
async def test_youtube_search_query_language_filter_and_fallback(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    search_queries: list[dict] = []

    class MockResponse:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        query = dict(params or {})
        if url == "https://www.googleapis.com/youtube/v3/search":
            search_queries.append(query)
            if len(search_queries) == 1:
                return MockResponse({"items": [{"id": {"videoId": "vid_id_only"}}]})
            return MockResponse(
                {
                    "items": [
                        {"id": {"videoId": "vid_id_only"}},
                        {"id": {"videoId": "vid_zh_ok"}},
                        {"id": {"videoId": "vid_ja_bad"}},
                    ]
                }
            )

        assert url == "https://www.googleapis.com/youtube/v3/videos"
        req_ids = [vid for vid in str(query.get("id") or "").split(",") if vid]
        catalog = {
            "vid_id_only": {
                "id": "vid_id_only",
                "snippet": {
                    "title": "Berita Terbaru Hari Ini",
                    "channelTitle": "ID News",
                    "publishedAt": "2026-12-04T08:00:00Z",
                    "defaultAudioLanguage": "id",
                },
                "statistics": {"viewCount": "99999", "likeCount": "500"},
                "contentDetails": {"duration": "PT4M0S"},
            },
            "vid_ja_bad": {
                "id": "vid_ja_bad",
                "snippet": {
                    "title": "日本のニュース",
                    "channelTitle": "JP News",
                    "publishedAt": "2026-12-03T08:00:00Z",
                },
                "statistics": {"viewCount": "88888", "likeCount": "400"},
                "contentDetails": {"duration": "PT3M0S"},
            },
            "vid_zh_ok": {
                "id": "vid_zh_ok",
                "snippet": {
                    "title": "台湾新闻焦点解析",
                    "channelTitle": "TW News",
                    "publishedAt": "2026-12-03T09:00:00Z",
                },
                "statistics": {"viewCount": "12000", "likeCount": "300"},
                "contentDetails": {"duration": "PT6M30S"},
            },
        }
        return MockResponse({"items": [catalog[vid] for vid in req_ids if vid in catalog]})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    md = await data_board.fetch_youtube_most_popular(
        "2026-12-04",
        {
            "regions": ["TW"],
            "region_label": "全球华语",
            "category_label": "新闻与政治",
            "search_query": "的|了|在",
            "language_filter": "zh",
            "window_hours": 24,
            "fallback_window_hours": 72,
        },
    )

    assert len(search_queries) == 2
    assert search_queries[0]["q"] == "的|了|在"
    assert search_queries[1]["q"] == "的|了|在"
    assert "已自动放宽至近 72 小时" in md
    assert "语言过滤：中文" in md
    assert "vid_zh_ok" in md
    assert "vid_id_only" not in md
    assert "vid_ja_bad" not in md


@pytest.mark.asyncio
async def test_youtube_translate_titles_and_graceful_fallback(data_env, monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "test-yt-key")
    monkeypatch.setattr(settings, "ai_enabled", True)

    class MockResponse:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, headers=None):
        if url == "https://www.googleapis.com/youtube/v3/search":
            return MockResponse(
                {
                    "items": [
                        {"id": {"videoId": "us_1"}},
                        {"id": {"videoId": "us_2"}},
                    ]
                }
            )
        return MockResponse(
            {
                "items": [
                    {
                        "id": "us_1",
                        "snippet": {
                            "title": "Building AI Agents in 2026",
                            "channelTitle": "TechLab",
                            "publishedAt": "2026-12-04T07:00:00Z",
                            "defaultAudioLanguage": "en",
                        },
                        "statistics": {"viewCount": "50000", "likeCount": "1200"},
                        "contentDetails": {"duration": "PT10M0S"},
                    },
                    {
                        "id": "us_2",
                        "snippet": {
                            "title": "Same Title",
                            "channelTitle": "Chan2",
                            "publishedAt": "2026-12-04T06:00:00Z",
                            "defaultAudioLanguage": "en-US",
                        },
                        "statistics": {"viewCount": "20000", "likeCount": "500"},
                        "contentDetails": {"duration": "PT5M0S"},
                    },
                ]
            }
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    async def fake_agy(prompt: str, timeout_seconds: int | None = None):
        return '```json\n{"translations": [{"id": "us_1", "title_zh": "2026年构建AI智能体"}, {"id": "us_2", "title_zh": "Same Title"}]}\n```'

    monkeypatch.setattr(data_board, "_run_agy_markdown", fake_agy)

    md = await data_board.fetch_youtube_most_popular(
        "2026-12-04",
        {
            "regions": ["US"],
            "region_label": "美国",
            "category_label": "科学与技术",
            "language_filter": "en",
            "translate_titles": True,
        },
    )
    assert "语言过滤：英文" in md
    assert "**2026年构建AI智能体** / Building AI Agents in 2026 [观看](https://www.youtube.com/watch?v=us_1)" in md
    assert "**Same Title** [观看](https://www.youtube.com/watch?v=us_2)" in md

    # Graceful fallback when _run_agy_markdown returns None or invalid JSON
    async def fake_agy_none(prompt: str, timeout_seconds: int | None = None):
        return None

    monkeypatch.setattr(data_board, "_run_agy_markdown", fake_agy_none)
    md_fallback = await data_board.fetch_youtube_most_popular(
        "2026-12-04",
        {
            "regions": ["US"],
            "region_label": "美国",
            "category_label": "科学与技术",
            "language_filter": "en",
            "translate_titles": True,
        },
    )
    assert "**Building AI Agents in 2026** [观看](https://www.youtube.com/watch?v=us_1)" in md_fallback
    assert "**Same Title** [观看](https://www.youtube.com/watch?v=us_2)" in md_fallback
