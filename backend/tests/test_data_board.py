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
    get_data_config,
    read_data_content,
    refresh_data_content,
    resolve_archive_path,
)
from app.services.douyin_cli_client import DouyinCliAuthError, DouyinComment, DouyinVideoItem
from app.services.source_loader import sync_sources_from_yaml


@pytest.fixture()
def data_env(tmp_path, monkeypatch):
    archive_dir = tmp_path / "res"
    archive_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "md_archive_dir", str(archive_dir))
    return archive_dir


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


def test_read_data_content_exact_fallback_and_empty(data_env):
    # Empty state
    empty_res = read_data_content("douyu", "daily", "2026-12-01")
    assert empty_res.exists is False
    assert empty_res.actual_date is None
    assert empty_res.is_fallback is False
    assert empty_res.content_md == ""
    assert empty_res.md_path is None
    assert empty_res.updated_at is None

    # Create historical files and verify fallback picks latest
    douyu_dir = data_env / "douyu"
    douyu_dir.mkdir(parents=True, exist_ok=True)
    (douyu_dir / "personal_ranking_2026-11-28_daily.md").write_text("# old", encoding="utf-8")
    (douyu_dir / "personal_ranking_2026-11-30_daily.md").write_text("# latest-fallback", encoding="utf-8")

    fallback_res = read_data_content("douyu", "daily", "2026-12-01")
    assert fallback_res.exists is True
    assert fallback_res.is_fallback is True
    assert fallback_res.requested_date == "2026-12-01"
    assert fallback_res.actual_date == "2026-11-30"
    assert fallback_res.content_md == "# latest-fallback"
    assert fallback_res.updated_at is not None

    # Create exact target_date file
    (douyu_dir / "personal_ranking_2026-12-01_daily.md").write_text("# today", encoding="utf-8")
    exact_res = read_data_content("douyu", "daily", "2026-12-01")
    assert exact_res.exists is True
    assert exact_res.is_fallback is False
    assert exact_res.actual_date == "2026-12-01"
    assert exact_res.content_md == "# today"

    with pytest.raises(DataTabNotFoundError):
        read_data_content("unknown", "daily", "2026-12-01")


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
    assert data_planet["source_names"] == ["斗鱼", "抖音热点"]
    assert data_planet["news_count"] == 9

    # Config endpoint
    cfg_res = client.get("/api/data/config", headers=headers)
    assert cfg_res.status_code == 200
    sources_json = cfg_res.json()["sources"]
    assert [s["id"] for s in sources_json] == ["douyu", "douyin"]
    assert len(sources_json[1]["categories"]) == 6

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
async def test_douyin_keyword_hotspot_dedup_fallback_and_auth_error(data_env, monkeypatch):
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

    # Auth error propagates as DataProviderError
    async def auth_fail(*args, **kwargs):
        raise DouyinCliAuthError("抖音 CLI 登录态已失效，请在终端执行 douyin-open-cli auth login 重新扫码授权。")

    monkeypatch.setattr(data_board, "search_videos", auth_fail)
    with pytest.raises(DataProviderError, match="douyin-open-cli auth login"):
        await refresh_data_content("douyin", "ai_coding", "2026-12-04")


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
