from __future__ import annotations

import asyncio
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
import yaml

from app.config import settings
from app.schemas import DataCategoryOut, DataConfigOut, DataContentOut, DataSourceOut

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_MODE_LABELS: dict[str, str] = {
    "daily": "日排名",
    "last30": "月排名",
    "year": "年排名",
}

_REQUEST_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Referer": "https://13.xiebin.best/",
}


class DataTabNotFoundError(KeyError):
    """Raised when a requested data source or category does not exist or is disabled."""


class DataProviderError(RuntimeError):
    """Raised when a data provider fails to fetch or parse upstream data."""


@dataclass(frozen=True)
class DataCategoryConfig:
    id: str
    name: str
    provider: str
    params: dict[str, Any] = field(default_factory=dict)
    archive_pattern: str = ""


@dataclass(frozen=True)
class DataSourceConfig:
    id: str
    name: str
    description: str = ""
    categories: list[DataCategoryConfig] = field(default_factory=list)


DataProviderFn = Callable[[str, dict[str, Any]], Awaitable[str]]

_refresh_locks: dict[tuple[str, str, str], asyncio.Lock] = {}


def _get_tz() -> ZoneInfo | timezone:
    try:
        return ZoneInfo(settings.scheduler_timezone)
    except Exception:
        return timezone.utc


def validate_date_str(date_str: str) -> str:
    """Validate YYYY-MM-DD date string and return it."""
    if not _DATE_RE.fullmatch(date_str):
        raise ValueError(f"Invalid date format: {date_str}")
    datetime.strptime(date_str, "%Y-%m-%d")
    return date_str


def load_data_tabs_config() -> list[DataSourceConfig]:
    """Load and filter enabled data sources and categories from data_tabs.yaml."""
    config_path = Path(settings.data_tabs_config_path)
    if not config_path.is_file():
        return []

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        return []

    sources: list[DataSourceConfig] = []
    for src in raw.get("sources") or []:
        if not isinstance(src, dict) or not src.get("enabled", True):
            continue
        src_id = str(src.get("id") or "").strip()
        src_name = str(src.get("name") or "").strip()
        if not src_id or not src_name:
            continue

        categories: list[DataCategoryConfig] = []
        for cat in src.get("categories") or []:
            if not isinstance(cat, dict) or not cat.get("enabled", True):
                continue
            cat_id = str(cat.get("id") or "").strip()
            cat_name = str(cat.get("name") or "").strip()
            provider = str(cat.get("provider") or "").strip()
            archive_pattern = str(cat.get("archive_pattern") or "").strip()
            if not cat_id or not cat_name or not provider or not archive_pattern:
                continue
            params = cat.get("params") if isinstance(cat.get("params"), dict) else {}
            categories.append(
                DataCategoryConfig(
                    id=cat_id,
                    name=cat_name,
                    provider=provider,
                    params=dict(params),
                    archive_pattern=archive_pattern,
                )
            )

        if not categories:
            continue

        sources.append(
            DataSourceConfig(
                id=src_id,
                name=src_name,
                description=str(src.get("description") or "").strip(),
                categories=categories,
            )
        )
    return sources


def get_data_config() -> DataConfigOut:
    """Return enabled two-tier data board configuration for API responses."""
    sources = load_data_tabs_config()
    return DataConfigOut(
        sources=[
            DataSourceOut(
                id=src.id,
                name=src.name,
                description=src.description,
                categories=[
                    DataCategoryOut(id=cat.id, name=cat.name)
                    for cat in src.categories
                ],
            )
            for src in sources
        ]
    )


def _find_source_and_category(
    source_id: str, category_id: str
) -> tuple[DataSourceConfig, DataCategoryConfig]:
    for src in load_data_tabs_config():
        if src.id == source_id:
            for cat in src.categories:
                if cat.id == category_id:
                    return src, cat
            raise DataTabNotFoundError(
                f"Category '{category_id}' not found under source '{source_id}'"
            )
    raise DataTabNotFoundError(f"Data source '{source_id}' not found")


def resolve_archive_path(archive_pattern: str, target_date: str) -> Path:
    """Resolve archive_pattern against md_archive_dir while preventing path traversal."""
    clean_date = validate_date_str(target_date)
    if not archive_pattern or "\x00" in archive_pattern:
        raise ValueError("Invalid archive pattern")

    rel_str = archive_pattern.replace("{date}", clean_date)
    if "\x00" in rel_str or Path(rel_str).is_absolute():
        raise ValueError("Archive pattern must be a relative path")

    archive_root = Path(settings.md_archive_dir).resolve()
    target = (archive_root / rel_str).resolve()
    target.relative_to(archive_root)
    if target == archive_root:
        raise ValueError("Archive path cannot point to archive root")
    return target


