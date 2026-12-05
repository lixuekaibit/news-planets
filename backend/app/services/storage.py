from __future__ import annotations

import asyncio
import atexit
import json
import mimetypes
import os
import tempfile
import threading
import uuid
import weakref
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import GDriveFileIndex, utcnow

LEGACY_ARCHIVE_PREFIX = "/Users/lixuekaibit/workspace/res"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
DRIVE_FILE_FIELDS = "id,name,mimeType,size,md5Checksum,modifiedTime,parents"

MULTIPART_THRESHOLD = 5 * 1024 * 1024
RESUMABLE_CHUNK_SIZE = 8 * 1024 * 1024
IMAGE_CACHE_MAX_BYTES = 4 * 1024 * 1024


@dataclass(slots=True)
class StoredFileMeta:
    rel_path: str
    size: int
    mime_type: str
    etag: str = ""
    mtime: datetime | None = None
    file_id: str | None = None


@dataclass(slots=True)
class _IndexEntry:
    rel_path: str
    file_id: str
    parent_id: str | None
    is_folder: bool
    mime_type: str
    size: int
    md5: str
    mtime: datetime | None


def normalize_rel_path(path_or_rel: str | Path | None) -> str | None:
    """Normalize a relative archive path and strip known legacy archive prefixes.

    Rejects null bytes, '..' traversal, and absolute paths outside the archive root.
    Returns None for None or empty/whitespace-only inputs.
    """
    if path_or_rel is None:
        return None
    raw = str(path_or_rel).strip()
    if not raw:
        return None
    if "\x00" in raw:
        raise ValueError("Path contains null byte")

    raw = raw.replace("\\", "/")

    prefixes: list[str] = []
    configured_root = settings.md_archive_dir.replace("\\", "/").rstrip("/")
    if configured_root:
        prefixes.append(configured_root)
    if LEGACY_ARCHIVE_PREFIX not in prefixes:
        prefixes.append(LEGACY_ARCHIVE_PREFIX)

    for prefix in prefixes:
        if raw == prefix or raw == f"{prefix}/":
            return ""
        if raw.startswith(f"{prefix}/"):
            raw = raw[len(prefix) + 1 :]
            break

    if raw.startswith("/"):
        raise ValueError(f"Absolute path outside archive root: {path_or_rel}")

    parts: list[str] = []
    for seg in raw.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"Path traversal is not allowed: {path_or_rel}")
        parts.append(seg)

    return "/".join(parts)


def _require_file_rel_path(path_or_rel: str | Path | None) -> str:
    norm = normalize_rel_path(path_or_rel)
    if not norm:
        raise ValueError("A non-empty relative file path is required")
    return norm


