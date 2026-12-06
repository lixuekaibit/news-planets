from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models import NewsItem, Planet
from app.services import article_summarizer
from app.services.fetcher import compute_url_hash
from app.services.source_loader import sync_sources_from_yaml
from app.services.storage import (
    DiskLRUCache,
    GoogleDriveStorageBackend,
    LocalStorageBackend,
    reset_storage_for_tests,
)


def test_parsed_daily_fetch_hours_and_status_schedule(monkeypatch):
    default_cfg = Settings(
        daily_fetch_hours="11,20",
        daily_fetch_hour=11,
    )
    assert default_cfg.parsed_daily_fetch_hours == [11, 20]

    noisy_cfg = Settings(
        daily_fetch_hours=" 20 , 11 , 11 , bad , -1 , 24 , 0 ",
        daily_fetch_hour=9,
    )
    assert noisy_cfg.parsed_daily_fetch_hours == [0, 11, 20]

    fallback_cfg = Settings(
        daily_fetch_hours=" , nope , 99 ",
        daily_fetch_hour=11,
    )
    assert fallback_cfg.parsed_daily_fetch_hours == [11]

    monkeypatch.setattr(settings, "app_access_token", "")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    monkeypatch.setattr(settings, "daily_fetch_hours", "11,20")
    monkeypatch.setattr(settings, "daily_fetch_hour", 11)
    monkeypatch.setattr(settings, "daily_fetch_minute", 0)
    monkeypatch.setattr(settings, "scheduler_timezone", "Asia/Shanghai")

    init_db()
    with TestClient(app) as tc:
        res = tc.get("/api/status")
    assert res.status_code == 200
    data = res.json()
    assert data["scheduler_enabled"] is True
    assert data["schedule"] == "每日 11:00、20:00 (Asia/Shanghai)"


def test_scheduler_disabled_skips_lifespan_and_reports_paused(monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(settings, "app_access_token", "")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)
    monkeypatch.setattr(settings, "scheduler_enabled", False)

    called = False

    def _fail_scheduler(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("AsyncIOScheduler should not be instantiated when scheduler_enabled=False")

    monkeypatch.setattr(main_module, "AsyncIOScheduler", _fail_scheduler)

    init_db()
    with TestClient(app) as tc:
        res = tc.get("/api/status")
    assert called is False
    assert res.status_code == 200
    data = res.json()
    assert data["scheduler_enabled"] is False
    assert data["schedule"] == "已暂停"


def test_disk_lru_cache_put_get_eviction_and_security(tmp_path: Path):
    cache = DiskLRUCache(tmp_path / "disk_cache", max_bytes=10)

    with pytest.raises(ValueError):
        cache.put_bytes("../escape.bin", b"1234")

    # Oversized payload is skipped
    assert cache.put_bytes("too_big.bin", b"01234567890") is None
    assert cache.get_path("too_big.bin") is None

    p_a = cache.put_bytes("dir/a.bin", b"aaaa")
    assert p_a is not None
    os.utime(p_a, (1000, 1000))

    p_b = cache.put_bytes("dir/b.bin", b"bbbb")
    assert p_b is not None
    os.utime(p_b, (2000, 2000))

    # Touch a.bin so b.bin becomes the oldest-mtime entry
    assert cache.get_path("dir/a.bin") is not None

    src_c = tmp_path / "src_c.bin"
    src_c.write_bytes(b"cccc")
    p_c = cache.put_file("dir/c.bin", src_c)
    assert p_c is not None

    # Total was 12 > 10, so b.bin should be evicted while a.bin and c.bin stay
    assert cache.get_path("dir/b.bin") is None
    assert cache.get_path("dir/a.bin") is not None
    assert cache.get_path("dir/c.bin") is not None

    cache.invalidate_prefix("dir/")
    assert cache.get_path("dir/a.bin") is None
    assert cache.get_path("dir/c.bin") is None


def test_gdrive_backend_iter_range_hits_disk_cache_without_http(tmp_path: Path):
    async def _run() -> None:
        http_calls = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            raise AssertionError(f"Unexpected remote Drive HTTP call: {request.method} {request.url}")

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        backend = GoogleDriveStorageBackend(
            root_folder_id="root-id",
            media_cache_mb=0,
            disk_cache_dir=tmp_path / "media_cache",
            disk_cache_max_bytes=1024 * 1024,
            client=client,
        )
        try:
            assert backend._disk_cache is not None
            backend._disk_cache.put_bytes("douyin/clip.mp4", b"0123456789abcdef")

            chunks: list[bytes] = []
            async for chunk in backend.iter_range("douyin/clip.mp4", 4, 11, chunk_size=3):
                chunks.append(chunk)

            assert b"".join(chunks) == b"456789ab"
            assert http_calls == 0
        finally:
            await backend.close()
            await client.aclose()

    asyncio.run(_run())


def test_download_video_file_uses_720p_format_selector(monkeypatch, tmp_path: Path):
    captured_cmds: list[list[str]] = []

    monkeypatch.setattr(settings, "staging_tmp_dir", str(tmp_path / "staging"))
    monkeypatch.setattr(settings, "video_max_height", 720)
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path / "archive"))
    monkeypatch.setattr(settings, "storage_backend", "local")
    reset_storage_for_tests()

    def _fake_which(name: str) -> str | None:
        if name == settings.ytdlp_bin:
            return "/usr/local/bin/yt-dlp"
        return None

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def _fake_exec(*cmd, **kwargs):
        cmd_list = [str(part) for part in cmd]
        captured_cmds.append(cmd_list)
        out_idx = cmd_list.index("-o") + 1
        out_path = Path(cmd_list[out_idx].replace("%(ext)s", "mp4"))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"fake-mp4-data")
        return _FakeProc()

    monkeypatch.setattr(article_summarizer.shutil, "which", _fake_which)
    monkeypatch.setattr(article_summarizer.asyncio, "create_subprocess_exec", _fake_exec)

    async def _run() -> str | None:
        return await article_summarizer._download_video_file(
            item_id=99,
            url="https://example.com/video/99",
            source_name="YouTube",
            source_dir_name="youtube",
            stem="2026-12-05_sample_99",
        )

    rel_path = asyncio.run(_run())
    reset_storage_for_tests()

    assert rel_path == "youtube/2026-12-05_sample_99.mp4"
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    fmt = cmd[cmd.index("-f") + 1]
    assert fmt == (
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
        "best[height<=720][ext=mp4]/best[height<=720]/best"
    )


