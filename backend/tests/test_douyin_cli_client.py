from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services import article_summarizer, cookie_alerts, douyin_cli_client
from app.services.storage import reset_storage_for_tests
from app.services.douyin_cli_client import (
    DouyinCliAuthError,
    DouyinCliError,
    DouyinComment,
    clean_high_quality_text,
    extract_douyin_video_id,
    fetch_douyin_video_context,
    fetch_video_comments,
    fetch_video_text,
    resolve_douyin_cli_bin,
    search_videos,
)


def test_extract_douyin_video_id():
    assert extract_douyin_video_id("https://www.douyin.com/video/7598765432109876543") == "7598765432109876543"
    assert extract_douyin_video_id("https://www.iesdouyin.com/share/video/7598765432109876543/?region=CN") == "7598765432109876543"
    assert extract_douyin_video_id("https://www.douyin.com/note/7511223344556677889") == "7511223344556677889"
    assert extract_douyin_video_id("https://www.youtube.com/watch?v=123456") is None
    assert extract_douyin_video_id("https://www.douyin.com/user/MS4wLjABAAAA") is None


def test_clean_high_quality_text():
    raw = (
        "第一句内容\n"
        "http://image-dy-a.byted.org/tos-cn-i-123/abc.jpg\n"
        + "\n".join(["重复的ASR噪声行"] * 12)
        + "\n\n\n\n"
        "最后一句内容 https://p3.byted.org/img/foo.png"
    )
    cleaned = clean_high_quality_text(raw, max_chars=200)
    assert "byted.org" not in cleaned
    assert cleaned.count("重复的ASR噪声行") == 1
    assert "\n\n\n" not in cleaned
    assert "第一句内容" in cleaned
    assert "最后一句内容" in cleaned

    truncated = clean_high_quality_text("甲" * 100, max_chars=20)
    assert len(truncated) == 20


def test_resolve_douyin_cli_bin_fallback(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin" / "douyin-open-cli"
    local_bin.parent.mkdir(parents=True, exist_ok=True)
    local_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    local_bin.chmod(0o755)

    monkeypatch.setattr(settings, "douyin_cli_bin", "douyin-open-cli")
    monkeypatch.setattr(douyin_cli_client.shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert resolve_douyin_cli_bin() == str(local_bin)


@pytest.mark.asyncio
async def test_fetch_video_text_and_errors(monkeypatch):
    async def fake_run_ok(args, timeout=None):
        assert args == ["video", "text", "--video-id", "12345"]
        return {
            "ok": True,
            "data": {
                "data": {
                    "high_quality_text": "干货总结\nhttp://img.byted.org/x.png\n干货总结\n第二段"
                }
            },
        }

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_ok)
    text = await fetch_video_text("12345")
    assert text == "干货总结\n第二段"

    async def fake_run_unavail(args, timeout=None):
        raise douyin_cli_client.DouyinCliError("item_id not available", err_no=28001007)

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_unavail)
    assert await fetch_video_text("12345") == ""

    async def fake_run_auth(args, timeout=None):
        raise DouyinCliAuthError("auth expired", code="AUTH_REQUIRED")

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_auth)
    with pytest.raises(DouyinCliAuthError):
        await fetch_video_text("12345")


@pytest.mark.asyncio
async def test_fetch_video_comments_both_schemas(monkeypatch):
    # Schema 1: data.http_responses[0].body.data
    async def fake_run_http_responses(args, timeout=None):
        return {
            "ok": True,
            "data": {
                "http_responses": [
                    {
                        "body": {
                            "data": {
                                "total": 42,
                                "comments": [
                                    {
                                        "cid": "c1",
                                        "text": "普通评论",
                                        "digg_count": 10,
                                        "user": {"nickname": "路人甲"},
                                        "reply_comment": [],
                                    },
                                    {
                                        "cid": "c2",
                                        "text": "神评太赞了",
                                        "digg_count": 999,
                                        "user": {"nickname": "热心网友"},
                                        "reply_comment": [
                                            {
                                                "text": "感谢支持",
                                                "label_text": "作者",
                                                "user": {"nickname": "UP主"},
                                            }
                                        ],
                                    },
                                ],
                            }
                        }
                    }
                ]
            },
        }

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_http_responses)
    total, comments = await fetch_video_comments("999", page_size=10)
    assert total == 42
    assert len(comments) == 2
    assert comments[0].cid == "c2"
    assert comments[0].digg_count == 999
    assert comments[0].replies == ["UP主(作者): 感谢支持"]

    # Schema 2: data.data
    async def fake_run_flat(args, timeout=None):
        return {
            "ok": True,
            "data": {
                "data": {
                    "total": 5,
                    "comments": [
                        {"cid": "c3", "text": "赞", "digg_count": 3, "user": {"nickname": "A"}}
                    ],
                }
            },
        }

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_flat)
    total2, comments2 = await fetch_video_comments("999", page_size=5)
    assert total2 == 5
    assert comments2[0].text == "赞"


