from __future__ import annotations

import json
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models import NewsItem, Planet
from app.services.ai_processor import _extract_items_payload
from app.services.article_summarizer import resolve_xdownloader_source, sanitize_filename
from app.services.fetcher import compute_url_hash, normalize_url
from app.services.source_loader import is_safe_http_url, sync_sources_from_yaml


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(settings, "app_access_token", "test-secret-passcode")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)
    monkeypatch.setattr(settings, "cookie_secure", False)

    init_db()
    db = SessionLocal()
    try:
        sync_sources_from_yaml(db)
        planet = db.query(Planet).filter(Planet.slug == "tech-business").first()
        if planet:
            url = "https://example.com/news-planets-test-article"
            url_hash = compute_url_hash(url)
            existing = db.query(NewsItem).filter(NewsItem.url_hash == url_hash).first()
            if not existing:
                db.add(
                    NewsItem(
                        planet_id=planet.id,
                        digest_date="2026-11-30",
                        source_name="Test Source",
                        url=url,
                        url_hash=url_hash,
                        original_title="Breaking AI Breakthrough",
                        title_zh="重大 AI 技术突破测试",
                        summary_zh="这是一条用于自动化测试的 AI 热点摘要。",
                        hot_score=95,
                        tags_json=json.dumps(["AI", "测试"], ensure_ascii=False),
                        ai_processed=True,
                    )
                )
                db.commit()
    finally:
        db.close()

    with TestClient(app) as tc:
        yield tc

    # Clean up test record so local dev DB stays clean
    db = SessionLocal()
    try:
        url_hash = compute_url_hash("https://example.com/news-planets-test-article")
        db.query(NewsItem).filter(NewsItem.url_hash == url_hash).delete()
        db.commit()
    finally:
        db.close()


def test_spa_root_served(client: TestClient):
    res = client.get("/")
    assert res.status_code == 200
    assert "News Planets" in res.text


def test_health_and_security_headers(client: TestClient):
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
    assert res.headers.get("X-Frame-Options") == "DENY"
    assert res.headers.get("X-Content-Type-Options") == "nosniff"


def test_private_auth_blocks_unauthenticated_and_allows_login(client: TestClient):
    # Blocked before login
    res = client.get("/api/planets")
    assert res.status_code == 401

    # Wrong passcode rejected
    bad = client.post("/api/auth/login", json={"passcode": "wrong"})
    assert bad.status_code == 401

    # Correct passcode sets session cookie
    ok = client.post("/api/auth/login", json={"passcode": "test-secret-passcode"})
    assert ok.status_code == 200
    assert ok.json()["authenticated"] is True

    # Now planets & search succeed
    planets = client.get("/api/planets?date=2026-11-30")
    assert planets.status_code == 200
    data = planets.json()
    assert len(data) == 7
    ai_planet = next(p for p in data if p["slug"] == "tech-business")
    assert ai_planet["news_count"] >= 1

    search = client.get("/api/search?q=突破")
    assert search.status_code == 200
    assert any("突破" in item["title_zh"] for item in search.json())


def test_url_sanitization_and_ai_json_extraction():
    assert is_safe_http_url("https://openai.com/news") is True
    assert is_safe_http_url("javascript:alert(1)") is False
    assert is_safe_http_url("file:///etc/passwd") is False

    norm = normalize_url("https://example.com/post?id=42&utm_source=twitter#section")
    assert norm == "https://example.com/post?id=42"

    wrapped = json.dumps({"result": json.dumps({"items": [{"id": 0, "title_zh": "测试"}]})})
    extracted = _extract_items_payload(wrapped)
    assert extracted == [{"id": 0, "title_zh": "测试"}]


def test_xdownloader_source_mapping():
    assert resolve_xdownloader_source("https://github.com/openai/codex") == "github"
    assert resolve_xdownloader_source("https://www.youtube.com/watch?v=123") == "youtube"
    assert resolve_xdownloader_source("https://x.com/user/status/1") == "x"
    assert resolve_xdownloader_source("https://feeds.bbci.co.uk/news/world") == "bbci"
    assert resolve_xdownloader_source("https://www.bbc.com/sport/football/123") == "bbc"
    assert resolve_xdownloader_source("https://www.espn.com/nba/story/123") == "espn"
    assert resolve_xdownloader_source("https://www.chinanews.com.cn/ty/2026/1.shtml") == "chinanews"
    assert resolve_xdownloader_source("https://news.google.com/rss/articles/abc", "新华社") == "xinhua"
    assert sanitize_filename("GPT-6: 突破/发布?") == "GPT-6_突破_发布"
