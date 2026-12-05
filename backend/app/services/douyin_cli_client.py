from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.config import settings
from app.services.cookie_alerts import clear_cookie_alert, record_cookie_alert
from app.services.douyin_fetcher import is_douyin_url

logger = logging.getLogger(__name__)

_CLI_SEMAPHORE = asyncio.Semaphore(4)
_BYTED_IMAGE_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]]*byted\.org[^\s\"'<>()\[\]]*", re.IGNORECASE)
_VIDEO_ID_RE = re.compile(r"/(?:share/)?(?:video|note)/(\d+)")
_AUTH_ERROR_CODES = {"AUTH_REQUIRED", "AUTH_REFRESH_FAILED"}

_CLI_CIRCUIT_COOLDOWN_SECONDS = 600.0
_CLI_FAILURE_THRESHOLD = 2
_cli_circuit_open_until: float = 0.0
_cli_circuit_reason: str = ""
_cli_consecutive_failures: int = 0
_cli_cred_mtime_snapshot: float = 0.0


def _get_cli_credential_mtime() -> float:
    """Return latest mtime across known douyin-open-cli state directories."""
    home = Path.home()
    candidates = (
        home / "Library" / "Application Support" / "douyin-open-cli",
        home / ".config" / "douyin-open-cli",
        home / ".local" / "share" / "douyin-open-cli",
    )
    latest = 0.0
    for base in candidates:
        try:
            if not base.exists():
                continue
            latest = max(latest, base.stat().st_mtime)
            if base.is_dir():
                for child in base.iterdir():
                    try:
                        latest = max(latest, child.stat().st_mtime)
                    except OSError:
                        continue
        except OSError:
            continue
    return latest


def reset_cli_circuit() -> None:
    """Reset in-memory douyin-open-cli circuit breaker state."""
    global _cli_circuit_open_until, _cli_circuit_reason, _cli_consecutive_failures, _cli_cred_mtime_snapshot
    _cli_circuit_open_until = 0.0
    _cli_circuit_reason = ""
    _cli_consecutive_failures = 0
    _cli_cred_mtime_snapshot = 0.0


def is_cli_circuit_open() -> bool:
    """Return True when douyin-open-cli is in cooldown and should be skipped immediately."""
    global _cli_circuit_open_until, _cli_circuit_reason, _cli_consecutive_failures, _cli_cred_mtime_snapshot
    if _cli_circuit_open_until <= 0.0:
        return False
    now = time.monotonic()
    if now >= _cli_circuit_open_until:
        _cli_circuit_open_until = 0.0
        _cli_consecutive_failures = 0
        return False
    current_mtime = _get_cli_credential_mtime()
    if current_mtime > _cli_cred_mtime_snapshot:
        logger.info("Detected douyin-open-cli state update; closing circuit breaker for probe.")
        _cli_circuit_open_until = 0.0
        _cli_consecutive_failures = 0
        _cli_cred_mtime_snapshot = current_mtime
        return False
    return True


def get_cli_circuit_reason() -> str:
    return _cli_circuit_reason


def _record_cli_success() -> None:
    global _cli_circuit_open_until, _cli_circuit_reason, _cli_consecutive_failures, _cli_cred_mtime_snapshot
    was_degraded = _cli_circuit_open_until > 0.0 or _cli_consecutive_failures > 0 or bool(_cli_circuit_reason)
    _cli_circuit_open_until = 0.0
    _cli_circuit_reason = ""
    _cli_consecutive_failures = 0
    _cli_cred_mtime_snapshot = _get_cli_credential_mtime()
    if was_degraded:
        clear_cookie_alert("douyin_cli")


def _record_cli_failure(reason: str, *, auth_error: bool = False) -> None:
    global _cli_circuit_open_until, _cli_circuit_reason, _cli_consecutive_failures, _cli_cred_mtime_snapshot
    _cli_consecutive_failures += 1
    if auth_error or _cli_consecutive_failures >= _CLI_FAILURE_THRESHOLD:
        _cli_circuit_open_until = time.monotonic() + _CLI_CIRCUIT_COOLDOWN_SECONDS
        _cli_circuit_reason = reason
        _cli_cred_mtime_snapshot = _get_cli_credential_mtime()
        logger.warning(
            "Opening douyin-open-cli circuit breaker for %.0fs (%s)",
            _CLI_CIRCUIT_COOLDOWN_SECONDS,
            reason,
        )


