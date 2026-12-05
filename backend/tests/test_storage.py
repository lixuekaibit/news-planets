from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.models import GDriveFileIndex
from app.services.storage import (
    DRIVE_FOLDER_MIME,
    GoogleDriveStorageBackend,
    LocalStorageBackend,
    MemoryHotCache,
    get_storage,
    normalize_rel_path,
    reset_storage_for_tests,
)


# ---------------------------------------------------------------------------
# normalize_rel_path
# ---------------------------------------------------------------------------


def test_normalize_rel_path_valid_and_legacy(monkeypatch):
    assert normalize_rel_path(None) is None
    assert normalize_rel_path("") is None
    assert normalize_rel_path("   ") is None

    assert normalize_rel_path("youtube/ch/video.mp4") == "youtube/ch/video.mp4"
    assert normalize_rel_path("youtube//ch/./video.mp4") == "youtube/ch/video.mp4"
    assert normalize_rel_path("youtube\\ch\\video.mp4") == "youtube/ch/video.mp4"

    # Legacy hardcoded prefix
    assert (
        normalize_rel_path("/Users/lixuekaibit/workspace/res/youtube/ch/note.md")
        == "youtube/ch/note.md"
    )
    assert normalize_rel_path("/Users/lixuekaibit/workspace/res/") == ""

    # Configured md_archive_dir prefix
    monkeypatch.setattr(settings, "md_archive_dir", "/tmp/custom-archive")
    assert normalize_rel_path("/tmp/custom-archive/xhs/post/1.png") == "xhs/post/1.png"


@pytest.mark.parametrize(
    "bad_path",
    [
        "../secret.txt",
        "a/../../secret.txt",
        "a/\x00b.txt",
        "/etc/passwd",
        "/tmp/other/file.txt",
    ],
)
def test_normalize_rel_path_rejects_unsafe_paths(bad_path):
    with pytest.raises(ValueError):
        normalize_rel_path(bad_path)


# ---------------------------------------------------------------------------
# MemoryHotCache
# ---------------------------------------------------------------------------


def test_memory_hot_cache_lru_eviction_and_clear():
    cache = MemoryHotCache(max_bytes=8)
    assert cache.get("missing") is None

    cache.put("a", b"1234")
    cache.put("b", b"5678")
    assert cache.current_bytes == 8
    assert cache.item_count == 2

    # Access 'a' so 'b' becomes least-recently-used
    assert cache.get("a") == b"1234"

    # Adding 'c' (4B) should evict 'b'
    cache.put("c", b"9012")
    assert cache.get("b") is None
    assert cache.get("a") == b"1234"
    assert cache.get("c") == b"9012"
    assert cache.current_bytes == 8

    # Oversized item (> max_bytes) is ignored
    cache.put("huge", b"0" * 16)
    assert cache.get("huge") is None

    cache.clear()
    assert cache.current_bytes == 0
    assert cache.item_count == 0


# ---------------------------------------------------------------------------
# LocalStorageBackend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_storage_backend_crud_and_range(tmp_path):
    backend = LocalStorageBackend(root_dir=tmp_path)

    meta_md = await backend.write_text("notes/hello.md", "# Hello\nWorld")
    assert meta_md.rel_path == "notes/hello.md"
    assert await backend.exists("notes/hello.md")
    assert await backend.read_text("notes/hello.md") == "# Hello\nWorld"

    payload = b"0123456789ABCDEF"
    meta_bin = await backend.write_bytes("media/clip.mp4", payload, mime_type="video/mp4")
    assert meta_bin.size == len(payload)
    assert await backend.read_bytes("media/clip.mp4") == payload

    stat_meta = await backend.stat("media/clip.mp4")
    assert stat_meta is not None
    assert stat_meta.size == len(payload)

    # iter_range inclusive [start, end]
    chunks = [c async for c in backend.iter_range("media/clip.mp4", 2, 7, chunk_size=2)]
    assert b"".join(chunks) == b"234567"
    assert chunks == [b"23", b"45", b"67"]

    # upload_file with delete_source=False and True
    src_file = tmp_path / "_staging" / "upload.bin"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_bytes(b"staging-data")

    await backend.upload_file(src_file, "media/copied.bin", delete_source=False)
    assert src_file.exists()
    assert await backend.read_bytes("media/copied.bin") == b"staging-data"

    await backend.upload_file(src_file, "media/moved.bin", delete_source=True)
    assert not src_file.exists()
    assert await backend.read_bytes("media/moved.bin") == b"staging-data"

    # list_dir
    entries = await backend.list_dir("media")
    assert [e.rel_path for e in entries] == [
        "media/clip.mp4",
        "media/copied.bin",
        "media/moved.bin",
    ]

    with pytest.raises(ValueError):
        await backend.read_bytes("../outside.txt")

    await backend.close()


