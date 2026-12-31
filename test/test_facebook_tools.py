from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from parsehub.types import ImageParseResult, ImageRef, VideoParseResult, VideoRef
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from db.base import Base
from db.models.cache import Cache
from scripts.cache_clear import clear_cache_entries
from scripts.check import find_upstream_branding_leaks
from scripts.facebook_live_smoke import format_summary, summarize_result
from services.cache import (
    CacheEntry,
    CacheMedia,
    CacheMediaType,
    CacheParseResult,
    cache_row_key,
    cache_scope_key,
)


def _setup_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cache.db'}")

    async def init() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(init())
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def fake_get_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr("db.get_session", fake_get_session)
    return engine, session_factory


def _seed_row(
    session_factory: async_sessionmaker[AsyncSession],
    key: str,
    url: str,
    media_type: CacheMediaType = CacheMediaType.VIDEO,
) -> None:
    async def run() -> None:
        async with session_factory() as session:
            entry = CacheEntry(
                parse_result=CacheParseResult(title="Cached", content=""),
                media=[CacheMedia(type=media_type, file_id="file-id")],
            )
            session.add(
                Cache(
                    key=key,
                    url=url,
                    entry_json=entry.model_dump(mode="json"),
                    accessed_at=datetime.now(UTC),
                )
            )
            await session.commit()

    asyncio.run(run())


def _count_rows(session_factory: async_sessionmaker[AsyncSession]) -> int:
    from sqlalchemy import func, select

    async def run() -> int:
        async with session_factory() as session:
            return int(await session.scalar(select(func.count()).select_from(Cache)) or 0)

    return asyncio.run(run())


def test_summarize_result_detects_photo_video_and_other() -> None:
    photo_result = ImageParseResult(
        photo=[
            ImageRef(url="https://scontent.fna.fbcdn.net/v/t39/a.jpg"),
            ImageRef(url="https://scontent.fna.fbcdn.net/v/t39/b.jpg"),
        ]
    )
    assert summarize_result(photo_result) == {
        "result_type": "ImageParseResult",
        "kind": "photo",
        "media_counts": {"ImageRef": 2},
    }
    assert "ImageRef=2" in format_summary(summarize_result(photo_result))

    video_result = VideoParseResult(video=VideoRef(url="https://example.invalid/a.mp4"))
    assert summarize_result(video_result)["kind"] == "video"

    mixed = type("MixedResult", (), {"media": [ImageRef(url="https://x/a.jpg"), VideoRef(url="https://x/a.mp4")]})()
    assert summarize_result(mixed)["kind"] == "other"
    empty = type("EmptyResult", (), {"media": None})()
    assert summarize_result(empty)["kind"] == "empty"


def test_clear_cache_entries_all_users_and_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, session_factory = _setup_db(tmp_path, monkeypatch)
    url = "https://www.facebook.com/page/posts/pfbid0Fixture"
    other_url = "https://www.facebook.com/reel/123"
    scope_10 = cache_scope_key(10, url)
    scope_20 = cache_scope_key(20, url)
    legacy_key = hashlib.sha256(scope_10.encode()).hexdigest()
    _seed_row(session_factory, cache_row_key(scope_10), url)
    _seed_row(session_factory, legacy_key, url)
    _seed_row(session_factory, cache_row_key(scope_20), url, media_type=CacheMediaType.PHOTO)
    _seed_row(session_factory, cache_row_key(cache_scope_key(10, other_url)), other_url)
    assert _count_rows(session_factory) == 4

    dry = asyncio.run(clear_cache_entries(url, dry_run=True))
    assert dry["matched"] == 3 and dry["deleted"] == 0
    assert sorted(entry["media_types"] for entry in dry["entries"]) == [["photo"], ["video"], ["video"]]
    assert _count_rows(session_factory) == 4

    cleared = asyncio.run(clear_cache_entries(url))
    assert cleared["matched"] == 3 and cleared["deleted"] == 3
    assert _count_rows(session_factory) == 1
    asyncio.run(engine.dispose())


def test_clear_cache_entries_for_one_user_keeps_other_users(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, session_factory = _setup_db(tmp_path, monkeypatch)
    url = "https://www.facebook.com/page/posts/pfbid0Fixture"
    scope_10 = cache_scope_key(10, url)
    scope_20 = cache_scope_key(20, url)
    legacy_key = hashlib.sha256(scope_10.encode()).hexdigest()
    _seed_row(session_factory, cache_row_key(scope_10), url)
    _seed_row(session_factory, legacy_key, url)
    _seed_row(session_factory, cache_row_key(scope_20), url)
    assert _count_rows(session_factory) == 3

    cleared = asyncio.run(clear_cache_entries(url, user_id=10))
    assert cleared["matched"] == 2 and cleared["deleted"] == 2
    assert _count_rows(session_factory) == 1
    asyncio.run(engine.dispose())


def test_find_upstream_branding_leaks_flags_banned_tokens(tmp_path: Path) -> None:
    (tmp_path / "plugins").mkdir()
    (tmp_path / "i18n").mkdir()
    (tmp_path / "plugins" / "ok.py").write_text("url = 'https://github.com/monet88/parse_hub_bot'\n", encoding="utf-8")
    (tmp_path / "i18n" / "bad.yaml").write_text("help: 'Contact @ParseHubot or MisakaSisters'\n", encoding="utf-8")
    hits = find_upstream_branding_leaks(tmp_path)
    assert len(hits) == 2
    assert all("i18n/bad.yaml:1:" in hit and "monet88/parse_hub_bot" in hit for hit in hits)
