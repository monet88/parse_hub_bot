from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.cache import Cache


class CacheRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, key: str) -> Cache | None:
        cache = await self._session.scalar(select(Cache).where(Cache.key == key))
        return cache

    async def upsert(self, *, key: str, url: str, entry_json: dict[str, Any], accessed_at: datetime) -> Cache:
        cache = await self.get(key)
        if cache is None:
            try:
                async with self._session.begin_nested():
                    cache = Cache(
                        key=key,
                        url=url,
                        entry_json=entry_json,
                        accessed_at=accessed_at,
                    )
                    self._session.add(cache)
                    await self._session.flush()
                return cache
            except IntegrityError:
                cache = await self.get(key)
                if cache is None:
                    raise

        cache.url = url
        cache.entry_json = entry_json
        cache.accessed_at = accessed_at
        return cache

    @staticmethod
    async def touch(cache: Cache, accessed_at: datetime) -> None:
        cache.accessed_at = accessed_at

    async def remove(self, cache: Cache) -> None:
        await self._session.delete(cache)

    async def remove_by_key(self, key: str) -> None:
        cache = await self.get(key)
        if cache is not None:
            await self.remove(cache)

    async def count(self) -> int:
        count = await self._session.scalar(select(func.count()).select_from(Cache))
        return count or 0

    async def remove_stale(self, stale_before: datetime) -> int:
        stmt = delete(Cache).where(Cache.accessed_at < stale_before)
        result = cast(CursorResult[Any], await self._session.execute(stmt))
        return int(result.rowcount or 0)

    async def remove_oldest(self, limit: int) -> int:
        if limit <= 0:
            return 0
        oldest_keys = select(Cache.key).order_by(Cache.accessed_at, Cache.updated_at, Cache.created_at).limit(limit)
        result = cast(CursorResult[Any], await self._session.execute(delete(Cache).where(Cache.key.in_(oldest_keys))))
        return int(result.rowcount or 0)