# ---------------------------------------------------------------------------
# GoogleDriveStorageBackend (Mocked httpx transport)
# ---------------------------------------------------------------------------


class FakeDriveServer:
    def __init__(self) -> None:
        self.root_id = "root-folder-id"
        self.next_id = 1
        self.files: dict[str, dict[str, Any]] = {
            self.root_id: {
                "id": self.root_id,
                "name": "res",
                "mimeType": DRIVE_FOLDER_MIME,
                "parents": [],
                "content": b"",
            }
        }
        self.sessions: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail_next_put_with_503 = False
        self.force_wrong_size_on_next_upload: int | None = None

    def _alloc_id(self, prefix: str = "file") -> str:
        val = f"{prefix}-{self.next_id}"
        self.next_id += 1
        return val

    def _item_meta(self, item: dict[str, Any]) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "id": item["id"],
            "name": item["name"],
            "mimeType": item["mimeType"],
            "parents": item.get("parents", []),
            "modifiedTime": "2026-12-05T10:00:00Z",
        }
        if item["mimeType"] != DRIVE_FOLDER_MIME:
            reported_size = (
                self.force_wrong_size_on_next_upload
                if self.force_wrong_size_on_next_upload is not None
                else len(item["content"])
            )
            meta["size"] = str(reported_size)
            meta["md5Checksum"] = f"md5-{item['id']}-{reported_size}"
        return meta

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, f"{path}?{request.url.query.decode()}"))

        # List / search files
        if request.method == "GET" and path == "/drive/v3/files":
            q = request.url.params.get("q", "")
            parent_match = re.search(r"'([^']+)' in parents", q)
            name_match = re.search(r"name = '([^']+)'", q)
            folder_only = f"mimeType = '{DRIVE_FOLDER_MIME}'" in q

            matched = []
            for item in self.files.values():
                if item["id"] == self.root_id:
                    continue
                if parent_match and parent_match.group(1) not in item.get("parents", []):
                    continue
                if name_match and item["name"] != name_match.group(1):
                    continue
                if folder_only and item["mimeType"] != DRIVE_FOLDER_MIME:
                    continue
                matched.append(self._item_meta(item))
            return httpx.Response(200, json={"files": matched})

        # Create folder
        if request.method == "POST" and path == "/drive/v3/files":
            body = json.loads(request.content.decode("utf-8"))
            fid = self._alloc_id("dir")
            item = {
                "id": fid,
                "name": body["name"],
                "mimeType": body["mimeType"],
                "parents": body.get("parents", []),
                "content": b"",
            }
            self.files[fid] = item
            return httpx.Response(200, json=self._item_meta(item))

        # Multipart or Resumable Upload (POST create or PATCH overwrite)
        if path.startswith("/upload/drive/v3/files") and request.method in ("POST", "PATCH"):
            upload_type = request.url.params.get("uploadType")
            target_id = None
            if request.method == "PATCH":
                target_id = path.rsplit("/", 1)[-1]
                if target_id not in self.files:
                    return httpx.Response(404, json={"error": {"message": "Not found"}})

            if upload_type == "multipart":
                ct = request.headers.get("Content-Type", "")
                boundary = ct.split("boundary=")[-1]
                parts = request.content.split(f"--{boundary}".encode("utf-8"))
                meta_part = parts[1].split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                data_part = parts[2].split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                meta_json = json.loads(meta_part.decode("utf-8"))

                if target_id:
                    item = self.files[target_id]
                    item["mimeType"] = meta_json.get("mimeType", item["mimeType"])
                    item["content"] = data_part
                else:
                    fid = self._alloc_id("file")
                    item = {
                        "id": fid,
                        "name": meta_json["name"],
                        "mimeType": meta_json.get("mimeType", "application/octet-stream"),
                        "parents": meta_json.get("parents", []),
                        "content": data_part,
                    }
                    self.files[fid] = item
                return httpx.Response(200, json=self._item_meta(item))

            if upload_type == "resumable":
                meta_json = json.loads(request.content.decode("utf-8"))
                total_len = int(request.headers["X-Upload-Content-Length"])
                session_id = self._alloc_id("sess")
                self.sessions[session_id] = {
                    "target_id": target_id,
                    "meta": meta_json,
                    "total_len": total_len,
                    "buffer": bytearray(),
                }
                return httpx.Response(
                    200,
                    headers={"Location": f"https://upload.example.com/session/{session_id}"},
                )

        # Resumable chunk PUT
        if request.method == "PUT" and path.startswith("/session/"):
            if self.fail_next_put_with_503:
                self.fail_next_put_with_503 = False
                return httpx.Response(503, text="Transient error")

            session_id = path.rsplit("/", 1)[-1]
            sess = self.sessions[session_id]
            sess["buffer"].extend(request.content)
            if len(sess["buffer"]) < sess["total_len"]:
                return httpx.Response(308)

            target_id = sess["target_id"]
            meta_json = sess["meta"]
            if target_id:
                item = self.files[target_id]
                item["content"] = bytes(sess["buffer"])
            else:
                fid = self._alloc_id("file")
                item = {
                    "id": fid,
                    "name": meta_json["name"],
                    "mimeType": meta_json.get("mimeType", "application/octet-stream"),
                    "parents": meta_json.get("parents", []),
                    "content": bytes(sess["buffer"]),
                }
                self.files[fid] = item
            return httpx.Response(200, json=self._item_meta(item))

        # File metadata or alt=media download / range stream
        if request.method == "GET" and path.startswith("/drive/v3/files/"):
            fid = path.rsplit("/", 1)[-1]
            if fid not in self.files:
                return httpx.Response(404, json={"error": {"message": "File not found"}})
            item = self.files[fid]
            if request.url.params.get("alt") == "media":
                data = item["content"]
                range_hdr = request.headers.get("Range")
                if range_hdr and range_hdr.startswith("bytes="):
                    start_s, end_s = range_hdr.removeprefix("bytes=").split("-", 1)
                    start = int(start_s)
                    end = min(int(end_s), len(data) - 1)
                    return httpx.Response(
                        206,
                        content=data[start : end + 1],
                        headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
                    )
                return httpx.Response(200, content=data)
            return httpx.Response(200, json=self._item_meta(item))

        return httpx.Response(404, json={"error": {"message": f"Unhandled route {path}"}})


