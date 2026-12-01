from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal, init_db
from app.main import app
from app.services import data_board
from app.services.data_board import (
    DataTabNotFoundError,
    get_data_config,
    read_data_content,
    refresh_data_content,
    resolve_archive_path,
)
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
    assert data_planet["source_names"] == ["斗鱼"]
    assert data_planet["news_count"] == 3

    # Config endpoint
    cfg_res = client.get("/api/data/config", headers=headers)
    assert cfg_res.status_code == 200
    assert cfg_res.json()["sources"][0]["id"] == "douyu"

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
