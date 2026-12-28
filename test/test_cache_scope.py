import asyncio
import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.parse.context import ParseOptions
from repo.settings import ParseMode
from services import CacheEntry, CacheParseResult, ParsePipeline, cache_scope_key
from services.cache import PersistentCache, TTLCache, cache_row_key
from services.facebook_video import FacebookVideoParseResult
from services.pipeline import _inflight


@pytest.fixture(autouse=True)
def _reset_inflight() -> Any:
    _inflight.clear()
    yield
    _inflight.clear()


class FakeSession:
    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class FakeRepo:
    rows: dict[str, SimpleNamespace] = {}

    def __init__(self, session: Any = None) -> None:
        pass

    async def get(self, key: str) -> SimpleNamespace | None:
        return self.rows.get(key)

    async def upsert(self, *, key: str, url: str, entry_json: dict[str, Any], accessed_at: datetime) -> SimpleNamespace:
        row = SimpleNamespace(key=key, url=url, entry_json=entry_json, accessed_at=accessed_at)
        self.rows[key] = row
        return row

    async def touch(self, cache: SimpleNamespace, accessed_at: datetime) -> None:
        cache.accessed_at = accessed_at

    async def remove(self, cache: SimpleNamespace) -> None:
        self.rows.pop(cache.key, None)

    async def remove_by_key(self, key: str) -> None:
        self.rows.pop(key, None)

    async def count(self) -> int:
        return len(self.rows)

    async def remove_stale(self, stale_before: datetime) -> int:
        return 0

    async def remove_oldest(self, limit: int) -> int:
        return 0


def setup_persistent_cache(monkeypatch: pytest.MonkeyPatch) -> PersistentCache:
    FakeRepo.rows = {}
    monkeypatch.setattr("services.cache.get_session", lambda: FakeSession())
    monkeypatch.setattr("services.cache.CacheRepo", FakeRepo)
    return PersistentCache(max_entries=0)


def test_cache_scope_key_distinguishes_users_for_same_url() -> None:
    url = "https://www.facebook.com/reel/123"
    assert cache_scope_key(10, url) != cache_scope_key(20, url)
    assert cache_scope_key(10, url) == cache_scope_key(10, url)
    assert cache_scope_key(10, url) != url