def _build_filename_regex(pattern_name: str) -> re.Pattern[str]:
    parts = pattern_name.split("{date}")
    if len(parts) == 1:
        return re.compile(f"^{re.escape(pattern_name)}$")
    escaped = [re.escape(part) for part in parts]
    return re.compile("^" + r"(?P<date>\d{4}-\d{2}-\d{2})".join(escaped) + "$")


def _format_mtime_iso(file_path: Path) -> str:
    return datetime.fromtimestamp(file_path.stat().st_mtime, tz=_get_tz()).isoformat()


def _find_latest_fallback_file(
    archive_pattern: str, parent_dir: Path, archive_root: Path
) -> tuple[Path, str] | None:
    if not parent_dir.is_dir():
        return None
    filename_regex = _build_filename_regex(Path(archive_pattern).name)
    best_date: str | None = None
    best_path: Path | None = None

    for entry in parent_dir.iterdir():
        if not entry.is_file():
            continue
        match = filename_regex.match(entry.name)
        if not match:
            continue
        candidate_date = match.groupdict().get("date")
        if not candidate_date:
            continue
        try:
            validate_date_str(candidate_date)
            resolved_entry = entry.resolve()
            resolved_entry.relative_to(archive_root)
        except ValueError:
            continue
        if best_date is None or candidate_date > best_date:
            best_date = candidate_date
            best_path = resolved_entry

    if best_path is None or best_date is None:
        return None
    return best_path, best_date


def read_data_content(
    source_id: str, category_id: str, target_date: str
) -> DataContentOut:
    """Read Markdown content for target_date, falling back to latest available date."""
    clean_date = validate_date_str(target_date)
    src, cat = _find_source_and_category(source_id, category_id)
    exact_path = resolve_archive_path(cat.archive_pattern, clean_date)
    archive_root = Path(settings.md_archive_dir).resolve()

    if exact_path.is_file():
        return DataContentOut(
            source_id=src.id,
            source_name=src.name,
            category_id=cat.id,
            category_name=cat.name,
            requested_date=clean_date,
            actual_date=clean_date,
            is_fallback=False,
            exists=True,
            content_md=exact_path.read_text(encoding="utf-8"),
            md_path=str(exact_path),
            updated_at=_format_mtime_iso(exact_path),
        )

    fallback = _find_latest_fallback_file(cat.archive_pattern, exact_path.parent, archive_root)
    if fallback is not None:
        fallback_path, fallback_date = fallback
        return DataContentOut(
            source_id=src.id,
            source_name=src.name,
            category_id=cat.id,
            category_name=cat.name,
            requested_date=clean_date,
            actual_date=fallback_date,
            is_fallback=True,
            exists=True,
            content_md=fallback_path.read_text(encoding="utf-8"),
            md_path=str(fallback_path),
            updated_at=_format_mtime_iso(fallback_path),
        )

    return DataContentOut(
        source_id=src.id,
        source_name=src.name,
        category_id=cat.id,
        category_name=cat.name,
        requested_date=clean_date,
        actual_date=None,
        is_fallback=False,
        exists=False,
        content_md="",
        md_path=None,
        updated_at=None,
    )


def _format_duration(seconds: int | float | None) -> str:
    if not seconds or seconds <= 0:
        return "—"
    hours = int(seconds) // 3600
    minutes = (int(seconds) % 3600) // 60
    if hours > 0:
        return f"{hours}小时{minutes:02d}分"
    return f"{minutes}分钟"


def _format_growth(rate: float | None) -> str:
    if rate is None:
        return "--"
    if rate > 1000:
        return "+1000%+"
    sign = "+" if rate > 0 else ""
    return f"{sign}{rate:.1f}%"


def _format_rank_change(change: int | None) -> str:
    if change is None or change == 0:
        return "-"
    return f"↑{change}" if change > 0 else f"↓{abs(change)}"


def _format_revenue(val: float | int | None) -> str:
    if val is None:
        return "0"
    return (
        f"{val:,.1f}"
        if isinstance(val, float) and not val.is_integer()
        else f"{int(val):,}"
    )