@pytest.fixture()
def gdrive_env(tmp_path):
    db_path = tmp_path / "test_gdrive.db"
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}, future=True
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    token_path = tmp_path / "gdrive_token.json"
    token_path.write_text(
        json.dumps(
            {
                "token": "fake-access-token",
                "refresh_token": "fake-refresh-token",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "fake-client-id",
                "client_secret": "fake-client-secret",
                "scopes": ["https://www.googleapis.com/auth/drive"],
                "expiry": "2099-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    server = FakeDriveServer()
    client = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    backend = GoogleDriveStorageBackend(
        root_folder_id=server.root_id,
        token_path=str(token_path),
        media_cache_mb=16,
        video_head_cache_bytes=1024,
        db_session_factory=session_factory,
        client=client,
        retry_backoff_base=0.0,
        disk_cache_max_bytes=0,
    )
    return backend, server, session_factory, client


@pytest.mark.asyncio
async def test_gdrive_upload_multipart_and_atomic_overwrite(gdrive_env):
    backend, server, _, client = gdrive_env
    try:
        meta1 = await backend.write_text("youtube/chan/summary.md", "v1 content")
        assert meta1.file_id is not None
        assert meta1.size == len(b"v1 content")
        assert any(
            m == "POST" and "uploadType=multipart" in p for m, p in server.requests
        )

        # Overwrite existing file -> must use PATCH on existing file_id
        meta2 = await backend.write_text("youtube/chan/summary.md", "v2 updated content")
        assert meta2.file_id == meta1.file_id
        assert meta2.size == len(b"v2 updated content")
        assert any(
            m == "PATCH"
            and f"/upload/drive/v3/files/{meta1.file_id}" in p
            and "uploadType=multipart" in p
            for m, p in server.requests
        )
        assert await backend.read_text("youtube/chan/summary.md") == "v2 updated content"
    finally:
        await backend.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_gdrive_resumable_upload_over_5mb_with_retry_and_delete(gdrive_env, tmp_path):
    backend, server, _, client = gdrive_env
    try:
        # 9MB > 5MB threshold and > 8MB chunk size -> 2 resumable chunks
        big_data = b"A" * (9 * 1024 * 1024)
        local_video = tmp_path / "big_video.mp4"
        local_video.write_bytes(big_data)

        server.fail_next_put_with_503 = True
        meta = await backend.upload_file(
            local_video, "youtube/chan/big_video.mp4", mime_type="video/mp4", delete_source=True
        )
        assert meta.size == len(big_data)
        assert not local_video.exists()
        assert any("uploadType=resumable" in p for _, p in server.requests)
        put_count = sum(1 for m, p in server.requests if m == "PUT" and "/session/" in p)
        # 2 chunks + 1 retried 503 = 3 PUTs
        assert put_count == 3
    finally:
        await backend.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_gdrive_upload_size_mismatch_preserves_source(gdrive_env, tmp_path):
    backend, server, _, client = gdrive_env
    try:
        src = tmp_path / "important.mp4"
        src.write_bytes(b"1234567890")
        server.force_wrong_size_on_next_upload = 5

        with pytest.raises(RuntimeError, match="size mismatch"):
            await backend.upload_file(src, "youtube/chan/important.mp4", delete_source=True)
        assert src.exists()
    finally:
        await backend.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_gdrive_iter_range_and_head_cache(gdrive_env):
    backend, server, _, client = gdrive_env
    try:
        video_bytes = bytes(i % 256 for i in range(4096))
        await backend.write_bytes("douyin/user/clip.mp4", video_bytes, mime_type="video/mp4")
        server.requests.clear()

        # First head range request (0..511 < 1024 video_head_cache_bytes) -> hits Drive
        chunk1 = b"".join([c async for c in backend.iter_range("douyin/user/clip.mp4", 0, 511)])
        assert chunk1 == video_bytes[:512]
        assert len(server.requests) == 1

        # Second identical head range request -> served from MemoryHotCache (0 HTTP calls)
        chunk2 = b"".join([c async for c in backend.iter_range("douyin/user/clip.mp4", 0, 511)])
        assert chunk2 == video_bytes[:512]
        assert len(server.requests) == 1

        # Non-head range -> hits Drive API with Range header
        chunk3 = b"".join(
            [c async for c in backend.iter_range("douyin/user/clip.mp4", 1024, 2047)]
        )
        assert chunk3 == video_bytes[1024:2048]
        assert len(server.requests) == 2
    finally:
        await backend.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_gdrive_small_image_cached_in_memory(gdrive_env):
    backend, server, _, client = gdrive_env
    try:
        img_bytes = b"\x89PNG\r\n\x1a\n" + b"X" * 256
        await backend.write_bytes("xhs/note/cover.png", img_bytes, mime_type="image/png")
        server.requests.clear()

        assert await backend.read_bytes("xhs/note/cover.png") == img_bytes
        assert len(server.requests) == 1

        # Second read hits MemoryHotCache
        assert await backend.read_bytes("xhs/note/cover.png") == img_bytes
        assert len(server.requests) == 1
    finally:
        await backend.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_gdrive_404_triggers_index_refresh(gdrive_env):
    backend, server, session_factory, client = gdrive_env
    try:
        meta = await backend.write_text("xhs/note/detail.md", "fresh content")
        real_id = meta.file_id
        assert real_id is not None

        # Corrupt cached file_id in memory and SQLite
        backend._path_cache.pop("xhs/note/detail.md", None)
        db = session_factory()
        try:
            row = (
                db.query(GDriveFileIndex)
                .filter(GDriveFileIndex.rel_path == "xhs/note/detail.md")
                .first()
            )
            assert row is not None
            row.file_id = "stale-nonexistent-id"
            db.commit()
        finally:
            db.close()

        # Should hit 404 on stale ID, invalidate, re-resolve real_id, and succeed
        text = await backend.read_text("xhs/note/detail.md")
        assert text == "fresh content"

        db = session_factory()
        try:
            refreshed = (
                db.query(GDriveFileIndex)
                .filter(GDriveFileIndex.rel_path == "xhs/note/detail.md")
                .first()
            )
            assert refreshed is not None
            assert refreshed.file_id == real_id
        finally:
            db.close()
    finally:
        await backend.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_gdrive_sync_index_and_list_dir(gdrive_env):
    backend, server, session_factory, client = gdrive_env
    try:
        # Seed files directly on FakeDriveServer
        server.files["dir-sub"] = {
            "id": "dir-sub",
            "name": "instagram",
            "mimeType": DRIVE_FOLDER_MIME,
            "parents": [server.root_id],
            "content": b"",
        }
        server.files["file-ig"] = {
            "id": "file-ig",
            "name": "post.md",
            "mimeType": "text/markdown",
            "parents": ["dir-sub"],
            "content": b"ig post",
        }

        count = await backend.sync_index()
        assert count == 2

        db = session_factory()
        try:
            paths = {r.rel_path for r in db.query(GDriveFileIndex).all()}
            assert paths == {"instagram", "instagram/post.md"}
        finally:
            db.close()

        listed = await backend.list_dir("instagram")
        assert [item.rel_path for item in listed] == ["instagram/post.md"]
    finally:
        await backend.close()
        await client.aclose()


def test_get_storage_singleton_switching(monkeypatch):
    reset_storage_for_tests()
    monkeypatch.setattr(settings, "storage_backend", "local")
    assert isinstance(get_storage(), LocalStorageBackend)

    reset_storage_for_tests()
    monkeypatch.setattr(settings, "storage_backend", "gdrive")
    assert isinstance(get_storage(), GoogleDriveStorageBackend)
    reset_storage_for_tests()