def test_news_detail_video_status_states(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(settings, "app_access_token", "")
    monkeypatch.setattr(settings, "trust_cloudflare_access", False)
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path / "archive"))
    monkeypatch.setattr(settings, "storage_backend", "local")
    reset_storage_for_tests()

    init_db()
    db = SessionLocal()
    created_ids: list[int] = []
    try:
        sync_sources_from_yaml(db)
        planet = db.query(Planet).filter(Planet.slug == "tech-business").first()
        assert planet is not None

        storage = LocalStorageBackend(tmp_path / "archive")
        asyncio.run(storage.write_text("other/ready.md", "# Ready"))
        asyncio.run(storage.write_bytes("other/ready.mp4", b"mp4bytes"))
        asyncio.run(storage.write_text("other/downloading.md", "# Downloading"))
        asyncio.run(storage.write_text("other/article.md", "# Article"))

        items = [
            NewsItem(
                planet_id=planet.id,
                digest_date="2026-12-05",
                source_name="Test",
                url="https://example.com/perf-ready-video",
                url_hash=compute_url_hash("https://example.com/perf-ready-video"),
                original_title="Ready Video",
                title_zh="Ready Video",
                summary_zh="Summary",
                detail_md="# Ready",
                md_path="other/ready.md",
                content_type="video",
                video_path="other/ready.mp4",
                hot_score=90,
                tags_json=json.dumps([]),
                ai_processed=True,
            ),
            NewsItem(
                planet_id=planet.id,
                digest_date="2026-12-05",
                source_name="Test",
                url="https://example.com/perf-downloading-video",
                url_hash=compute_url_hash("https://example.com/perf-downloading-video"),
                original_title="Downloading Video",
                title_zh="Downloading Video",
                summary_zh="Summary",
                detail_md="# Downloading",
                md_path="other/downloading.md",
                content_type="video",
                video_path=None,
                hot_score=80,
                tags_json=json.dumps([]),
                ai_processed=True,
            ),
            NewsItem(
                planet_id=planet.id,
                digest_date="2026-12-05",
                source_name="Test",
                url="https://example.com/perf-article",
                url_hash=compute_url_hash("https://example.com/perf-article"),
                original_title="Article",
                title_zh="Article",
                summary_zh="Summary",
                detail_md="# Article",
                md_path="other/article.md",
                content_type="article",
                video_path=None,
                hot_score=70,
                tags_json=json.dumps([]),
                ai_processed=True,
            ),
        ]
        for item in items:
            db.add(item)
        db.commit()
        for item in items:
            db.refresh(item)
            created_ids.append(item.id)

        ready_id, downloading_id, article_id = created_ids

        monkeypatch.setattr(
            article_summarizer,
            "is_video_downloading",
            lambda item_id: item_id == downloading_id,
        )
        # Prevent TestClient from spawning real yt-dlp for downloading_id
        monkeypatch.setattr(article_summarizer, "schedule_video_download", lambda item: False)
        import app.routers.api as api_router

        monkeypatch.setattr(
            api_router,
            "is_video_downloading",
            lambda item_id: item_id == downloading_id,
        )
        monkeypatch.setattr(api_router, "schedule_video_download", lambda item: False)

        with TestClient(app) as tc:
            r_ready = tc.get(f"/api/news/{ready_id}/detail")
            assert r_ready.status_code == 200
            assert r_ready.json()["video_status"] == "ready"

            r_dl = tc.get(f"/api/news/{downloading_id}/detail")
            assert r_dl.status_code == 200
            assert r_dl.json()["video_status"] == "downloading"

            r_art = tc.get(f"/api/news/{article_id}/detail")
            assert r_art.status_code == 200
            assert r_art.json()["video_status"] == "none"
    finally:
        if created_ids:
            db.query(NewsItem).filter(NewsItem.id.in_(created_ids)).delete(synchronize_session=False)
            db.commit()
        db.close()
        reset_storage_for_tests()


