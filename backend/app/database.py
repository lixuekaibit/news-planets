from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


def _ensure_sqlite_dir(db_url: str) -> None:
    if db_url.startswith("sqlite:///"):
        raw_path = db_url.removeprefix("sqlite:///")
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)


_ensure_sqlite_dir(settings.database_url)

connect_args = (
    {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
)

engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def init_db() -> None:
    import app.models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _migrate_sqlite_columns()


def _migrate_sqlite_columns() -> None:
    if not settings.database_url.startswith("sqlite"):
        return
    with engine.begin() as conn:
        cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(news_items)")).fetchall()
        }
        if "detail_md" not in cols:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN detail_md TEXT DEFAULT '' NOT NULL"))
        if "md_path" not in cols:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN md_path VARCHAR(1024)"))
        if "content_type" not in cols:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN content_type VARCHAR(24) DEFAULT 'article' NOT NULL"))
        if "video_path" not in cols:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN video_path VARCHAR(1024)"))
        if "is_read" not in cols:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN is_read BOOLEAN DEFAULT 0 NOT NULL"))


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
