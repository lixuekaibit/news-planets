from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

_PLATFORM_LABELS: dict[str, str] = {
    "douyin": "抖音",
    "douyin_cli": "抖音热点 CLI",
    "x": "X",
    "instagram": "Instagram",
    "xhs": "小红书",
    "bilibili": "B站",
    "wechat": "微信",
    "youtube": "YouTube",
}

_LOCK = threading.Lock()
_MEMORY_ALERTS: dict[str, dict[str, dict[str, str]]] = {}


def _alerts_file_path() -> Path:
    return Path(settings.cookies_dir) / "cookie_alerts.json"


def _store_key() -> str:
    return str(Path(settings.cookies_dir))


def _load_alerts_unlocked() -> dict[str, dict[str, str]]:
    path = _alerts_file_path()
    key = _store_key()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cleaned: dict[str, dict[str, str]] = {}
                for k, v in raw.items():
                    if isinstance(k, str) and isinstance(v, dict):
                        cleaned[k] = {str(fk): str(fv) for fk, fv in v.items()}
                _MEMORY_ALERTS[key] = cleaned
                return dict(cleaned)
        except Exception as exc:
            logger.debug("Failed to read cookie alerts from %s: %s", path, exc)
    return dict(_MEMORY_ALERTS.get(key, {}))


def _save_alerts_unlocked(alerts: dict[str, dict[str, str]]) -> None:
    key = _store_key()
    _MEMORY_ALERTS[key] = dict(alerts)
    path = _alerts_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(alerts, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.debug("Cookie alert store falling back to memory (%s): %s", path, exc)


def record_cookie_alert(
    platform: str,
    reason: str,
    message: str,
    cookie_path: str = "",
    source_name: str = "",
) -> dict[str, str]:
    """Record or update a cookie issue alert for a platform."""
    norm_platform = platform.strip().lower()
    entry: dict[str, str] = {
        "platform": norm_platform,
        "platform_label": _PLATFORM_LABELS.get(norm_platform, norm_platform),
        "reason": reason,
        "message": message,
        "cookie_path": cookie_path,
        "source_name": source_name,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    with _LOCK:
        alerts = _load_alerts_unlocked()
        alerts[norm_platform] = entry
        _save_alerts_unlocked(alerts)
    return dict(entry)


def clear_cookie_alert(platform: str) -> None:
    """Remove any active cookie alert for a platform."""
    norm_platform = platform.strip().lower()
    with _LOCK:
        alerts = _load_alerts_unlocked()
        if norm_platform in alerts:
            del alerts[norm_platform]
            _save_alerts_unlocked(alerts)


def _resolve_alert_cookie_file(cookie_path: str) -> Path | None:
    raw = (cookie_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    scoped = Path(settings.cookies_dir) / candidate.name
    if scoped.is_file():
        return scoped
    return None


def _is_alert_resolved_by_cookie_update(entry: dict[str, str]) -> bool:
    cookie_path = entry.get("cookie_path", "")
    updated_at = entry.get("updated_at", "")
    if not cookie_path or not updated_at:
        return False
    resolved = _resolve_alert_cookie_file(cookie_path)
    if resolved is None:
        return False
    try:
        stat = resolved.stat()
        if stat.st_size <= 0:
            return False
        alert_dt = datetime.fromisoformat(updated_at)
        if alert_dt.tzinfo is None:
            alert_dt = alert_dt.replace(tzinfo=timezone.utc)
        return stat.st_mtime > alert_dt.timestamp()
    except (OSError, ValueError):
        return False


def list_cookie_alerts() -> list[dict[str, str]]:
    """Return all active cookie alerts sorted by platform, auto-clearing stale file alerts."""
    with _LOCK:
        alerts = _load_alerts_unlocked()
        stale_platforms = [
            platform
            for platform, entry in alerts.items()
            if _is_alert_resolved_by_cookie_update(entry)
        ]
        if stale_platforms:
            for platform in stale_platforms:
                del alerts[platform]
            _save_alerts_unlocked(alerts)
    return [dict(alerts[k]) for k in sorted(alerts.keys())]
