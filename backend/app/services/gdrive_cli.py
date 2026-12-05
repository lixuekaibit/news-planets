from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from app.config import settings
from app.database import SessionLocal, init_db
from app.models import GDriveFileIndex
from app.services.storage import DRIVE_SCOPE, GoogleDriveStorageBackend


def _cmd_auth() -> int:
    creds_path = Path(settings.gdrive_credentials_path)
    if not creds_path.is_file():
        print(f"Error: client secret file not found at {creds_path}", file=sys.stderr)
        return 1

    flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), scopes=[DRIVE_SCOPE])
    creds = flow.run_local_server(port=0)

    token_path = Path(settings.gdrive_token_path)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    print(f"Saved Google Drive OAuth token to {token_path}")
    return 0


async def _cmd_sync_index() -> int:
    init_db()
    backend = GoogleDriveStorageBackend()
    try:
        count = await backend.sync_index()
        print(f"Synced {count} entries into gdrive_file_index.")
        return 0
    finally:
        await backend.close()


async def _cmd_upload(local_file: str, rel_path: str, delete_source: bool) -> int:
    init_db()
    backend = GoogleDriveStorageBackend()
    try:
        meta = await backend.upload_file(
            Path(local_file), rel_path, delete_source=delete_source
        )
        print(
            f"Uploaded {meta.rel_path} (file_id={meta.file_id}, size={meta.size}, mime={meta.mime_type})"
        )
        return 0
    finally:
        await backend.close()


async def _cmd_ls(rel_dir: str) -> int:
    init_db()
    backend = GoogleDriveStorageBackend()
    try:
        entries = await backend.list_dir(rel_dir)
        if not entries:
            print("(empty)")
            return 0
        for item in entries:
            kind = "DIR " if item.mime_type == "application/vnd.google-apps.folder" else "FILE"
            print(f"{kind}\t{item.size:>10}\t{item.file_id or '-'}\t{item.rel_path}")
        return 0
    finally:
        await backend.close()


def _cmd_status() -> int:
    creds_path = Path(settings.gdrive_credentials_path)
    token_path = Path(settings.gdrive_token_path)

    print(f"storage_backend: {settings.storage_backend}")
    print(f"gdrive_root_folder_id: {settings.gdrive_root_folder_id or '(auto-discover)'}")
    print(f"gdrive_root_folder_name: {settings.gdrive_root_folder_name}")
    print(f"gdrive_credentials_path: {creds_path} (exists={creds_path.is_file()})")
    print(f"gdrive_token_path: {token_path} (exists={token_path.is_file()})")

    if token_path.is_file():
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), [DRIVE_SCOPE])
            print(
                f"token_valid: {creds.valid}, expired: {creds.expired}, "
                f"has_refresh_token: {bool(creds.refresh_token)}"
            )
        except Exception as exc:
            print(f"token_error: {exc}")

    try:
        init_db()
        db = SessionLocal()
        try:
            total = db.query(GDriveFileIndex).count()
            folders = db.query(GDriveFileIndex).filter(GDriveFileIndex.is_folder.is_(True)).count()
            print(f"indexed_entries: {total} (folders={folders}, files={total - folders})")
        finally:
            db.close()
    except Exception as exc:
        print(f"index_error: {exc}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.services.gdrive_cli",
        description="Google Drive storage backend CLI for News Planets",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="Run OAuth2 flow and save token JSON")
    sub.add_parser("sync-index", help="Walk Drive root folder and rebuild SQLite index")

    upload_p = sub.add_parser("upload", help="Upload a local file to Google Drive")
    upload_p.add_argument("local_file", help="Path to local file")
    upload_p.add_argument("rel_path", help="Destination relative path in Drive root")
    upload_p.add_argument(
        "--delete-source",
        action="store_true",
        help="Delete local_file after verifying remote size",
    )

    ls_p = sub.add_parser("ls", help="List a directory in Google Drive")
    ls_p.add_argument("rel_dir", nargs="?", default="", help="Relative directory path")

    sub.add_parser("status", help="Show Google Drive configuration, token, and index status")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "auth":
        return _cmd_auth()
    if args.command == "sync-index":
        return asyncio.run(_cmd_sync_index())
    if args.command == "upload":
        return asyncio.run(_cmd_upload(args.local_file, args.rel_path, args.delete_source))
    if args.command == "ls":
        return asyncio.run(_cmd_ls(args.rel_dir))
    if args.command == "status":
        return _cmd_status()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