def test_schedule_pregen_for_items_dedup_concurrency_and_persistence(monkeypatch):
    # Safe no-op when no event loop is running
    assert article_summarizer.schedule_pregen_for_items([1, 2]) == 0

    init_db()
    db = SessionLocal()
    created_ids: list[int] = []
    try:
        sync_sources_from_yaml(db)
        planet = db.query(Planet).filter(Planet.slug == "tech-business").first()
        assert planet is not None

        item1 = NewsItem(
            planet_id=planet.id,
            digest_date="2026-12-05",
            source_name="Test",
            url="https://example.com/pregen-1",
            url_hash=compute_url_hash("https://example.com/pregen-1"),
            original_title="Pregen 1",
            title_zh="Pregen 1",
            summary_zh="Summary 1",
            content_type="article",
            hot_score=90,
            tags_json=json.dumps([]),
            ai_processed=True,
        )
        item2 = NewsItem(
            planet_id=planet.id,
            digest_date="2026-12-05",
            source_name="Test",
            url="https://example.com/pregen-2",
            url_hash=compute_url_hash("https://example.com/pregen-2"),
            original_title="Pregen 2",
            title_zh="Pregen 2",
            summary_zh="Summary 2",
            detail_md="# Existing",
            md_path="other/existing.md",
            content_type="video",
            video_path=None,
            hot_score=80,
            tags_json=json.dumps([]),
            ai_processed=True,
        )
        item3 = NewsItem(
            planet_id=planet.id,
            digest_date="2026-12-05",
            source_name="Test",
            url="https://example.com/pregen-3",
            url_hash=compute_url_hash("https://example.com/pregen-3"),
            original_title="Pregen 3",
            title_zh="Pregen 3",
            summary_zh="Summary 3",
            content_type="article",
            hot_score=70,
            tags_json=json.dumps([]),
            ai_processed=True,
        )
        for item in (item1, item2, item3):
            db.add(item)
        db.commit()
        for item in (item1, item2, item3):
            db.refresh(item)
            created_ids.append(item.id)

        monkeypatch.setattr(settings, "detail_pregen_concurrency", 2)
        active = 0
        max_active = 0
        video_scheduled: list[int] = []

        async def _fake_generate(item: NewsItem, planet_obj: Planet):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.02)
                if item.id == item3.id:
                    raise RuntimeError("simulated error")
                return f"# Generated {item.id}", f"other/gen_{item.id}.md", True, None
            finally:
                active -= 1

        monkeypatch.setattr(article_summarizer, "generate_detailed_markdown", _fake_generate)
        monkeypatch.setattr(
            article_summarizer,
            "schedule_video_download",
            lambda item: video_scheduled.append(item.id) or True,
        )

        async def _run() -> None:
            article_summarizer._pregen_tasks.clear()
            article_summarizer._pregen_semaphores.clear()
            count1 = article_summarizer.schedule_pregen_for_items(
                [item1.id, item1.id, item2.id, item3.id]
            )
            count2 = article_summarizer.schedule_pregen_for_items([item1.id, item2.id])
            assert count1 == 3
            assert count2 == 0
            tasks = list(article_summarizer._pregen_tasks.values())
            await asyncio.gather(*tasks)

        asyncio.run(_run())

        assert max_active <= 2
        assert video_scheduled == [item2.id]

        db.expire_all()
        refreshed_1 = db.get(NewsItem, item1.id)
        refreshed_3 = db.get(NewsItem, item3.id)
        assert refreshed_1 is not None
        assert refreshed_1.detail_md == f"# Generated {item1.id}"
        assert refreshed_1.md_path == f"other/gen_{item1.id}.md"
        assert refreshed_3 is not None
        assert not refreshed_3.detail_md
    finally:
        if created_ids:
            db.query(NewsItem).filter(NewsItem.id.in_(created_ids)).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_run_daily_fetch_pregens_only_subscriptions(monkeypatch):
    from app.models import FetchRun
    from app.services import pipeline

    init_db()
    db = SessionLocal()
    created_item_ids: list[int] = []
    created_run_ids: list[int] = []
    try:
        sync_sources_from_yaml(db)
        sub_planet = db.query(Planet).filter(Planet.slug == "subscriptions").first()
        world_planet = db.query(Planet).filter(Planet.slug == "world-news").first()
        assert sub_planet is not None
        assert world_planet is not None

        digest_date = pipeline.current_digest_date()
        sub_item = NewsItem(
            planet_id=sub_planet.id,
            digest_date=digest_date,
            source_name="TestSub",
            url="https://example.com/pregen-sub-only",
            url_hash=compute_url_hash("https://example.com/pregen-sub-only"),
            original_title="Sub Item",
            title_zh="Sub Item",
            summary_zh="Summary",
            content_type="article",
            hot_score=90,
            tags_json=json.dumps([]),
            ai_processed=True,
        )
        world_item = NewsItem(
            planet_id=world_planet.id,
            digest_date=digest_date,
            source_name="TestWorld",
            url="https://example.com/pregen-world-skip",
            url_hash=compute_url_hash("https://example.com/pregen-world-skip"),
            original_title="World Item",
            title_zh="World Item",
            summary_zh="Summary",
            content_type="article",
            hot_score=90,
            tags_json=json.dumps([]),
            ai_processed=True,
        )
        db.add(sub_item)
        db.add(world_item)
        db.commit()
        db.refresh(sub_item)
        db.refresh(world_item)
        created_item_ids.extend([sub_item.id, world_item.id])

        monkeypatch.setattr(pipeline, "sync_sources_from_yaml", lambda _db: None)

        async def _fake_fetch_source(*args, **kwargs):
            return []

        monkeypatch.setattr(pipeline, "fetch_source", _fake_fetch_source)

        scheduled_calls: list[list[int]] = []
        monkeypatch.setattr(
            pipeline,
            "schedule_pregen_for_items",
            lambda ids: scheduled_calls.append(list(ids)) or len(ids),
        )

        status1, _, run1 = asyncio.run(pipeline.run_daily_fetch(trigger_type="scheduled", force=True))
        if run1 is not None:
            created_run_ids.append(run1.id)
        assert status1 == "ok"
        assert len(scheduled_calls) == 1
        assert sub_item.id in scheduled_calls[0]
        assert world_item.id not in scheduled_calls[0]

        scheduled_calls.clear()
        status2, _, run2 = asyncio.run(
            pipeline.run_daily_fetch(trigger_type="manual", force=True, planet_slug="world-news")
        )
        if run2 is not None:
            created_run_ids.append(run2.id)
        assert status2 == "ok"
        assert scheduled_calls == []
    finally:
        if created_item_ids:
            db.query(NewsItem).filter(NewsItem.id.in_(created_item_ids)).delete(
                synchronize_session=False
            )
        if created_run_ids:
            db.query(FetchRun).filter(FetchRun.id.in_(created_run_ids)).delete(
                synchronize_session=False
            )
        db.commit()
        db.close()


def test_default_settings_agy_model_and_effort():
    cfg = Settings(_env_file=None)
    assert cfg.agy_model == "gemini-4-hydrogen-medium"
    assert cfg.agy_effort == "medium"