def format_douyu_bear_paw_markdown(
    snapshot: dict[str, Any], target_date: str, mode: str, top_n: int
) -> str:
    """Format Bear-Paw Douyu ranking snapshot JSON into a 9-column GFM Markdown document."""
    season = snapshot.get("season") or {}
    members = season.get("members") or []
    members_sorted = sorted(
        members, key=lambda x: x.get("revenue") or 0, reverse=True
    )[:top_n]

    ranking_date = snapshot.get("rankingDate") or target_date
    last_updated = snapshot.get("lastUpdatedAt") or "未知"
    mode_label = _MODE_LABELS.get(mode, mode)
    exported_at = datetime.now(_get_tz()).strftime("%Y-%m-%d %H:%M:%S")

    md_lines = [
        f"# 熊掌数据 · 个人主播流水排行 · {mode_label}（{ranking_date}）\n",
        f"- **榜单名称**：{snapshot.get('name', '熊掌总览')}",
        f"- **数据更新时间**：`{last_updated}`",
        f"- **导出时间**：{exported_at}",
        f"- **收录条数**：Top {len(members_sorted)}（总收录 {len(members)} 人）\n",
    ]

    if not members_sorted:
        md_lines.append("> 该日期暂无主播流水数据。")
        return "\n".join(md_lines)

    headers = [
        "排名",
        "排名变化",
        "主播 / 公会",
        "流水",
        "环比变化",
        "付费人数",
        "贵宾峰值",
        "开播时长",
        "当日榜一及贡献",
    ]
    md_lines.append("| " + " | ".join(headers) + " |")
    md_lines.append("| " + " | ".join([":---"] * len(headers)) + " |")

    for idx, member in enumerate(members_sorted, start=1):
        name = str(member.get("name") or "未知主播").replace("|", "\\|")
        guild = str(member.get("guildName") or "无公会").replace("|", "\\|")
        anchor_guild = f"**{name}** ({guild})"

        rank_change = _format_rank_change(member.get("dailyRankChange"))
        revenue = _format_revenue(member.get("revenue"))
        growth = _format_growth(member.get("dailyGrowthRate"))
        paying = (
            str(member["payingUserCount"])
            if member.get("payingUserCount") is not None
            else "0"
        )
        vip = (
            f"{member['vipPeak']:,}"
            if member.get("vipPeak") is not None
            else "0"
        )
        duration = _format_duration(member.get("liveDurationSeconds"))

        supporter_name = member.get("topSupporterName")
        if supporter_name:
            gift = _format_revenue(member.get("topSupporterGift"))
            share = member.get("topSupporterShare") or 0
            safe_supporter = str(supporter_name).replace("|", "\\|")
            supporter = f"{safe_supporter} ({gift} / {share:.1f}%)"
        else:
            supporter = "—"

        row = [
            str(idx),
            rank_change,
            anchor_guild,
            revenue,
            growth,
            paying,
            vip,
            duration,
            supporter,
        ]
        md_lines.append("| " + " | ".join(row) + " |")

    return "\n".join(md_lines)


async def fetch_douyu_bear_paw(target_date: str, params: dict[str, Any]) -> str:
    """Fetch Douyu personal anchor ranking from Bear-Paw API and format as Markdown."""
    mode = str(params.get("mode") or "daily")
    top_n = int(params.get("top_n") or 50)
    key = f"guild:bear-paw:{mode}:{target_date}"
    url = "https://13.xiebin.best/api/revenue/live/snapshot"

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(url, params={"key": key}, headers=_REQUEST_HEADERS)
        resp.raise_for_status()
        payload = resp.json()

    if not isinstance(payload, dict) or payload.get("code") != 0 or not payload.get("data"):
        msg = payload.get("message", "未知错误") if isinstance(payload, dict) else "响应格式异常"
        raise DataProviderError(f"上游榜单接口返回异常: {msg}")

    return format_douyu_bear_paw_markdown(payload["data"], target_date, mode, top_n)


DATA_PROVIDERS: dict[str, DataProviderFn] = {
    "douyu_bear_paw": fetch_douyu_bear_paw,
}


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _get_refresh_lock(source_id: str, category_id: str, target_date: str) -> asyncio.Lock:
    key = (source_id, category_id, target_date)
    lock = _refresh_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[key] = lock
    return lock


async def refresh_data_content(
    source_id: str, category_id: str, target_date: str
) -> DataContentOut:
    """Fetch fresh data from configured provider, write atomically, and return content."""
    clean_date = validate_date_str(target_date)
    src, cat = _find_source_and_category(source_id, category_id)
    target_path = resolve_archive_path(cat.archive_pattern, clean_date)

    provider_fn = DATA_PROVIDERS.get(cat.provider)
    if provider_fn is None:
        raise DataProviderError(f"Unknown data provider: {cat.provider}")

    lock = _get_refresh_lock(src.id, cat.id, clean_date)
    async with lock:
        content_md = await provider_fn(clean_date, cat.params)
        _atomic_write_text(target_path, content_md)

    return DataContentOut(
        source_id=src.id,
        source_name=src.name,
        category_id=cat.id,
        category_name=cat.name,
        requested_date=clean_date,
        actual_date=clean_date,
        is_fallback=False,
        exists=True,
        content_md=content_md,
        md_path=str(target_path),
        updated_at=_format_mtime_iso(target_path),
    )