@pytest.mark.asyncio
async def test_search_videos_and_context_auth_alert(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path / "cookies"))

    async def fake_run_search(args, timeout=None):
        return {
            "ok": True,
            "data": {
                "data": {
                    "video_list": [
                        {
                            "item_id": "777888",
                            "title": "AI编程实战",
                            "author": {"nickname": "极客君"},
                            "statistics": {"digg_count": 5200},
                            "create_time": 1764800000,
                            "duration_ms": 95000,
                            "high_quality_text": "正文\nhttp://a.byted.org/1.jpg\n正文",
                        }
                    ]
                }
            },
        }

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_search)
    videos = await search_videos("AI编程")
    assert len(videos) == 1
    assert videos[0].link == "https://www.douyin.com/video/777888"
    assert videos[0].digg_count == 5200
    assert videos[0].high_quality_text == "正文"

    async def fake_run_auth(args, timeout=None):
        raise DouyinCliAuthError("抖音 CLI 登录态已失效", code="AUTH_REFRESH_FAILED")

    monkeypatch.setattr(douyin_cli_client, "_run_douyin_cli", fake_run_auth)
    txt, cmts = await fetch_douyin_video_context("https://www.douyin.com/video/777888")
    assert txt == ""
    assert cmts == []
    alerts = cookie_alerts.list_cookie_alerts()
    assert any(a["platform"] == "douyin_cli" and a["reason"] == "auth_expired" for a in alerts)


@pytest.mark.asyncio
async def test_run_douyin_cli_auth_error_detection(tmp_path, monkeypatch):
    cli_script = tmp_path / "douyin-open-cli"
    cli_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    cli_script.chmod(0o755)
    monkeypatch.setattr(settings, "douyin_cli_bin", str(cli_script))

    class FakeProc:
        returncode = 1

        async def communicate(self):
            payload = {"ok": False, "error": {"code": "AUTH_REQUIRED", "message": "login required"}}
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(douyin_cli_client.asyncio, "create_subprocess_exec", fake_exec)
    douyin_cli_client.reset_cli_circuit()
    with pytest.raises(DouyinCliAuthError):
        await douyin_cli_client._run_douyin_cli(["video", "text", "--video-id", "1"])
    assert douyin_cli_client.is_cli_circuit_open() is True
    douyin_cli_client.reset_cli_circuit()


@pytest.mark.asyncio
async def test_cli_circuit_breaker_fast_fail_and_credential_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path / "cookies"))
    fake_home = tmp_path / "home"
    state_dir = fake_home / "Library" / "Application Support" / "douyin-open-cli"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    cli_script = tmp_path / "douyin-open-cli"
    cli_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    cli_script.chmod(0o755)
    monkeypatch.setattr(settings, "douyin_cli_bin", str(cli_script))

    douyin_cli_client.reset_cli_circuit()
    cookie_alerts.record_cookie_alert("douyin_cli", "auth_expired", "expired")

    calls = {"count": 0, "mode": "auth_fail"}

    class FakeProc:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.returncode = 1 if mode == "auth_fail" else 0

        async def communicate(self):
            if self.mode == "auth_fail":
                payload = {"ok": False, "error": {"code": "AUTH_REQUIRED", "message": "login required"}}
            else:
                payload = {"ok": True, "data": {"data": {"high_quality_text": "恢复后的文本"}}}
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        calls["count"] += 1
        return FakeProc(calls["mode"])

    monkeypatch.setattr(douyin_cli_client.asyncio, "create_subprocess_exec", fake_exec)

    # First call hits AUTH_REQUIRED and opens circuit immediately
    with pytest.raises(DouyinCliAuthError) as exc_info:
        await douyin_cli_client._run_douyin_cli(["video", "text", "--video-id", "1"])
    assert exc_info.value.code == "AUTH_REQUIRED"
    assert calls["count"] == 1
    assert douyin_cli_client.is_cli_circuit_open() is True

    # Second call fast-fails with CIRCUIT_OPEN without spawning subprocess (raises DouyinCliError, not AuthError)
    with pytest.raises(DouyinCliError) as exc_info2:
        await douyin_cli_client._run_douyin_cli(["video", "text", "--video-id", "1"])
    assert not isinstance(exc_info2.value, DouyinCliAuthError)
    assert exc_info2.value.code == "CIRCUIT_OPEN"
    assert calls["count"] == 1

    # Updating CLI state file mtime closes circuit for probe; success clears douyin_cli alert
    import os
    marker = state_dir / "auth-state.json"
    marker.write_text("{}", encoding="utf-8")
    future_ts = marker.stat().st_mtime + 10.0
    os.utime(marker, (future_ts, future_ts))

    calls["mode"] = "ok"
    res = await douyin_cli_client._run_douyin_cli(["video", "text", "--video-id", "1"])
    assert res["ok"] is True
    assert calls["count"] == 2
    assert douyin_cli_client.is_cli_circuit_open() is False
    assert cookie_alerts.list_cookie_alerts() == []
    douyin_cli_client.reset_cli_circuit()


