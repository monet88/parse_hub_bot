import asyncio
import hashlib
import time
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from core import bs
from db import get_session
from log import logger
from repo.cache import CacheRepo
from services.instagram_url import is_instagram_user_bucket_url
from utils.redaction import redact_error


def cache_scope_key(user_id: int, canonical_url: str) -> str:
    """Internal per-user cache key; never display or store it as the public URL."""
    return f"{user_id}:{canonical_url}"


# Bump when a parser change alters the media kind, media count, or CacheEntry payload
# contract. Old rows then miss automatically instead of resurfacing stale media after deploy.
CACHE_FORMAT_VERSION = 2


def cache_row_key(scope_key: str) -> str:
    """Hash a scoped cache key under the current parser cache format version."""
    return hashlib.sha256(f"v{CACHE_FORMAT_VERSION}:{scope_key}".encode()).hexdigest()


class TTLCache:
    def __init__(self, ttl: float = 300, cleanup_interval: float = 60, maxsize: int = 0):
        self._ttl = ttl
        self._store: dict[str, tuple[Any, float]] = {}
        self._lock = asyncio.Lock()
        self.logger = logger.bind(name="TTLCache")
        self._cleanup_interval = cleanup_interval
        self._cleanup_task: asyncio.Task | None = None
        self._maxsize = maxsize

    async def get(self, key: str) -> Any | None:
        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self.logger.debug("缓存未命中")
                return None
            value, expire_at = entry
            if time.monotonic() > expire_at:
                self.logger.debug("缓存已过期")
                del self._store[key]
                return None
            self.logger.debug("缓存命中")
            return value

    async def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        async with self._lock:
            effective_ttl = ttl or self._ttl
            self.logger.debug(f"缓存写入: ttl={effective_ttl}s")
            if key in self._store:
                del self._store[key]
            self._store[key] = (value, time.monotonic() + effective_ttl)
            await self._evict_overflow_locked()

    async def _evict_overflow_locked(self) -> None:
        if self._maxsize <= 0:
            return
        overflow = len(self._store) - self._maxsize
        if overflow <= 0:
            return
        for key in list(self._store)[:overflow]:
            del self._store[key]
        self.logger.debug(f"缓存数量超限, 淘汰最旧缓存: {overflow} 条")

    async def pop(self, key: str) -> Any | None:
        async with self._lock:
            entry = self._store.pop(key, None)
            if entry is None:
                self.logger.debug("缓存 pop 未命中")
                return None
            value, expire_at = entry
            if time.monotonic() > expire_at:
                self.logger.debug("缓存 pop 已过期")
                return None
            self.logger.debug("缓存 pop 命中")
            return value

    def start_cleanup(self) -> None:
        """启动后台清理任务（需在事件循环运行后调用）"""
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._periodic_cleanup())
            self.logger.debug(f"后台清理任务已启动, interval={self._cleanup_interval}s")

    async def stop_cleanup(self) -> None:
        """停止后台清理任务"""
        if self._cleanup_task is not None:
            task = self._cleanup_task
            self._cleanup_task = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _periodic_cleanup(self) -> None:
        while True:
            await asyncio.sleep(self._cleanup_interval)
            async with self._lock:
                now = time.monotonic()
                expired_keys = [k for k, (_, exp) in self._store.items() if now > exp]
                for k in expired_keys:
                    del self._store[k]
                if expired_keys:
                    self.logger.debug(f"定时清理过期缓存: {len(expired_keys)} 条")


class CacheMediaType(StrEnum):
    PHOTO = "photo"
    VIDEO = "video"
    ANIMATION = "animation"
    DOCUMENT = "document"
    AUDIO = "audio"


class CacheParseResult(BaseModel):
    title: str = ""
    content: str = ""


class CacheMedia(BaseModel):
    type: CacheMediaType
    file_id: str
    cover_file_id: str | None = None


class CacheEntry(BaseModel):
    parse_result: CacheParseResult
    media: list[CacheMedia] | None = None
    telegraph_url: str | None = None
    rich: bool = False
    direct_url: str | None = None
    direct_url_expires_at: float | None = None
    # 来自 ImageParseResult/MultimediaParseResult 的条目, 允许走富文本幻灯片缓存发送
    rich_media: bool = False


class PersistentCache:
    def __init__(
        self,
        max_entries: int = 30000,
        stale_after: timedelta = timedelta(days=7),
        evict_batch_size: int = 100,
        disable: bool = False,
    ):
        self.logger = logger.bind(name="PersistentCache")
        self._max_entries = max_entries
        self._stale_after = stale_after
        self._evict_batch_size = evict_batch_size
        self._disable = disable

    @staticmethod
    def _make_key(url: str) -> str:
        return cache_row_key(url)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def _is_uncacheable_url(scope_key: str, canonical_url: str | None = None) -> bool:
        candidate = canonical_url if canonical_url is not None else (
            scope_key.split(":", 1)[1] if ":" in scope_key else scope_key
        )
        return is_instagram_user_bucket_url(candidate)

    async def get(self, scope_key: str) -> CacheEntry | None:
        if self._disable or self._is_uncacheable_url(scope_key):
            return None

        key = self._make_key(scope_key)
        async with get_session() as session:
            repo = CacheRepo(session)
            cache = await repo.get(key)
            if cache is None:
                self.logger.debug(f"缓存未命中: key={key[:12]}")
                return None

            try:
                entry: CacheEntry = CacheEntry.model_validate(cache.entry_json)
            except Exception as e:
                self.logger.warning(f"缓存内容无效, 已删除: key={key[:12]}, error={redact_error(e)}")
                await repo.remove(cache)
                return None

            await repo.touch(cache, self._now())
            self.logger.debug(f"缓存命中: key={key[:12]}")
            return entry

    async def set(self, scope_key: str, canonical_url: str, entry: CacheEntry) -> None:
        if self._disable or self._is_uncacheable_url(scope_key, canonical_url):
            return

        key = self._make_key(scope_key)
        now = self._now()
        async with get_session() as session:
            repo = CacheRepo(session)
            await repo.upsert(key=key, url=canonical_url, entry_json=entry.model_dump(mode="json"), accessed_at=now)
            removed = await self._evict_overflow(repo)
            self.logger.debug(f"缓存写入: key={canonical_url}, evicted={removed}")

    async def remove(self, scope_key: str) -> None:
        if self._disable:
            return

        key = self._make_key(scope_key)
        async with get_session() as session:
            await CacheRepo(session).remove_by_key(key)

    async def _evict_overflow(self, repo: CacheRepo) -> int:
        if self._max_entries <= 0:
            return 0

        count = await repo.count()
        if count <= self._max_entries:
            return 0

        removed = await repo.remove_stale(self._now() - self._stale_after)
        count -= removed
        overflow = count - self._max_entries
        if overflow <= 0:
            return removed

        return removed + await repo.remove_oldest(max(overflow, self._evict_batch_size))


parse_cache = TTLCache(ttl=5 * 60, maxsize=1000)  # 解析结果缓存 5 分钟
persistent_cache = PersistentCache(max_entries=bs.cache_max_entries, disable=bs.cache_disabled)