class DouyinCliError(RuntimeError):
    """Raised when douyin-open-cli fails or returns an unexpected error."""

    def __init__(self, message: str, *, err_no: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.err_no = err_no
        self.code = code


class DouyinCliAuthError(DouyinCliError):
    """Raised when douyin-open-cli authentication has expired or is missing."""


@dataclass(frozen=True)
class DouyinComment:
    cid: str
    text: str
    digg_count: int
    nickname: str
    replies: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DouyinVideoItem:
    item_id: str
    title: str
    nickname: str
    digg_count: int
    create_time: int
    duration_ms: int
    link: str
    high_quality_text: str
    comment_total: int = 0
    top_comments: tuple[DouyinComment, ...] = ()


def resolve_douyin_cli_bin() -> str | None:
    """Resolve the douyin-open-cli executable path."""
    configured = (settings.douyin_cli_bin or "").strip() or "douyin-open-cli"
    found = shutil.which(configured)
    if found:
        return found

    if configured == "douyin-open-cli":
        fallback = Path.home() / ".local" / "bin" / "douyin-open-cli"
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback)
    return None


def extract_douyin_video_id(url: str) -> str | None:
    """Extract numeric video/note ID from douyin.com or iesdouyin.com URLs."""
    if not url or not is_douyin_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    match = _VIDEO_ID_RE.search(parsed.path)
    return match.group(1) if match else None


def clean_high_quality_text(text: str, max_chars: int = 4000) -> str:
    """Strip internal byted.org URLs, deduplicate repeated ASR lines, and truncate."""
    if not text:
        return ""

    deduped_lines: list[str] = []
    last_non_empty = ""
    blank_run = 0

    for raw_line in text.splitlines():
        had_content = bool(raw_line.strip())
        line = _BYTED_IMAGE_URL_RE.sub("", raw_line).strip()
        if not line:
            if not had_content and deduped_lines and blank_run == 0:
                deduped_lines.append("")
                blank_run += 1
            continue
        blank_run = 0
        if line == last_non_empty:
            continue
        deduped_lines.append(line)
        last_non_empty = line

    result = "\n".join(deduped_lines).strip()
    if max_chars > 0 and len(result) > max_chars:
        result = result[:max_chars].rstrip()
    return result


async def _terminate_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        return
    try:
        await proc.wait()
    except Exception:
        pass