@pytest.mark.asyncio
async def test_article_summarizer_douyin_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "md_archive_dir", str(tmp_path / "res"))
    reset_storage_for_tests()

    item = SimpleNamespace(
        id=101,
        url="https://www.douyin.com/video/7598765432109876543",
        source_name="抖音测试号",
        digest_date="2026-12-04",
        title_zh="AI Agent 开发入门",
        original_title="AI Agent 开发入门",
        summary_zh="简介",
        raw_excerpt="简介",
        content_type="video",
    )
    planet = SimpleNamespace(slug="subscriptions", name="我的订阅")

    async def fake_find_video(_it):
        return None

    monkeypatch.setattr(article_summarizer, "find_existing_video_path", fake_find_video)
    monkeypatch.setattr(article_summarizer, "schedule_video_download", lambda _it: True)

    async def fail_if_called(_it):
        raise AssertionError("_extract_video_subtitles should be skipped when douyin_text is present")

    monkeypatch.setattr(article_summarizer, "_extract_video_subtitles", fail_if_called)

    async def fake_context(_url):
        return (
            "这是抖音官方提取的高质量文稿内容。",
            [DouyinComment(cid="1", text="太实用了", digg_count=88, nickname="观众A", replies=["作者: 谢谢"])],
        )

    monkeypatch.setattr(article_summarizer, "fetch_douyin_video_context", fake_context)

    captured_prompts: list[str] = []

    async def fake_agy(prompt: str):
        captured_prompts.append(prompt)
        return "# AI Agent 开发入门\n\n## 核心要点\n- 要点1"

    monkeypatch.setattr(article_summarizer, "_run_agy_markdown", fake_agy)

    md, saved_path, ai_ok, _ = await article_summarizer._generate_video_markdown(item, planet)
    assert ai_ok is True
    assert (tmp_path / "res" / saved_path).is_file()
    assert "热门评论与作者回复" in captured_prompts[0]
    assert "太实用了" in captured_prompts[0]
    assert "这是抖音官方提取的高质量文稿内容。" in captured_prompts[0]
    assert item.url in md


@pytest.mark.asyncio
async def test_run_douyin_cli_unknown_command_does_not_trigger_auth_error(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "cookies_dir", str(tmp_path / "cookies"))
    cli_script = tmp_path / "douyin-open-cli"
    cli_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    cli_script.chmod(0o755)
    monkeypatch.setattr(settings, "douyin_cli_bin", str(cli_script))

    class FakeProc:
        returncode = 2

        async def communicate(self):
            payload = {
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": 'unknown command "search" for "douyin-open-cli"',
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(douyin_cli_client.asyncio, "create_subprocess_exec", fake_exec)
    douyin_cli_client.reset_cli_circuit()

    with pytest.raises(DouyinCliError) as exc_info:
        await douyin_cli_client._run_douyin_cli(["search", "video", "--keyword", "AI"])
    assert not isinstance(exc_info.value, DouyinCliAuthError)
    assert exc_info.value.code == "INVALID_ARGUMENT"
    assert "unknown command" in str(exc_info.value).lower()
    assert cookie_alerts.list_cookie_alerts() == []
    douyin_cli_client.reset_cli_circuit()