def test_persistent_cache_hashes_scope_key_and_stores_unscoped_url(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = setup_persistent_cache(monkeypatch)
    url = "https://www.facebook.com/reel/123"
    scope_u1 = cache_scope_key(10, url)
    scope_u2 = cache_scope_key(20, url)
    entry = CacheEntry(parse_result=CacheParseResult(title="T", content="C"))

    asyncio.run(cache.set(scope_u1, url, entry))
    asyncio.run(cache.set(scope_u2, url, entry))

    key_u1 = cache_row_key(scope_u1)
    key_u2 = cache_row_key(scope_u2)
    assert set(FakeRepo.rows) == {key_u1, key_u2}
    assert FakeRepo.rows[key_u1].url == url
    assert FakeRepo.rows[key_u2].url == url
    assert "10:" not in FakeRepo.rows[key_u1].url
    assert "20:" not in FakeRepo.rows[key_u2].url

    assert asyncio.run(cache.get(scope_u1)) == entry
    assert asyncio.run(cache.get(scope_u2)) == entry
    assert asyncio.run(cache.get(url)) is None

    asyncio.run(cache.remove(scope_u1))
    assert asyncio.run(cache.get(scope_u1)) is None
    assert asyncio.run(cache.get(scope_u2)) == entry
    assert key_u2 in FakeRepo.rows
    assert key_u1 not in FakeRepo.rows


def test_unversioned_scoped_cache_row_never_matches_versioned_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = setup_persistent_cache(monkeypatch)
    url = "https://www.facebook.com/reel/123"
    scope = cache_scope_key(10, url)
    entry = CacheEntry(parse_result=CacheParseResult(title="Old video", content="row"))
    legacy_key = hashlib.sha256(scope.encode()).hexdigest()
    FakeRepo.rows[legacy_key] = SimpleNamespace(
        key=legacy_key,
        url=url,
        entry_json=entry.model_dump(mode="json"),
        accessed_at=datetime.now(UTC),
    )
    assert cache_row_key(scope) != legacy_key
    assert asyncio.run(cache.get(scope)) is None


def test_legacy_unscoped_cache_row_never_matches_versioned_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = setup_persistent_cache(monkeypatch)
    url = "https://www.facebook.com/watch/?v=123"
    entry = CacheEntry(parse_result=CacheParseResult(title="Old", content="row"))
    legacy_key = hashlib.sha256(url.encode()).hexdigest()
    FakeRepo.rows[legacy_key] = SimpleNamespace(
        key=legacy_key,
        url=url,
        entry_json=entry.model_dump(mode="json"),
        accessed_at=datetime.now(UTC),
    )
    assert asyncio.run(cache.get(cache_scope_key(10, url))) is None
    assert asyncio.run(cache.get(url)) is None


def test_only_preview_message_mode_enables_singleflight() -> None:
    assert ParseOptions.from_mode(ParseMode.PREVIEW, bypass_cache=False).singleflight is True
    assert ParseOptions.from_mode(ParseMode.PREVIEW, bypass_cache=True).singleflight is False
    assert ParseOptions.from_mode(ParseMode.RAW, bypass_cache=False).singleflight is False
    assert ParseOptions.from_mode(ParseMode.ZIP, bypass_cache=False).singleflight is False


class RecordingReporter:
    def __init__(self) -> None:
        self.reports: list[str] = []

    async def report(self, text: str) -> None:
        self.reports.append(text)

    async def report_error(self, stage: str, error: Exception) -> None:
        pass

    async def dismiss(self) -> None:
        pass


def test_pipeline_uses_explicit_inflight_scope_key(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_execute(self: ParsePipeline) -> Any:
        if self._inflight_key == "scope-2":
            return "result-2"
        started.set()
        await release.wait()
        return "result-1"

    monkeypatch.setattr(ParsePipeline, "_execute", fake_execute)

    async def scenario() -> None:
        reporter = RecordingReporter()
        raw_url = "https://www.facebook.com/watch/?v=1"
        p1 = ParsePipeline(
            raw_url, raw_url, reporter, singleflight=True, inflight_key="scope-1", t=lambda s: s  # type: ignore[arg-type]
        )
        p2 = ParsePipeline(
            raw_url, raw_url, reporter, singleflight=True, inflight_key="scope-2", t=lambda s: s  # type: ignore[arg-type]
        )
        p3 = ParsePipeline(
            raw_url, raw_url, reporter, singleflight=True, inflight_key="scope-1", t=lambda s: s  # type: ignore[arg-type]
        )
        task1 = asyncio.create_task(p1.run())
        await started.wait()
        assert set(_inflight) == {"scope-1"}
        assert raw_url not in _inflight

        result2 = await p2.run()
        p2.finish()
        assert result2 == "result-2"
        assert p2.waited is False
        assert set(_inflight) == {"scope-1"}

        task3 = asyncio.create_task(p3.run())
        await asyncio.sleep(0)
        task3_waited = p3.waited
        assert task3_waited is True
        assert set(_inflight) == {"scope-1"}

        release.set()
        assert await task1 == "result-1"
        p1.finish()
        assert await task3 is None
        assert p3.waited is True
        p3.finish()
        assert _inflight == {}

    asyncio.run(scenario())


def test_pipeline_without_singleflight_does_not_register_inflight(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute(self: ParsePipeline) -> Any:
        return "ok"

    monkeypatch.setattr(ParsePipeline, "_execute", fake_execute)

    async def scenario() -> None:
        reporter = RecordingReporter()
        p = ParsePipeline(
            "raw",
            "raw",
            reporter,
            singleflight=False,
            inflight_key="scope-1",
            t=lambda s: s,  # type: ignore[arg-type]
        )
        assert await p.run() == "ok"
        assert _inflight == {}
        p.finish()

    asyncio.run(scenario())


def test_inline_handlers_isolate_cache_per_user_and_reuse_fb_cookie_within_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.parse.inline import call_inline_parse, inline_result_download
    from repo.settings import SettingsConfig

    canonical = "https://www.facebook.com/reel/123"
    pcache = setup_persistent_cache(monkeypatch)
    ttl_cache = TTLCache(ttl=300)
    parse_calls: list[str] = []
    seen_pipelines: list[dict[str, Any]] = []

    class FakeSession:
        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    class FakeUserService:
        def __init__(self, session: object) -> None:
            pass

        async def get_lang(self, user_id: int) -> str:
            return "zh-hans"

    class FakeSettingsService:
        def __init__(self, session: object) -> None:
            pass

        async def get_config_by_user(self, user_id: int) -> SettingsConfig:
            return SettingsConfig()

    class FakeSvc:
        def looks_like_facebook(self, text: str | None) -> bool:
            return True

        def is_facebook(self, text: str | None) -> bool:
            return True

        async def get_raw_url(self, text: str) -> str:
            return canonical

        async def parse(self, text: str) -> FacebookVideoParseResult:
            parse_calls.append(text)
            cookie = f"c_user=1; xs=cookie_{len(parse_calls)}"
            return FacebookVideoParseResult(url=canonical, title="T", selected_cookie=cookie)

    class FakePipeline:
        def __init__(self, url: str, raw_url: str, reporter: Any, **kwargs: Any) -> None:
            seen_pipelines.append({"url": url, "raw_url": raw_url, **kwargs})

        def __enter__(self) -> "FakePipeline":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> None:
            return None

    async def noop_answer(*args: Any, **kwargs: Any) -> None:
        pass

    async def fake_build_inline(*args: Any, **kwargs: Any) -> list[object]:
        return []

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10, 20], admin_ids=[]))
    monkeypatch.setattr("plugins.parse.inline.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.inline.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.inline.SettingsService", FakeSettingsService)
    monkeypatch.setattr("plugins.parse.inline.ParseService", FakeSvc)
    monkeypatch.setattr("plugins.parse.inline.persistent_cache", pcache)
    monkeypatch.setattr("plugins.parse.inline.parse_cache", ttl_cache)
    monkeypatch.setattr("plugins.parse.inline.build_inline_results", fake_build_inline)
    monkeypatch.setattr("plugins.parse.inline.ParsePipeline", FakePipeline)

    iq_u1 = SimpleNamespace(from_user=SimpleNamespace(id=10), query=canonical, answer=noop_answer)
    iq_u2 = SimpleNamespace(from_user=SimpleNamespace(id=20), query=canonical, answer=noop_answer)
    asyncio.run(call_inline_parse(None, iq_u1))  # type: ignore[arg-type]
    asyncio.run(call_inline_parse(None, iq_u2))  # type: ignore[arg-type]
    assert len(parse_calls) == 2

    chosen_u1 = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        result_id="download_0",
        inline_message_id="mid",
        query=canonical,
    )
    asyncio.run(inline_result_download(None, chosen_u1))  # type: ignore[arg-type]
    assert len(seen_pipelines) == 1
    assert seen_pipelines[0]["singleflight"] is False
    cached_res = seen_pipelines[0]["parse_result"]
    assert isinstance(cached_res, FacebookVideoParseResult)
    assert cached_res.selected_cookie is not None
    assert cached_res.selected_cookie.get_secret_value() == "c_user=1; xs=cookie_1"