def _parse_cli_json(stdout_text: str) -> dict[str, Any]:
    raw = stdout_text.strip()
    if not raw:
        raise DouyinCliError("douyin-open-cli returned empty output")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for line in reversed(raw.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    raise DouyinCliError("douyin-open-cli returned non-JSON output")


def _extract_error_info(payload: dict[str, Any]) -> tuple[str, str, int | None]:
    err_obj = payload.get("error")
    if isinstance(err_obj, dict):
        code = str(err_obj.get("code") or "").strip()
        message = str(err_obj.get("message") or err_obj.get("msg") or "").strip()
        err_no_raw = err_obj.get("err_no")
        err_no = int(err_no_raw) if isinstance(err_no_raw, int) else None
        return code, message, err_no

    data_obj = payload.get("data")
    if isinstance(data_obj, dict):
        inner = data_obj.get("data") if isinstance(data_obj.get("data"), dict) else data_obj
        err_no_raw = inner.get("err_no") or data_obj.get("err_no")
        err_no = int(err_no_raw) if isinstance(err_no_raw, int) else None
        msg = str(inner.get("description") or inner.get("err_msg") or data_obj.get("message") or "").strip()
        if err_no and err_no != 0:
            return "", msg or f"err_no={err_no}", err_no
    return "", "", None


async def _run_douyin_cli(args: list[str], timeout: float | None = None) -> dict[str, Any]:
    if is_cli_circuit_open():
        raise DouyinCliError(
            get_cli_circuit_reason() or "抖音 CLI 熔断冷却中，已自动切换备用通道。",
            code="CIRCUIT_OPEN",
        )

    cli_bin = resolve_douyin_cli_bin()
    if not cli_bin:
        _record_cli_failure("douyin-open-cli executable not found", auth_error=False)
        raise DouyinCliError("douyin-open-cli executable not found")

    effective_timeout = float(timeout if timeout is not None else settings.douyin_cli_timeout_seconds)
    proc: asyncio.subprocess.Process | None = None

    async with _CLI_SEMAPHORE:
        try:
            proc = await asyncio.create_subprocess_exec(
                cli_bin,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError as exc:
            await _terminate_proc(proc)
            msg = f"douyin-open-cli timed out after {effective_timeout:.0f}s"
            _record_cli_failure(msg, auth_error=False)
            raise DouyinCliError(msg) from exc
        except OSError as exc:
            await _terminate_proc(proc)
            msg = f"Failed to execute douyin-open-cli: {exc}"
            _record_cli_failure(msg, auth_error=False)
            raise DouyinCliError(msg) from exc

    stdout_text = stdout_bytes.decode("utf-8", errors="ignore")
    stderr_text = stderr_bytes.decode("utf-8", errors="ignore").strip()

    payload: dict[str, Any] | None = None
    if stdout_text.strip():
        try:
            payload = _parse_cli_json(stdout_text)
        except DouyinCliError as exc:
            if proc.returncode == 0:
                _record_cli_failure(str(exc), auth_error=False)
                raise

    if payload is not None:
        code, message, err_no = _extract_error_info(payload)
        if code == "INVALID_ARGUMENT" and "unknown command" in message.lower():
            detail = message or stderr_text or f"exit code {proc.returncode}"
            _record_cli_failure(detail, auth_error=False)
            raise DouyinCliError(detail, err_no=err_no, code=code)
        if code in _AUTH_ERROR_CODES:
            msg = "抖音 CLI 登录态已失效，请在终端执行 douyin-open-cli auth login 重新扫码授权。"
            _record_cli_failure(msg, auth_error=True)
            raise DouyinCliAuthError(
                msg,
                err_no=err_no,
                code=code,
            )
        if proc.returncode != 0 or payload.get("ok") is False or code or (err_no is not None and err_no != 0):
            detail = message or stderr_text or f"exit code {proc.returncode}"
            if err_no != 28001007:
                _record_cli_failure(detail, auth_error=False)
            raise DouyinCliError(detail, err_no=err_no, code=code)
        _record_cli_success()
        return payload

    if proc.returncode != 0:
        detail = stderr_text or f"douyin-open-cli exited with code {proc.returncode}"
        _record_cli_failure(detail, auth_error=False)
        raise DouyinCliError(detail)
    _record_cli_failure("douyin-open-cli returned empty output", auth_error=False)
    raise DouyinCliError("douyin-open-cli returned empty output")


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str):
        try:
            return int(float(val.strip()))
        except ValueError:
            return default
    return default


async def fetch_video_text(video_id: str) -> str:
    """Fetch and clean high_quality_text for a Douyin video ID."""
    vid = str(video_id or "").strip()
    if not vid:
        return ""
    try:
        payload = await _run_douyin_cli(["video", "text", "--video-id", vid])
    except DouyinCliAuthError:
        raise
    except DouyinCliError as exc:
        if exc.err_no == 28001007 or "not available" in str(exc).lower():
            logger.debug("Douyin video text unavailable for %s: %s", vid, exc)
        else:
            logger.debug("Douyin video text failed for %s: %s", vid, exc)
        return ""

    data_node = payload.get("data")
    if not isinstance(data_node, dict):
        return ""
    inner = data_node.get("data") if isinstance(data_node.get("data"), dict) else data_node
    raw_text = str(inner.get("high_quality_text") or "").strip()
    return clean_high_quality_text(raw_text)


def _extract_comment_data_node(payload: dict[str, Any]) -> dict[str, Any]:
    data_node = payload.get("data")
    if not isinstance(data_node, dict):
        return {}
    http_responses = data_node.get("http_responses")
    if isinstance(http_responses, list) and http_responses:
        first = http_responses[0]
        if isinstance(first, dict):
            body = first.get("body")
            if isinstance(body, dict) and isinstance(body.get("data"), dict):
                return body["data"]
    if isinstance(data_node.get("data"), dict):
        return data_node["data"]
    return data_node


def _parse_replies(raw_replies: Any) -> list[str]:
    if not isinstance(raw_replies, list):
        return []
    formatted: list[str] = []
    for rep in raw_replies:
        if not isinstance(rep, dict):
            continue
        rep_text = str(rep.get("text") or "").strip()
        if not rep_text:
            continue
        user_obj = rep.get("user") if isinstance(rep.get("user"), dict) else {}
        rep_nick = str(user_obj.get("nickname") or rep.get("nickname") or "").strip()
        label = str(rep.get("label_text") or "").strip()
        if label and rep_nick:
            formatted.append(f"{rep_nick}({label}): {rep_text}")
        elif rep_nick:
            formatted.append(f"{rep_nick}: {rep_text}")
        else:
            formatted.append(rep_text)
    return formatted


async def fetch_video_comments(video_id: str, page_size: int = 10) -> tuple[int, list[DouyinComment]]:
    """Fetch comments for a Douyin video ID sorted by digg_count descending."""
    vid = str(video_id or "").strip()
    if not vid:
        return 0, []
    try:
        payload = await _run_douyin_cli(
            [
                "comment",
                "list",
                "--video-id",
                vid,
                "--page-size",
                str(page_size),
                "--page-token",
                "0",
            ]
        )
    except DouyinCliAuthError:
        raise
    except DouyinCliError as exc:
        logger.debug("Douyin comment list failed for %s: %s", vid, exc)
        return 0, []

    data_node = _extract_comment_data_node(payload)
    total = _safe_int(data_node.get("total"), 0)
    raw_comments = data_node.get("comments")
    if not isinstance(raw_comments, list):
        raw_comments = data_node.get("list")
    if not isinstance(raw_comments, list):
        return total, []

    parsed: list[DouyinComment] = []
    for entry in raw_comments:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        user_obj = entry.get("user") if isinstance(entry.get("user"), dict) else {}
        nickname = str(user_obj.get("nickname") or entry.get("nickname") or "匿名用户").strip()
        parsed.append(
            DouyinComment(
                cid=str(entry.get("cid") or "").strip(),
                text=text,
                digg_count=_safe_int(entry.get("digg_count"), 0),
                nickname=nickname,
                replies=_parse_replies(entry.get("reply_comment")),
            )
        )

    parsed.sort(key=lambda c: c.digg_count, reverse=True)
    return total, parsed


async def search_videos(
    keyword: str,
    publish_time: int = 1,
    sort_type: int = 1,
    count: int = 20,
) -> list[DouyinVideoItem]:
    """Search Douyin videos via douyin-open-cli."""
    kw = (keyword or "").strip()
    if not kw:
        return []
    payload = await _run_douyin_cli(
        [
            "search",
            "video",
            "--keyword",
            kw,
            "--publish-time",
            str(publish_time),
            "--sort-type",
            str(sort_type),
            "--count",
            str(count),
        ]
    )

    data_node = payload.get("data")
    if not isinstance(data_node, dict):
        return []
    inner = data_node.get("data") if isinstance(data_node.get("data"), dict) else data_node
    raw_list = inner.get("video_list")
    if not isinstance(raw_list, list):
        return []

    items: list[DouyinVideoItem] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        item_id = str(entry.get("item_id") or entry.get("aweme_id") or "").strip()
        if not item_id:
            continue
        author_obj = entry.get("author") if isinstance(entry.get("author"), dict) else {}
        stats_obj = entry.get("statistics") if isinstance(entry.get("statistics"), dict) else {}

        title = str(entry.get("title") or entry.get("desc") or "").strip()
        nickname = str(author_obj.get("nickname") or entry.get("nickname") or "未知作者").strip()
        digg_count = _safe_int(
            entry.get("digg_count") if entry.get("digg_count") is not None else stats_obj.get("digg_count"),
            0,
        )
        create_time = _safe_int(entry.get("create_time"), 0)
        duration_ms = _safe_int(
            entry.get("duration_ms") if entry.get("duration_ms") is not None else entry.get("duration"),
            0,
        )
        raw_hq = str(entry.get("high_quality_text") or "").strip()
        cleaned_hq = clean_high_quality_text(raw_hq)
        link = f"https://www.douyin.com/video/{item_id}"

        items.append(
            DouyinVideoItem(
                item_id=item_id,
                title=title or f"抖音视频 {item_id}",
                nickname=nickname,
                digg_count=digg_count,
                create_time=create_time,
                duration_ms=duration_ms,
                link=link,
                high_quality_text=cleaned_hq,
            )
        )
    return items


async def fetch_douyin_video_context(url: str) -> tuple[str, list[DouyinComment]]:
    """Fetch video transcript and top 5 comments for a Douyin URL, degrading safely on auth error."""
    video_id = extract_douyin_video_id(url)
    if not video_id:
        return "", []

    try:
        text_res, comments_res = await asyncio.gather(
            fetch_video_text(video_id),
            fetch_video_comments(video_id, page_size=5),
        )
        _, comments = comments_res
        return text_res, comments[:5]
    except DouyinCliAuthError as exc:
        logger.warning("Douyin CLI auth expired while fetching context for %s: %s", url, exc)
        record_cookie_alert("douyin_cli", "auth_expired", str(exc))
        return "", []