def _guess_mime_type(rel_path: str, explicit: str | None = None) -> str:
    if explicit:
        return explicit
    guessed, _ = mimetypes.guess_type(rel_path)
    return guessed or "application/octet-stream"


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _escape_drive_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class MemoryHotCache:
    """Thread/async-safe OrderedDict LRU cache storing small binary blobs in RAM."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._current_bytes = 0
        self_ref = weakref.ref(self)
        atexit.register(lambda: (inst := self_ref()) is not None and inst.clear())

    @property
    def current_bytes(self) -> int:
        with self._lock:
            return self._current_bytes

    @property
    def item_count(self) -> int:
        with self._lock:
            return len(self._cache)

    def get(self, key: str) -> bytes | None:
        with self._lock:
            data = self._cache.get(key)
            if data is None:
                return None
            self._cache.move_to_end(key)
            return data

    def put(self, key: str, data: bytes) -> None:
        size = len(data)
        if self.max_bytes <= 0 or size > self.max_bytes:
            return
        with self._lock:
            old = self._cache.pop(key, None)
            if old is not None:
                self._current_bytes -= len(old)
            while self._current_bytes + size > self.max_bytes and self._cache:
                _, evicted = self._cache.popitem(last=False)
                self._current_bytes -= len(evicted)
            self._cache[key] = data
            self._current_bytes += size

    def delete(self, key: str) -> None:
        with self._lock:
            old = self._cache.pop(key, None)
            if old is not None:
                self._current_bytes -= len(old)

    def invalidate_prefix(self, prefix: str) -> None:
        with self._lock:
            keys = [k for k in self._cache if k.startswith(prefix)]
            for k in keys:
                old = self._cache.pop(k, None)
                if old is not None:
                    self._current_bytes -= len(old)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._current_bytes = 0


class DiskLRUCache:
    """Thread-safe disk-backed LRU cache using file mtime and atomic writes."""

    def __init__(self, cache_dir: Path, max_bytes: int) -> None:
        self.cache_dir = Path(cache_dir).resolve()
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()

    def _resolve(self, rel_path: str) -> Path:
        norm = _require_file_rel_path(rel_path)
        target = (self.cache_dir / norm).resolve()
        if target != self.cache_dir and not target.is_relative_to(self.cache_dir):
            raise ValueError(f"Path escapes disk cache root: {rel_path}")
        return target

    def _evict_if_needed_locked(self, protected: Path | None = None) -> None:
        if self.max_bytes <= 0 or not self.cache_dir.exists():
            return
        entries: list[tuple[int, int, Path]] = []
        total_bytes = 0
        for p in self.cache_dir.rglob("*"):
            if p.name.startswith(".tmp_") or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            entries.append((st.st_mtime_ns, st.st_size, p))

        if total_bytes <= self.max_bytes:
            return

        entries.sort(key=lambda item: (item[0], str(item[2])))
        for _, size, path in entries:
            if total_bytes <= self.max_bytes:
                break
            if protected is not None and path == protected:
                continue
            try:
                path.unlink(missing_ok=True)
                total_bytes -= size
            except OSError:
                continue

    def get_path(self, rel_path: str) -> Path | None:
        if self.max_bytes <= 0:
            return None
        with self._lock:
            target = self._resolve(rel_path)
            if not target.is_file():
                return None
            try:
                os.utime(target, None)
            except OSError:
                pass
            return target

    def put_bytes(self, rel_path: str, data: bytes) -> Path | None:
        size = len(data)
        if self.max_bytes <= 0 or size > self.max_bytes:
            return None
        with self._lock:
            target = self._resolve(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            self._evict_if_needed_locked(protected=target)
            return target

    def put_file(self, rel_path: str, src_path: Path) -> Path | None:
        src = Path(src_path)
        if self.max_bytes <= 0 or not src.is_file():
            return None
        try:
            size = src.stat().st_size
        except OSError:
            return None
        if size > self.max_bytes:
            return None
        with self._lock:
            target = self._resolve(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as dst, src.open("rb") as source_f:
                    while True:
                        chunk = source_f.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                    dst.flush()
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            self._evict_if_needed_locked(protected=target)
            return target

    def delete(self, rel_path: str) -> None:
        with self._lock:
            target = self._resolve(rel_path)
            if target.is_file():
                target.unlink(missing_ok=True)

    def invalidate_prefix(self, prefix: str) -> None:
        norm = normalize_rel_path(prefix)
        if norm is None:
            return
        with self._lock:
            if not self.cache_dir.exists():
                return
            for p in list(self.cache_dir.rglob("*")):
                if not p.is_file():
                    continue
                try:
                    rel = p.relative_to(self.cache_dir).as_posix()
                except ValueError:
                    continue
                if norm == "" or rel == norm or rel.startswith(f"{norm}/") or rel.startswith(norm):
                    p.unlink(missing_ok=True)


class StorageBackend(ABC):
    """Abstract storage backend for archived markdown, images, and videos."""

    @abstractmethod
    async def exists(self, rel_path: str) -> bool:
        ...

    @abstractmethod
    async def stat(self, rel_path: str) -> StoredFileMeta | None:
        ...

    @abstractmethod
    async def read_text(self, rel_path: str) -> str | None:
        ...

    @abstractmethod
    async def read_bytes(self, rel_path: str) -> bytes | None:
        ...

    @abstractmethod
    async def write_text(self, rel_path: str, content: str) -> StoredFileMeta:
        ...

    @abstractmethod
    async def write_bytes(
        self, rel_path: str, data: bytes, mime_type: str | None = None
    ) -> StoredFileMeta:
        ...

    @abstractmethod
    async def upload_file(
        self,
        local_path: Path,
        rel_path: str,
        mime_type: str | None = None,
        delete_source: bool = False,
    ) -> StoredFileMeta:
        ...

    @abstractmethod
    async def list_dir(self, rel_dir: str) -> list[StoredFileMeta]:
        ...

    @abstractmethod
    def iter_range(
        self,
        rel_path: str,
        start: int,
        end: int,
        chunk_size: int = 256 * 1024,
    ) -> AsyncIterator[bytes]:
        ...

    @abstractmethod
    async def close(self) -> None:
        ...


class LocalStorageBackend(StorageBackend):
    """Filesystem storage backend rooted at settings.md_archive_dir."""

    def __init__(self, root_dir: str | Path | None = None) -> None:
        self.root = Path(root_dir or settings.md_archive_dir).resolve()

    def _resolve(self, rel_path: str, *, allow_root: bool = False) -> tuple[str, Path]:
        norm = normalize_rel_path(rel_path)
        if norm is None or (norm == "" and not allow_root):
            raise ValueError("A non-empty relative path is required")
        target = (self.root / norm).resolve() if norm else self.root
        if target != self.root and not target.is_relative_to(self.root):
            raise ValueError(f"Path escapes storage root: {rel_path}")
        return norm, target

    def _stat_sync(self, norm: str, target: Path) -> StoredFileMeta | None:
        if not target.exists():
            return None
        st = target.stat()
        is_dir = target.is_dir()
        mime_type = "inode/directory" if is_dir else _guess_mime_type(norm)
        size = 0 if is_dir else st.st_size
        return StoredFileMeta(
            rel_path=norm,
            size=size,
            mime_type=mime_type,
            etag=f'"{st.st_mtime_ns}-{size}"',
            mtime=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
            file_id=None,
        )

    def _atomic_write_bytes_sync(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _atomic_copy_file_sync(self, src: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as dst, src.open("rb") as source_f:
                while True:
                    chunk = source_f.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    async def exists(self, rel_path: str) -> bool:
        _, target = self._resolve(rel_path)
        return await asyncio.to_thread(target.exists)

    async def stat(self, rel_path: str) -> StoredFileMeta | None:
        norm, target = self._resolve(rel_path)
        return await asyncio.to_thread(self._stat_sync, norm, target)

    async def read_text(self, rel_path: str) -> str | None:
        data = await self.read_bytes(rel_path)
        return data.decode("utf-8") if data is not None else None

    async def read_bytes(self, rel_path: str) -> bytes | None:
        _, target = self._resolve(rel_path)

        def _read() -> bytes | None:
            if not target.is_file():
                return None
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def write_text(self, rel_path: str, content: str) -> StoredFileMeta:
        return await self.write_bytes(
            rel_path, content.encode("utf-8"), mime_type="text/markdown; charset=utf-8"
        )

    async def write_bytes(
        self, rel_path: str, data: bytes, mime_type: str | None = None
    ) -> StoredFileMeta:
        norm, target = self._resolve(rel_path)
        await asyncio.to_thread(self._atomic_write_bytes_sync, target, data)
        meta = await asyncio.to_thread(self._stat_sync, norm, target)
        assert meta is not None
        if mime_type:
            meta.mime_type = mime_type
        return meta

    async def upload_file(
        self,
        local_path: Path,
        rel_path: str,
        mime_type: str | None = None,
        delete_source: bool = False,
    ) -> StoredFileMeta:
        src = Path(local_path)
        if not src.is_file():
            raise FileNotFoundError(f"Local source file not found: {src}")
        norm, target = self._resolve(rel_path)
        local_size = src.stat().st_size
        if src.resolve() != target:
            await asyncio.to_thread(self._atomic_copy_file_sync, src, target)
        meta = await asyncio.to_thread(self._stat_sync, norm, target)
        if meta is None or meta.size != local_size:
            actual = meta.size if meta else -1
            raise RuntimeError(
                f"Local copy size mismatch for {norm}: expected {local_size}, got {actual}"
            )
        if mime_type:
            meta.mime_type = mime_type
        if delete_source and src.resolve() != target:
            await asyncio.to_thread(src.unlink)
        return meta

    async def list_dir(self, rel_dir: str) -> list[StoredFileMeta]:
        norm, target = self._resolve(rel_dir or ".", allow_root=True)

        def _list() -> list[StoredFileMeta]:
            if not target.is_dir():
                return []
            items: list[StoredFileMeta] = []
            for entry in sorted(target.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".tmp_"):
                    continue
                child_rel = f"{norm}/{entry.name}" if norm else entry.name
                meta = self._stat_sync(child_rel, entry)
                if meta is not None:
                    items.append(meta)
            return items

        return await asyncio.to_thread(_list)

    async def iter_range(
        self,
        rel_path: str,
        start: int,
        end: int,
        chunk_size: int = 256 * 1024,
    ) -> AsyncIterator[bytes]:
        if start < 0 or end < start:
            raise ValueError(f"Invalid byte range: {start}-{end}")
        _, target = self._resolve(rel_path)
        if not target.is_file():
            raise FileNotFoundError(rel_path)

        remaining = end - start + 1
        with target.open("rb") as f:
            f.seek(start)
            while remaining > 0:
                to_read = min(chunk_size, remaining)
                chunk = await asyncio.to_thread(f.read, to_read)
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    async def close(self) -> None:
        return None


class GoogleDriveStorageBackend(StorageBackend):
    """Google Drive API v3 storage backend over an async httpx connection pool."""

    def __init__(
        self,
        *,
        root_folder_id: str | None = None,
        root_folder_name: str | None = None,
        credentials_path: str | None = None,
        token_path: str | None = None,
        media_cache_mb: int | None = None,
        video_head_cache_bytes: int | None = None,
        disk_cache_dir: str | Path | None = None,
        disk_cache_max_bytes: int | None = None,
        db_session_factory: Callable[[], Session] | None = None,
        client: httpx.AsyncClient | None = None,
        resumable_chunk_size: int = RESUMABLE_CHUNK_SIZE,
        retry_backoff_base: float = 0.5,
    ) -> None:
        self._root_folder_id = (
            settings.gdrive_root_folder_id if root_folder_id is None else root_folder_id
        ).strip()
        self._root_folder_name = (
            settings.gdrive_root_folder_name if root_folder_name is None else root_folder_name
        ).strip() or "res"
        self._credentials_path = credentials_path or settings.gdrive_credentials_path
        self._token_path = token_path or settings.gdrive_token_path
        cache_mb = settings.gdrive_media_cache_mb if media_cache_mb is None else media_cache_mb
        self._video_head_cache_bytes = (
            settings.gdrive_video_head_cache_bytes
            if video_head_cache_bytes is None
            else video_head_cache_bytes
        )
        self._cache = MemoryHotCache(max_bytes=cache_mb * 1024 * 1024)
        resolved_disk_dir = (
            Path(disk_cache_dir)
            if disk_cache_dir is not None
            else Path(settings.gdrive_disk_cache_dir)
        )
        resolved_disk_max_bytes = (
            settings.gdrive_disk_cache_max_mb * 1024 * 1024
            if disk_cache_max_bytes is None
            else max(0, int(disk_cache_max_bytes))
        )
        self._disk_cache: DiskLRUCache | None = (
            DiskLRUCache(resolved_disk_dir, resolved_disk_max_bytes)
            if resolved_disk_max_bytes > 0
            else None
        )
        self._db_session_factory = db_session_factory or SessionLocal
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=15.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            follow_redirects=True,
        )
        self._resumable_chunk_size = resumable_chunk_size
        self._retry_backoff_base = retry_backoff_base

        self._token_lock = asyncio.Lock()
        self._index_lock = asyncio.Lock()
        self._credentials: Credentials | None = None
        self._path_cache: dict[str, _IndexEntry] = {}

    async def _get_access_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            if self._credentials is None:
                token_file = Path(self._token_path)
                if not token_file.is_file():
                    raise RuntimeError(
                        f"Google Drive token not found at {token_file}. "
                        "Run `python -m app.services.gdrive_cli auth` first."
                    )
                self._credentials = await asyncio.to_thread(
                    Credentials.from_authorized_user_file,
                    str(token_file),
                    [DRIVE_SCOPE],
                )

            creds = self._credentials
            if force_refresh or not creds.valid or creds.expired:
                if not creds.refresh_token:
                    raise RuntimeError(
                        "Google Drive OAuth token expired and has no refresh_token. "
                        "Re-run `python -m app.services.gdrive_cli auth`."
                    )
                await asyncio.to_thread(creds.refresh, GoogleAuthRequest())
                await self._save_token_file(creds)

            if not creds.token:
                raise RuntimeError("Google Drive OAuth credentials produced an empty token")
            return creds.token

    async def _save_token_file(self, creds: Credentials) -> None:
        token_file = Path(self._token_path)
        token_file.parent.mkdir(parents=True, exist_ok=True)
        payload = creds.to_json()

        def _write() -> None:
            fd, tmp_name = tempfile.mkstemp(prefix=".token_", dir=str(token_file.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                    f.flush()
                os.replace(tmp_name, token_file)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

        await asyncio.to_thread(_write)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        auth: bool = True,
    ) -> httpx.Response:
        req_headers = dict(headers or {})
        if auth:
            token = await self._get_access_token()
            req_headers["Authorization"] = f"Bearer {token}"

        resp = await self._client.request(
            method,
            url,
            headers=req_headers,
            params=params,
            json=json_body,
            content=content,
        )
        if auth and resp.status_code == 401:
            token = await self._get_access_token(force_refresh=True)
            req_headers["Authorization"] = f"Bearer {token}"
            resp = await self._client.request(
                method,
                url,
                headers=req_headers,
                params=params,
                json=json_body,
                content=content,
            )
        return resp

    def _entry_to_meta(self, entry: _IndexEntry) -> StoredFileMeta:
        return StoredFileMeta(
            rel_path=entry.rel_path,
            size=entry.size,
            mime_type=entry.mime_type or _guess_mime_type(entry.rel_path),
            etag=entry.md5 or entry.file_id,
            mtime=entry.mtime,
            file_id=entry.file_id,
        )

    def _parse_drive_item(self, rel_path: str, payload: dict[str, Any]) -> _IndexEntry:
        mime_type = str(payload.get("mimeType") or "")
        is_folder = mime_type == DRIVE_FOLDER_MIME
        raw_size = payload.get("size")
        size = 0 if is_folder or raw_size is None else int(raw_size)
        parents = payload.get("parents") or []
        parent_id = str(parents[0]) if parents else None
        return _IndexEntry(
            rel_path=rel_path,
            file_id=str(payload["id"]),
            parent_id=parent_id,
            is_folder=is_folder,
            mime_type=mime_type,
            size=size,
            md5=str(payload.get("md5Checksum") or ""),
            mtime=_parse_iso_datetime(payload.get("modifiedTime")),
        )

    def _db_get_entry(self, rel_path: str) -> _IndexEntry | None:
        db = self._db_session_factory()
        try:
            row = (
                db.query(GDriveFileIndex)
                .filter(GDriveFileIndex.rel_path == rel_path)
                .first()
            )
            if row is None:
                return None
            return _IndexEntry(
                rel_path=row.rel_path,
                file_id=row.file_id,
                parent_id=row.parent_id,
                is_folder=row.is_folder,
                mime_type=row.mime_type,
                size=row.size,
                md5=row.md5,
                mtime=row.mtime,
            )
        finally:
            db.close()

    def _db_upsert_entry(self, entry: _IndexEntry) -> None:
        db = self._db_session_factory()
        try:
            row = (
                db.query(GDriveFileIndex)
                .filter(GDriveFileIndex.rel_path == entry.rel_path)
                .first()
            )
            now = utcnow()
            if row is None:
                row = GDriveFileIndex(
                    rel_path=entry.rel_path,
                    file_id=entry.file_id,
                    parent_id=entry.parent_id,
                    is_folder=entry.is_folder,
                    mime_type=entry.mime_type,
                    size=entry.size,
                    md5=entry.md5,
                    mtime=entry.mtime,
                    updated_at=now,
                )
                db.add(row)
            else:
                row.file_id = entry.file_id
                row.parent_id = entry.parent_id
                row.is_folder = entry.is_folder
                row.mime_type = entry.mime_type
                row.size = entry.size
                row.md5 = entry.md5
                row.mtime = entry.mtime
                row.updated_at = now
            db.commit()
        finally:
            db.close()

    def _db_delete_entry(self, rel_path: str) -> None:
        db = self._db_session_factory()
        try:
            db.query(GDriveFileIndex).filter(GDriveFileIndex.rel_path == rel_path).delete()
            db.commit()
        finally:
            db.close()

    async def _cache_entry(self, entry: _IndexEntry) -> None:
        self._path_cache[entry.rel_path] = entry
        await asyncio.to_thread(self._db_upsert_entry, entry)

    async def _invalidate_entry(self, rel_path: str) -> None:
        self._path_cache.pop(rel_path, None)
        self._cache.delete(f"blob:{rel_path}")
        self._cache.invalidate_prefix(f"head:{rel_path}:")
        if self._disk_cache is not None:
            await asyncio.to_thread(self._disk_cache.delete, rel_path)
        await asyncio.to_thread(self._db_delete_entry, rel_path)

    async def _ensure_root_folder_id(self) -> str:
        if self._root_folder_id:
            return self._root_folder_id

        async with self._index_lock:
            if self._root_folder_id:
                return self._root_folder_id

            escaped = _escape_drive_query(self._root_folder_name)
            q = (
                f"name = '{escaped}' and mimeType = '{DRIVE_FOLDER_MIME}' "
                "and trashed = false"
            )
            resp = await self._request(
                "GET",
                DRIVE_FILES_URL,
                params={"q": q, "fields": "files(id,name)", "pageSize": 10},
            )
            resp.raise_for_status()
            files = resp.json().get("files") or []
            if files:
                self._root_folder_id = str(files[0]["id"])
                return self._root_folder_id

            create_resp = await self._request(
                "POST",
                DRIVE_FILES_URL,
                params={"fields": "id,name"},
                json_body={
                    "name": self._root_folder_name,
                    "mimeType": DRIVE_FOLDER_MIME,
                },
            )
            create_resp.raise_for_status()
            self._root_folder_id = str(create_resp.json()["id"])
            return self._root_folder_id

    async def _find_child(self, parent_id: str, name: str, rel_path: str) -> _IndexEntry | None:
        escaped = _escape_drive_query(name)
        q = f"'{parent_id}' in parents and name = '{escaped}' and trashed = false"
        resp = await self._request(
            "GET",
            DRIVE_FILES_URL,
            params={"q": q, "fields": f"files({DRIVE_FILE_FIELDS})", "pageSize": 10},
        )
        resp.raise_for_status()
        files = resp.json().get("files") or []
        if not files:
            return None
        entry = self._parse_drive_item(rel_path, files[0])
        await self._cache_entry(entry)
        return entry

    async def _resolve_entry_remote(self, rel_path: str) -> _IndexEntry | None:
        parent_id = await self._ensure_root_folder_id()
        parts = rel_path.split("/")
        current_rel = ""
        current_entry: _IndexEntry | None = None

        for seg in parts:
            current_rel = f"{current_rel}/{seg}" if current_rel else seg
            cached = self._path_cache.get(current_rel)
            if cached is None:
                cached = await asyncio.to_thread(self._db_get_entry, current_rel)
                if cached is not None:
                    self._path_cache[current_rel] = cached
            if cached is not None:
                current_entry = cached
                parent_id = cached.file_id
                continue

            found = await self._find_child(parent_id, seg, current_rel)
            if found is None:
                return None
            current_entry = found
            parent_id = found.file_id

        return current_entry

    async def _lookup_entry(
        self, rel_path: str, *, force_remote: bool = False
    ) -> _IndexEntry | None:
        if not force_remote:
            cached = self._path_cache.get(rel_path)
            if cached is not None:
                return cached
            db_entry = await asyncio.to_thread(self._db_get_entry, rel_path)
            if db_entry is not None:
                self._path_cache[rel_path] = db_entry
                return db_entry
        else:
            await self._invalidate_entry(rel_path)

        return await self._resolve_entry_remote(rel_path)

    async def _ensure_parent_folders(self, rel_path: str) -> str:
        parent_id = await self._ensure_root_folder_id()
        parts = rel_path.split("/")[:-1]
        if not parts:
            return parent_id

        current_rel = ""
        for seg in parts:
            current_rel = f"{current_rel}/{seg}" if current_rel else seg
            entry = await self._lookup_entry(current_rel)
            if entry is not None:
                parent_id = entry.file_id
                continue

            async with self._index_lock:
                entry = await self._lookup_entry(current_rel)
                if entry is not None:
                    parent_id = entry.file_id
                    continue
                found = await self._find_child(parent_id, seg, current_rel)
                if found is not None:
                    parent_id = found.file_id
                    continue

                resp = await self._request(
                    "POST",
                    DRIVE_FILES_URL,
                    params={"fields": DRIVE_FILE_FIELDS},
                    json_body={
                        "name": seg,
                        "mimeType": DRIVE_FOLDER_MIME,
                        "parents": [parent_id],
                    },
                )
                resp.raise_for_status()
                created = self._parse_drive_item(current_rel, resp.json())
                await self._cache_entry(created)
                parent_id = created.file_id

        return parent_id

    async def exists(self, rel_path: str) -> bool:
        norm = _require_file_rel_path(rel_path)
        return (await self._lookup_entry(norm)) is not None

    async def stat(self, rel_path: str) -> StoredFileMeta | None:
        norm = _require_file_rel_path(rel_path)
        entry = await self._lookup_entry(norm)
        if entry is None:
            return None
        resp = await self._request(
            "GET",
            f"{DRIVE_FILES_URL}/{entry.file_id}",
            params={"fields": DRIVE_FILE_FIELDS},
        )
        if resp.status_code == 404:
            entry = await self._lookup_entry(norm, force_remote=True)
            if entry is None:
                return None
            resp = await self._request(
                "GET",
                f"{DRIVE_FILES_URL}/{entry.file_id}",
                params={"fields": DRIVE_FILE_FIELDS},
            )
            if resp.status_code == 404:
                return None
        resp.raise_for_status()
        refreshed = self._parse_drive_item(norm, resp.json())
        await self._cache_entry(refreshed)
        return self._entry_to_meta(refreshed)

    async def read_text(self, rel_path: str) -> str | None:
        data = await self.read_bytes(rel_path)
        return data.decode("utf-8") if data is not None else None

    async def read_bytes(self, rel_path: str) -> bytes | None:
        norm = _require_file_rel_path(rel_path)
        blob_key = f"blob:{norm}"
        cached = self._cache.get(blob_key)
        if cached is not None:
            return cached

        if self._disk_cache is not None:
            disk_path = await asyncio.to_thread(self._disk_cache.get_path, norm)
            if disk_path is not None:
                try:
                    data = await asyncio.to_thread(disk_path.read_bytes)
                    if len(data) < IMAGE_CACHE_MAX_BYTES:
                        self._cache.put(blob_key, data)
                    return data
                except FileNotFoundError:
                    pass

        entry = await self._lookup_entry(norm)
        if entry is None:
            return None

        resp = await self._request(
            "GET",
            f"{DRIVE_FILES_URL}/{entry.file_id}",
            params={"alt": "media"},
        )
        if resp.status_code == 404:
            entry = await self._lookup_entry(norm, force_remote=True)
            if entry is None:
                return None
            resp = await self._request(
                "GET",
                f"{DRIVE_FILES_URL}/{entry.file_id}",
                params={"alt": "media"},
            )
            if resp.status_code == 404:
                return None

        resp.raise_for_status()
        data = resp.content
        if len(data) < IMAGE_CACHE_MAX_BYTES:
            self._cache.put(blob_key, data)
        if self._disk_cache is not None and (
            entry.mime_type.startswith("image/") or len(data) < IMAGE_CACHE_MAX_BYTES
        ):
            await asyncio.to_thread(self._disk_cache.put_bytes, norm, data)
        return data

    async def write_text(self, rel_path: str, content: str) -> StoredFileMeta:
        return await self.write_bytes(
            rel_path, content.encode("utf-8"), mime_type="text/markdown; charset=utf-8"
        )

    async def write_bytes(
        self, rel_path: str, data: bytes, mime_type: str | None = None
    ) -> StoredFileMeta:
        norm = _require_file_rel_path(rel_path)
        resolved_mime = _guess_mime_type(norm, mime_type)
        meta = await self._upload_payload(
            rel_path=norm,
            mime_type=resolved_mime,
            total_size=len(data),
            data=data,
            local_path=None,
        )
        if self._disk_cache is not None:
            await asyncio.to_thread(self._disk_cache.put_bytes, norm, data)
        return meta

    async def upload_file(
        self,
        local_path: Path,
        rel_path: str,
        mime_type: str | None = None,
        delete_source: bool = False,
    ) -> StoredFileMeta:
        src = Path(local_path)
        if not src.is_file():
            raise FileNotFoundError(f"Local source file not found: {src}")
        norm = _require_file_rel_path(rel_path)
        resolved_mime = _guess_mime_type(norm, mime_type)
        local_size = src.stat().st_size

        meta = await self._upload_payload(
            rel_path=norm,
            mime_type=resolved_mime,
            total_size=local_size,
            data=None,
            local_path=src,
        )
        if meta.size != local_size:
            raise RuntimeError(
                f"Remote size mismatch for {norm}: expected {local_size}, got {meta.size}"
            )
        if self._disk_cache is not None:
            await asyncio.to_thread(self._disk_cache.put_file, norm, src)
        if delete_source:
            await asyncio.to_thread(src.unlink)
        return meta

    async def _upload_payload(
        self,
        *,
        rel_path: str,
        mime_type: str,
        total_size: int,
        data: bytes | None,
        local_path: Path | None,
    ) -> StoredFileMeta:
        existing = await self._lookup_entry(rel_path)
        target_file_id = existing.file_id if (existing and not existing.is_folder) else None

        if target_file_id is not None:
            try:
                payload = await self._perform_upload(
                    rel_path=rel_path,
                    mime_type=mime_type,
                    total_size=total_size,
                    data=data,
                    local_path=local_path,
                    existing_file_id=target_file_id,
                    parent_id=None,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                refreshed = await self._lookup_entry(rel_path, force_remote=True)
                if refreshed is not None and not refreshed.is_folder:
                    payload = await self._perform_upload(
                        rel_path=rel_path,
                        mime_type=mime_type,
                        total_size=total_size,
                        data=data,
                        local_path=local_path,
                        existing_file_id=refreshed.file_id,
                        parent_id=None,
                    )
                else:
                    parent_id = await self._ensure_parent_folders(rel_path)
                    payload = await self._perform_upload(
                        rel_path=rel_path,
                        mime_type=mime_type,
                        total_size=total_size,
                        data=data,
                        local_path=local_path,
                        existing_file_id=None,
                        parent_id=parent_id,
                    )
        else:
            parent_id = await self._ensure_parent_folders(rel_path)
            payload = await self._perform_upload(
                rel_path=rel_path,
                mime_type=mime_type,
                total_size=total_size,
                data=data,
                local_path=local_path,
                existing_file_id=None,
                parent_id=parent_id,
            )

        entry = self._parse_drive_item(rel_path, payload)
        await self._cache_entry(entry)
        self._cache.delete(f"blob:{rel_path}")
        self._cache.invalidate_prefix(f"head:{rel_path}:")
        return self._entry_to_meta(entry)

    async def _perform_upload(
        self,
        *,
        rel_path: str,
        mime_type: str,
        total_size: int,
        data: bytes | None,
        local_path: Path | None,
        existing_file_id: str | None,
        parent_id: str | None,
    ) -> dict[str, Any]:
        if total_size <= MULTIPART_THRESHOLD:
            raw = data if data is not None else await asyncio.to_thread(local_path.read_bytes)  # type: ignore[union-attr]
            return await self._multipart_upload(
                rel_path=rel_path,
                mime_type=mime_type,
                data=raw,
                existing_file_id=existing_file_id,
                parent_id=parent_id,
            )
        return await self._resumable_upload(
            rel_path=rel_path,
            mime_type=mime_type,
            total_size=total_size,
            data=data,
            local_path=local_path,
            existing_file_id=existing_file_id,
            parent_id=parent_id,
        )

    async def _multipart_upload(
        self,
        *,
        rel_path: str,
        mime_type: str,
        data: bytes,
        existing_file_id: str | None,
        parent_id: str | None,
    ) -> dict[str, Any]:
        boundary = uuid.uuid4().hex
        if existing_file_id:
            method = "PATCH"
            url = f"{DRIVE_UPLOAD_URL}/{existing_file_id}"
            metadata: dict[str, Any] = {"mimeType": mime_type}
        else:
            method = "POST"
            url = DRIVE_UPLOAD_URL
            metadata = {
                "name": rel_path.rsplit("/", 1)[-1],
                "mimeType": mime_type,
                "parents": [parent_id] if parent_id else [],
            }

        body = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\n"
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")

        resp = await self._request(
            method,
            url,
            params={"uploadType": "multipart", "fields": DRIVE_FILE_FIELDS},
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            content=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def _resumable_upload(
        self,
        *,
        rel_path: str,
        mime_type: str,
        total_size: int,
        data: bytes | None,
        local_path: Path | None,
        existing_file_id: str | None,
        parent_id: str | None,
    ) -> dict[str, Any]:
        if existing_file_id:
            method = "PATCH"
            url = f"{DRIVE_UPLOAD_URL}/{existing_file_id}"
            metadata: dict[str, Any] = {"mimeType": mime_type}
        else:
            method = "POST"
            url = DRIVE_UPLOAD_URL
            metadata = {
                "name": rel_path.rsplit("/", 1)[-1],
                "mimeType": mime_type,
                "parents": [parent_id] if parent_id else [],
            }

        init_resp = await self._request(
            method,
            url,
            params={"uploadType": "resumable", "fields": DRIVE_FILE_FIELDS},
            headers={
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(total_size),
            },
            json_body=metadata,
        )
        init_resp.raise_for_status()
        upload_uri = init_resp.headers.get("Location") or init_resp.headers.get("location")
        if not upload_uri:
            raise RuntimeError("Google Drive resumable upload did not return a Location header")

        chunk_size = self._resumable_chunk_size
        offset = 0
        file_obj = local_path.open("rb") if local_path is not None else None
        try:
            while offset < total_size:
                end_exclusive = min(offset + chunk_size, total_size)
                if file_obj is not None:
                    chunk = await asyncio.to_thread(file_obj.read, end_exclusive - offset)
                else:
                    assert data is not None
                    chunk = data[offset:end_exclusive]

                chunk_len = len(chunk)
                range_end = offset + chunk_len - 1
                chunk_headers = {
                    "Content-Length": str(chunk_len),
                    "Content-Range": f"bytes {offset}-{range_end}/{total_size}",
                    "Content-Type": mime_type,
                }

                resp = await self._put_chunk_with_retry(upload_uri, chunk_headers, chunk)
                if resp.status_code in (200, 201):
                    return resp.json()
                if resp.status_code == 308:
                    offset += chunk_len
                    continue
                resp.raise_for_status()
        finally:
            if file_obj is not None:
                file_obj.close()

        raise RuntimeError(f"Resumable upload ended without completion metadata for {rel_path}")

    async def _put_chunk_with_retry(
        self,
        upload_uri: str,
        headers: dict[str, str],
        chunk: bytes,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._request(
                    "PUT",
                    upload_uri,
                    headers=headers,
                    content=chunk,
                    auth=False,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    if attempt < 2:
                        await asyncio.sleep(self._retry_backoff_base * (2**attempt))
                        continue
                    resp.raise_for_status()
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(self._retry_backoff_base * (2**attempt))
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Chunk upload failed after retries")

    async def list_dir(self, rel_dir: str) -> list[StoredFileMeta]:
        norm = normalize_rel_path(rel_dir)
        if norm is None:
            norm = ""

        if norm == "":
            folder_id = await self._ensure_root_folder_id()
        else:
            entry = await self._lookup_entry(norm)
            if entry is None or not entry.is_folder:
                return []
            folder_id = entry.file_id

        items: list[StoredFileMeta] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": f"nextPageToken,files({DRIVE_FILE_FIELDS})",
                "pageSize": 200,
                "orderBy": "folder,name",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = await self._request("GET", DRIVE_FILES_URL, params=params)
            if resp.status_code == 404 and norm != "":
                refreshed = await self._lookup_entry(norm, force_remote=True)
                if refreshed is None or not refreshed.is_folder:
                    return []
                folder_id = refreshed.file_id
                params["q"] = f"'{folder_id}' in parents and trashed = false"
                resp = await self._request("GET", DRIVE_FILES_URL, params=params)
            resp.raise_for_status()
            body = resp.json()
            for raw_item in body.get("files") or []:
                name = str(raw_item["name"])
                child_rel = f"{norm}/{name}" if norm else name
                entry = self._parse_drive_item(child_rel, raw_item)
                await self._cache_entry(entry)
                items.append(self._entry_to_meta(entry))
            page_token = body.get("nextPageToken")
            if not page_token:
                break

        return items

    async def iter_range(
        self,
        rel_path: str,
        start: int,
        end: int,
        chunk_size: int = 256 * 1024,
    ) -> AsyncIterator[bytes]:
        if start < 0 or end < start:
            raise ValueError(f"Invalid byte range: {start}-{end}")
        norm = _require_file_rel_path(rel_path)

        blob_cached = self._cache.get(f"blob:{norm}")
        if blob_cached is not None:
            sliced = blob_cached[start : end + 1]
            for pos in range(0, len(sliced), chunk_size):
                yield sliced[pos : pos + chunk_size]
            return

        if self._disk_cache is not None:
            disk_path = await asyncio.to_thread(self._disk_cache.get_path, norm)
            if disk_path is not None:
                try:
                    with disk_path.open("rb") as f:
                        f.seek(start)
                        remaining = end - start + 1
                        while remaining > 0:
                            to_read = min(chunk_size, remaining)
                            chunk = await asyncio.to_thread(f.read, to_read)
                            if not chunk:
                                break
                            remaining -= len(chunk)
                            yield chunk
                    return
                except FileNotFoundError:
                    pass

        range_len = end - start + 1
        is_head_cacheable = start == 0 and end < self._video_head_cache_bytes
        head_key = f"head:{norm}:{start}:{end}"
        if is_head_cacheable or range_len < IMAGE_CACHE_MAX_BYTES:
            range_cached = self._cache.get(head_key)
            if range_cached is not None:
                for pos in range(0, len(range_cached), chunk_size):
                    yield range_cached[pos : pos + chunk_size]
                return

        entry = await self._lookup_entry(norm)
        if entry is None:
            raise FileNotFoundError(norm)

        should_cache_image = (
            entry.mime_type.startswith("image/") and range_len < IMAGE_CACHE_MAX_BYTES
        )
        should_cache = is_head_cacheable or should_cache_image
        buffer = bytearray() if should_cache else None

        file_id = entry.file_id
        for attempt in range(2):
            token = await self._get_access_token(force_refresh=(attempt > 0 and False))
            headers = {
                "Authorization": f"Bearer {token}",
                "Range": f"bytes={start}-{end}",
            }
            async with self._client.stream(
                "GET",
                f"{DRIVE_FILES_URL}/{file_id}",
                params={"alt": "media"},
                headers=headers,
            ) as resp:
                if resp.status_code == 401 and attempt == 0:
                    await self._get_access_token(force_refresh=True)
                    continue
                if resp.status_code == 404 and attempt == 0:
                    refreshed = await self._lookup_entry(norm, force_remote=True)
                    if refreshed is None:
                        raise FileNotFoundError(norm)
                    file_id = refreshed.file_id
                    continue
                if resp.status_code == 404:
                    raise FileNotFoundError(norm)
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                    if chunk:
                        if buffer is not None:
                            buffer.extend(chunk)
                        yield chunk
                if buffer is not None:
                    raw_bytes = bytes(buffer)
                    self._cache.put(head_key, raw_bytes)
                    if (
                        self._disk_cache is not None
                        and entry.mime_type.startswith("image/")
                        and start == 0
                        and end == entry.size - 1
                        and range_len < IMAGE_CACHE_MAX_BYTES
                    ):
                        await asyncio.to_thread(self._disk_cache.put_bytes, norm, raw_bytes)
                return

    async def sync_index(self) -> int:
        """Recursively walk the Google Drive root folder and populate GDriveFileIndex."""
        root_id = await self._ensure_root_folder_id()
        queue: list[tuple[str, str]] = [(root_id, "")]
        discovered: list[_IndexEntry] = []

        while queue:
            folder_id, prefix = queue.pop(0)
            page_token: str | None = None
            while True:
                params: dict[str, Any] = {
                    "q": f"'{folder_id}' in parents and trashed = false",
                    "fields": f"nextPageToken,files({DRIVE_FILE_FIELDS})",
                    "pageSize": 500,
                }
                if page_token:
                    params["pageToken"] = page_token
                resp = await self._request("GET", DRIVE_FILES_URL, params=params)
                resp.raise_for_status()
                body = resp.json()
                for raw_item in body.get("files") or []:
                    name = str(raw_item["name"])
                    rel_path = f"{prefix}/{name}" if prefix else name
                    entry = self._parse_drive_item(rel_path, raw_item)
                    discovered.append(entry)
                    if entry.is_folder:
                        queue.append((entry.file_id, rel_path))
                page_token = body.get("nextPageToken")
                if not page_token:
                    break

        def _replace_index() -> None:
            db = self._db_session_factory()
            try:
                db.query(GDriveFileIndex).delete()
                now = utcnow()
                for entry in discovered:
                    db.add(
                        GDriveFileIndex(
                            rel_path=entry.rel_path,
                            file_id=entry.file_id,
                            parent_id=entry.parent_id,
                            is_folder=entry.is_folder,
                            mime_type=entry.mime_type,
                            size=entry.size,
                            md5=entry.md5,
                            mtime=entry.mtime,
                            updated_at=now,
                        )
                    )
                db.commit()
            finally:
                db.close()

        await asyncio.to_thread(_replace_index)
        self._path_cache = {entry.rel_path: entry for entry in discovered}
        return len(discovered)

    async def close(self) -> None:
        self._cache.clear()
        if self._owns_client:
            await self._client.aclose()


_storage_instance: StorageBackend | None = None


def get_storage() -> StorageBackend:
    """Return the configured StorageBackend singleton ('local' or 'gdrive')."""
    global _storage_instance
    if _storage_instance is None:
        backend = settings.storage_backend.strip().lower()
        if backend == "gdrive":
            _storage_instance = GoogleDriveStorageBackend()
        else:
            _storage_instance = LocalStorageBackend()
    return _storage_instance


def reset_storage_for_tests() -> None:
    """Reset the module-level storage singleton (for tests)."""
    global _storage_instance
    if isinstance(_storage_instance, GoogleDriveStorageBackend):
        _storage_instance._cache.clear()
    _storage_instance = None
