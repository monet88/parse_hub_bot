import asyncio
import inspect
from pathlib import Path
from typing import Any

import httpx
import pytest
from parsehub import Platform
from parsehub.errors import ParseError

from core.config import BotSettings
from core.platform_config import MaskedSecretStr, PlatformsConfig, url_str
from services.cookie_health import CookieHealth
from services.cookie_sync import (
    REQUIRED_SESSION_COOKIES,
    CookieParseError,
    CookieSyncService,
    normalize_candidate_cookie,
)
from services.platform_config import PlatformConfigService

URL_FB = "https://www.facebook.com/watch/?v=1"
URL_FB_ALT = "https://www.facebook.com/reel/999"
URL_THREADS = "https://www.threads.com/@author/post/abc"
URL_UNKNOWN = "https://example.com/not-a-post"
URL_MAP = {
    URL_FB: Platform.FACEBOOK,
    URL_FB_ALT: Platform.FACEBOOK,
    URL_THREADS: Platform.THREADS,
    URL_UNKNOWN: None,
}
OLD_COOKIE = "c_user=100000000000001; xs=oldsecretvalue"
CANDIDATE_RAW = "xs=newsecretvalue; c_user=100000000000001"
CANDIDATE = "c_user=100000000000001; xs=newsecretvalue"


def make_settings(tmp_path: Path, urls: dict[str, str] | None = None) -> BotSettings:
    return BotSettings(  # type: ignore[call-arg]
        bot_token="123:placeholder",
        api_id="123",
        api_hash="abc",
        data_path=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
        cookie_sync_test_urls=urls if urls is not None else {"facebook": URL_FB},
        _env_file=None,
    )


def make_config() -> PlatformsConfig:
    return PlatformsConfig.from_data(
        {
            "default_parser_proxies": ["http://default.example:8080"],
            "default_downloader_proxies": ["socks5://default-dl.example:1080"],
            "platforms": {
                "facebook": {
                    "disable_parser_proxy": True,
                    "disable_downloader_proxy": False,
                    "parser_proxies": ["http://fb-proxy.example:8080"],
                    "downloader_proxies": ["socks5://fb-dl.example:1080"],
                    "cookies": [OLD_COOKIE],
                },
                "threads": {
                    "cookies": ["sessionid=threads-old"],
                    "downloader_proxies": ["http://threads-proxy.example:8080"],
                },
                "tiktok": {"cookies": ["tiktok=keepme"]},
            },
        }
    )


class FakeParseService:
    def __init__(self, handler: Any = None) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.handler = handler

    def classify(self, text: str) -> Platform | None:
        return URL_MAP.get(text)

    async def test_cookie(self, url: str, cookie: str, *, record_health: bool = True) -> None:
        self.calls.append((url, cookie, record_health))
        if self.handler is None:
            return
        result = self.handler(url, cookie)
        if inspect.isawaitable(result):
            await result
        elif isinstance(result, BaseException):
            raise result


class StubConfigService:
    def __init__(self, config: PlatformsConfig, health: CookieHealth | None = None, events: list[str] | None = None):
        self.config = config
        self.health = health
        self.events = events if events is not None else []
        self.edits = 0

    async def edit(self, fn: Any) -> None:
        self.events.append("edit")
        draft = self.config.model_copy(deep=True)
        fn(draft)
        new = PlatformsConfig.from_data(draft.to_data())
        self.edits += 1
        self.config.update_from(new)
        if self.health is not None:
            self.health.prune(
                {c.get_secret_value() for p in self.config.platforms.values() for c in p.cookies or []}
            )


class TrackingHealth(CookieHealth):
    def __init__(self, events: list[str] | None = None) -> None:
        super().__init__()
        self.events = events if events is not None else []
        self.success_calls: list[tuple[str, str | None]] = []
        self.failure_calls: list[tuple[str, str, object, str]] = []

    def record_success(self, cookie: str, *, platform_id: str | None = None) -> None:
        self.success_calls.append((cookie, platform_id))
        self.events.append("record_success")
        super().record_success(cookie, platform_id=platform_id)

    def record_failure(
        self,
        platform_id: str,
        cookie: str,
        error: Exception,
        url: str,
        *,
        alert: bool = True,
        update_last_failed_url: bool = True,
    ) -> None:
        self.failure_calls.append((platform_id, cookie, error, url))
        super().record_failure(
            platform_id, cookie, error, url, alert=alert, update_last_failed_url=update_last_failed_url
        )


def build_service(
    tmp_path: Path,
    *,
    handler: Any = None,
    urls: dict[str, str] | None = None,
    config: PlatformsConfig | None = None,
    health: CookieHealth | None = None,
    events: list[str] | None = None,
) -> tuple[CookieSyncService, FakeParseService, StubConfigService, CookieHealth, PlatformsConfig]:
    config = config if config is not None else make_config()
    health = health if health is not None else CookieHealth()
    parse = FakeParseService(handler)
    cfg_service = StubConfigService(config, health, events)
    settings = make_settings(tmp_path, urls)
    service = CookieSyncService(
        parse_service=parse,
        config_service=cfg_service,
        health=health,
        settings=settings,
        config=config,
    )
    return service, parse, cfg_service, health, config


def test_required_session_cookie_table_accepts_facebook_threads_and_instagram() -> None:
    assert REQUIRED_SESSION_COOKIES == {
        "facebook": ("c_user", "xs"),
        "threads": ("sessionid",),
        "instagram": ("sessionid",),
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" xs=abc; c_user=123; datr=xyz ", "c_user=123; datr=xyz; xs=abc"),
        ("c_user=123; xs=abc; extra=a=b", "c_user=123; extra=a=b; xs=abc"),
        ("c_user=123; xs=abc", "c_user=123; xs=abc"),
        ("c_user=123 ;  xs=abc", "c_user=123; xs=abc"),
        ("c_user=123; xs=abc; opt=", "c_user=123; opt=; xs=abc"),
    ],
)
def test_normalize_candidate_cookie_accepts_and_sorts(raw: str, expected: str) -> None:
    assert normalize_candidate_cookie("facebook", raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        '{"c_user":"1","xs":"2"}',
        '[{"name":"c_user","value":"1"}]',
        "c_user=1; xs",
        "justtext",
        "=1; c_user=1; xs=2",
        "c_user=1; ; xs=2",
        "c_user=1; xs=2;",
        "c_user =1; xs=2",
        "c user=1; xs=2",
        " =1",
        "c_user=1; c_user=2; xs=3",
        "c_user=1; xs=ab\x00c",
        "c_user=1; xs=ab\x01c",
        "c_user=1; xs=ab\x1fc",
        "c_user=1; xs=ab\x7fc",
        "c_user=1; xs=ab\nc",
        "c_user=1; xs=ab\rc",
        "c_user=1; xs=ab\tc",
    ],
)
def test_normalize_candidate_cookie_rejects_malformed(raw: str) -> None:
    with pytest.raises(CookieParseError):
        normalize_candidate_cookie("facebook", raw)


@pytest.mark.parametrize(
    "cookies",
    [
        "xs=newsecretvalue",
        "c_user=100000000000001",
        "c_user=; xs=newsecretvalue",
        "c_user=100000000000001; xs=",
    ],
)
def test_missing_required_session_cookies_rejected(
    tmp_path: Path, cookies: str
) -> None:
    service, parse, cfg_service, health, config = build_service(tmp_path)
    result = asyncio.run(service.handle_payload({"platform": "facebook", "cookies": cookies}))
    assert result.status == 400
    assert result.ok is False
    assert result.message is not None and result.message.isascii()
    assert parse.calls == []
    assert cfg_service.edits == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"platform": "youtube", "cookies": "sessionid=abc"},
        {"platform": "tiktok", "cookies": "sessionid=abc"},
        {"platform": "Facebook", "cookies": CANDIDATE_RAW},
        {"platform": 1, "cookies": CANDIDATE_RAW},
        {"platform": "facebook", "cookies": 1},
        {"platform": "facebook"},
        {"cookies": CANDIDATE_RAW},
        {"platform": "facebook", "cookies": CANDIDATE_RAW, "extra": True},
        ["facebook", CANDIDATE_RAW],
        "facebook",
        None,
    ],
)
def test_schema_and_platform_validation(tmp_path: Path, payload: object) -> None:
    service, parse, cfg_service, health, config = build_service(tmp_path)
    result = asyncio.run(service.handle_payload(payload))
    assert result.status == 400
    assert result.ok is False
    assert result.message is not None and result.message.isascii()
    assert parse.calls == []
    assert cfg_service.edits == 0


@pytest.mark.parametrize(
    "body",
    [b"", b"not json", b"[]", b'{"platform":"facebook","cookies":"c_user=1; xs=2"', b"\xff\xfe"],
)
def test_handle_body_rejects_bad_json(tmp_path: Path, body: bytes) -> None:
    service, parse, cfg_service, health, config = build_service(tmp_path)
    result = asyncio.run(service.handle_body(body))
    assert result.status == 400
    assert result.ok is False
    assert result.message is not None and result.message.isascii()
    assert parse.calls == []
    assert cfg_service.edits == 0


def test_uses_last_failed_url_first_and_replaces_only_target(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        health = TrackingHealth(events)
        health.record_failure("facebook", OLD_COOKIE, ParseError("expired"), URL_FB, alert=False)
        service, parse, cfg_service, _, config = build_service(
            tmp_path, urls={"facebook": URL_FB_ALT}, health=health, events=events
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.ok is True
        assert result.platform == "facebook" and result.changed is True
        assert result.to_json() == {"ok": True, "platform": "facebook", "changed": True}
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 1
        assert events == ["edit", "record_success"]
        fb = config.platforms["facebook"]
        assert [c.get_secret_value() for c in fb.cookies or []] == [CANDIDATE]
        assert fb.disable_parser_proxy is True
        assert fb.disable_downloader_proxy is False
        assert [url_str(u) for u in fb.parser_proxies or []] == ["http://fb-proxy.example:8080"]
        assert [url_str(u) for u in fb.downloader_proxies or []] == ["socks5://fb-dl.example:1080"]
        assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [
            "sessionid=threads-old"
        ]
        assert [c.get_secret_value() for c in config.platforms["tiktok"].cookies or []] == ["tiktok=keepme"]
        assert [url_str(u) for u in config.default_parser_proxies or []] == ["http://default.example:8080"]
        assert health.success_calls == [(CANDIDATE, "facebook")]
        assert health.last_failed_url("facebook") is None
        stat = health.get(CANDIDATE)
        assert stat is not None and stat.fail_streak == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("last_failed", [URL_THREADS, URL_UNKNOWN, "https://bad.example/x", ""])
def test_invalid_or_other_platform_last_failed_url_is_skipped(tmp_path: Path, last_failed: str) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("expired"), last_failed, alert=False)
        service, parse, cfg_service, health, config = build_service(
            tmp_path, urls={"facebook": URL_FB}, health=health
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert parse.calls == [(URL_FB, CANDIDATE, False)]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "urls",
    [{}, {"facebook": URL_THREADS}, {"facebook": URL_UNKNOWN}, {"facebook": ""}, {"threads": URL_FB}],
)
def test_no_valid_validation_url_returns_503_without_side_effects(
    tmp_path: Path, urls: dict[str, str]
) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("expired"), URL_THREADS, alert=False)
        before_stat = health.get(OLD_COOKIE)
        assert before_stat is not None
        before = (before_stat.fail_streak, before_stat.last_error, health.last_failed_url("facebook"))
        config = make_config()
        before_config = config.to_data()
        service, parse, cfg_service, health, config = build_service(
            tmp_path, urls=urls, config=config, health=health
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 503
        assert result.ok is False
        assert result.message is not None and result.message.isascii()
        assert parse.calls == []
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert (before_stat.fail_streak, before_stat.last_error, health.last_failed_url("facebook")) == before

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        ParseError("rejected: login required"),
        ParseError("Unable to parse: private post"),
    ],
)
def test_validation_422_preserves_config_and_health(tmp_path: Path, error: Exception) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)
        stat = health.get(OLD_COOKIE)
        assert stat is not None
        before = (stat.fail_streak, stat.last_error, stat.alerted, health.last_failed_url("facebook"))
        config = make_config()
        before_config = config.to_data()
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: error, config=config, health=health
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 422 and result.ok is False
        assert result.message is not None and result.message.isascii()
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert (stat.fail_streak, stat.last_error, stat.alerted, health.last_failed_url("facebook")) == before
        assert health.get(CANDIDATE) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        ParseError("HTTP Error 503: Service Unavailable"),
        ParseError("Threads GraphQL 返回 HTTP 429: rate limited"),
        httpx.ConnectError("connection refused"),
        TimeoutError("timed out"),
        ValueError("unexpected internal failure"),
    ],
)
def test_validation_503_never_retries_or_writes(tmp_path: Path, error: Exception) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)
        config = make_config()
        before_config = config.to_data()
        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=lambda url, cookie: error,
            urls={"facebook": URL_FB_ALT},
            config=config,
            health=health,
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 503 and result.ok is False
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert health.last_failed_url("facebook") == URL_FB
        assert health.get(OLD_COOKIE) is not None
        assert health.get(CANDIDATE) is None

    asyncio.run(scenario())


def test_last_failed_422_retries_once_on_distinct_configured_url(tmp_path: Path) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)

        def handler(url: str, cookie: str) -> None:
            if url == URL_FB:
                raise ParseError("private or deleted video")
            return None

        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=handler, urls={"facebook": URL_FB_ALT}, health=health
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert parse.calls == [(URL_FB, CANDIDATE, False), (URL_FB_ALT, CANDIDATE, False)]
        assert cfg_service.edits == 1
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [CANDIDATE]
        assert health.last_failed_url("facebook") is None

    asyncio.run(scenario())


@pytest.mark.parametrize("configured", [URL_FB, "", URL_THREADS, URL_UNKNOWN])
def test_last_failed_422_without_distinct_valid_configured_url_does_not_retry(
    tmp_path: Path, configured: str
) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)
        error = ParseError("rejected")
        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=lambda url, cookie: error,
            urls={"facebook": configured} if configured else {},
            health=health,
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 422
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 0

    asyncio.run(scenario())


def test_fallback_422_and_fallback_503_map_final_failure(tmp_path: Path) -> None:
    async def scenario_422() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)

        def handler(url: str, cookie: str) -> None:
            raise ParseError("rejected everywhere")

        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=handler, urls={"facebook": URL_FB_ALT}, health=health
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 422
        assert parse.calls == [(URL_FB, CANDIDATE, False), (URL_FB_ALT, CANDIDATE, False)]
        assert cfg_service.edits == 0

    async def scenario_503() -> None:
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)

        def handler(url: str, cookie: str) -> None:
            if url == URL_FB:
                raise ParseError("rejected")
            raise ParseError("HTTP Error 503: Service Unavailable")

        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=handler, urls={"facebook": URL_FB_ALT}, health=health
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 503
        assert parse.calls == [(URL_FB, CANDIDATE, False), (URL_FB_ALT, CANDIDATE, False)]
        assert cfg_service.edits == 0

    asyncio.run(scenario_422())
    asyncio.run(scenario_503())


def test_configured_url_422_without_last_failed_never_retries(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: ParseError("rejected"), urls={"facebook": URL_FB}
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 422
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 0

    asyncio.run(scenario())


def test_validation_timeout_returns_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module

        monkeypatch.setattr(cookie_sync_module, "VALIDATION_TIMEOUT", 0.05)

        async def slow(url: str, cookie: str) -> None:
            await asyncio.sleep(5)

        service, parse, cfg_service, health, config = build_service(tmp_path, handler=slow)
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 503 and result.ok is False
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert health.get(CANDIDATE) is None

    asyncio.run(scenario())


def test_noop_requires_exact_single_stored_cookie_and_clean_health(tmp_path: Path) -> None:
    async def scenario_absent() -> None:
        config = make_config()
        config.platforms["facebook"].cookies = [MaskedSecretStr(CANDIDATE)]
        health = TrackingHealth()
        service, parse, cfg_service, _, config = build_service(tmp_path, config=config, health=health)
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.ok is True and result.changed is False
        assert result.to_json() == {"ok": True, "platform": "facebook", "changed": False}
        assert parse.calls == []
        assert cfg_service.edits == 0
        assert health.success_calls == []

    async def scenario_zero_streak() -> None:
        config = make_config()
        config.platforms["facebook"].cookies = [MaskedSecretStr(CANDIDATE)]
        health = TrackingHealth()
        health.record_success(CANDIDATE, platform_id="facebook")
        health.success_calls.clear()
        health.events.clear()
        service, parse, cfg_service, _, config = build_service(tmp_path, config=config, health=health)
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.changed is False
        assert parse.calls == []
        assert cfg_service.edits == 0
        assert health.success_calls == []

    asyncio.run(scenario_absent())
    asyncio.run(scenario_zero_streak())


def test_failing_health_stat_forces_validation_even_when_cookie_matches(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = make_config()
        config.platforms["facebook"].cookies = [MaskedSecretStr(CANDIDATE)]
        health = CookieHealth()
        health.record_failure("facebook", CANDIDATE, ParseError("seed"), URL_FB, alert=False)
        stat = health.get(CANDIDATE)
        assert stat is not None and stat.fail_streak == 1
        service, parse, cfg_service, _, config = build_service(tmp_path, config=config, health=health)
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 1
        assert health.last_failed_url("facebook") is None
        assert stat.fail_streak == 0

    asyncio.run(scenario())


def test_differently_formatted_or_multiple_stored_cookies_never_noop(tmp_path: Path) -> None:
    async def scenario(raw: str, count: int) -> None:
        config = make_config()
        cookies = [MaskedSecretStr(raw)] * count
        config.platforms["facebook"].cookies = cookies
        health = TrackingHealth()
        service, parse, cfg_service, _, config = build_service(tmp_path, config=config, health=health)
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        assert cfg_service.edits == 1
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [CANDIDATE]

    asyncio.run(scenario("xs=newsecretvalue; c_user=100000000000001", 1))
    asyncio.run(scenario(CANDIDATE, 2))
    asyncio.run(scenario(f"{CANDIDATE}; datr=other", 1))


def test_same_platform_requests_serialized_across_noop_validation_edit_health(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        health = TrackingHealth(events)
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        cookie1 = "c_user=1; xs=first"
        cookie2 = "c_user=1; xs=second"

        async def handler(url: str, cookie: str) -> None:
            events.append(f"validate_start:{cookie}")
            if cookie == cookie1:
                first_entered.set()
                await release_first.wait()
            events.append(f"validate_end:{cookie}")

        service, parse, cfg_service, _, config = build_service(
            tmp_path, handler=handler, health=health, events=events
        )
        task1 = asyncio.create_task(service.handle_payload({"platform": "facebook", "cookies": cookie1}))
        await asyncio.wait_for(first_entered.wait(), 1)
        task2 = asyncio.create_task(service.handle_payload({"platform": "facebook", "cookies": cookie2}))
        await asyncio.sleep(0.05)
        assert events == [f"validate_start:{cookie1}"]
        assert not task2.done()
        release_first.set()
        result1, result2 = await asyncio.wait_for(asyncio.gather(task1, task2), 2)
        assert result1.status == 200 and result1.changed is True
        assert result2.status == 200 and result2.changed is True
        assert events == [
            f"validate_start:{cookie1}",
            f"validate_end:{cookie1}",
            "edit",
            "record_success",
            f"validate_start:{cookie2}",
            f"validate_end:{cookie2}",
            "edit",
            "record_success",
        ]
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [cookie2]

    asyncio.run(scenario())


def test_different_platform_locks_are_independent(tmp_path: Path) -> None:
    async def scenario() -> None:
        fb_entered = asyncio.Event()
        release_fb = asyncio.Event()
        fb_cookie = "c_user=1; xs=fbnew"
        threads_cookie = "sessionid=threads-new"

        async def handler(url: str, cookie: str) -> None:
            if url == URL_FB:
                fb_entered.set()
                await release_fb.wait()

        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=handler,
            urls={"facebook": URL_FB, "threads": URL_THREADS},
            health=TrackingHealth(),
        )
        fb_task = asyncio.create_task(
            service.handle_payload({"platform": "facebook", "cookies": fb_cookie})
        )
        await asyncio.wait_for(fb_entered.wait(), 1)
        threads_result = await asyncio.wait_for(
            service.handle_payload({"platform": "threads", "cookies": threads_cookie}), 1
        )
        assert threads_result.status == 200 and threads_result.changed is True
        assert not fb_task.done()
        assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [threads_cookie]
        release_fb.set()
        fb_result = await asyncio.wait_for(fb_task, 1)
        assert fb_result.status == 200 and fb_result.changed is True
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [fb_cookie]

    asyncio.run(scenario())


def test_real_platform_config_service_preserves_yaml_proxies_other_platforms_and_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module
        import services.platform_config as platform_config_module

        seed_yaml = (
            "default_parser_proxies:\n"
            "- http://default.example:8080\n"
            "platforms:\n"
            "  facebook:\n"
            "    disable_parser_proxy: true\n"
            "    parser_proxies:\n"
            "    - http://fb-proxy.example:8080\n"
            "    downloader_proxies:\n"
            "    - socks5://fb-dl.example:1080\n"
            "    cookies:\n"
            f"    - '{OLD_COOKIE}'\n"
            "  threads:\n"
            "    cookies:\n"
            "    - sessionid=threads-old\n"
            "    downloader_proxies:\n"
            "    - http://threads-proxy.example:8080\n"
            "  tiktok:\n"
            "    cookies:\n"
            "    - tiktok=keepme\n"
        )
        pl_file = tmp_path / "platform_config.yaml"
        pl_file.write_text(seed_yaml, encoding="utf-8")
        access_file = tmp_path / "access.yaml"
        access_file.write_text("allowed_user_ids:\n- 10\n", encoding="utf-8")
        access_before = access_file.read_bytes()

        config = PlatformsConfig.parse_text(seed_yaml)
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("expired"), URL_FB, alert=False)
        monkeypatch.setattr(platform_config_module, "PLATFORM_CONFIG_FILE", pl_file)
        monkeypatch.setattr(platform_config_module, "pl_cfg", config)
        monkeypatch.setattr(platform_config_module, "cookie_health", health)
        monkeypatch.setattr(cookie_sync_module, "pl_cfg", config)
        real_config_service = PlatformConfigService()
        parse = FakeParseService()
        service = CookieSyncService(
            parse_service=parse,
            config_service=real_config_service,
            health=health,
            settings=make_settings(tmp_path, {"facebook": URL_FB}),
            config=config,
        )

        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert parse.calls == [(URL_FB, CANDIDATE, False)]
        saved = PlatformsConfig.parse_text(pl_file.read_text(encoding="utf-8"))
        fb = saved.platforms["facebook"]
        assert [c.get_secret_value() for c in fb.cookies or []] == [CANDIDATE]
        assert fb.disable_parser_proxy is True
        assert [url_str(u) for u in fb.parser_proxies or []] == ["http://fb-proxy.example:8080"]
        assert [url_str(u) for u in fb.downloader_proxies or []] == ["socks5://fb-dl.example:1080"]
        assert [c.get_secret_value() for c in saved.platforms["threads"].cookies or []] == [
            "sessionid=threads-old"
        ]
        assert [url_str(u) for u in saved.platforms["threads"].downloader_proxies or []] == [
            "http://threads-proxy.example:8080"
        ]
        assert [c.get_secret_value() for c in saved.platforms["tiktok"].cookies or []] == ["tiktok=keepme"]
        assert [url_str(u) for u in saved.default_parser_proxies or []] == ["http://default.example:8080"]
        assert access_file.read_bytes() == access_before
        assert health.last_failed_url("facebook") is None
        stat = health.get(CANDIDATE)
        assert stat is not None and stat.fail_streak == 0
        assert health.get(OLD_COOKIE) is None

        written = pl_file.read_text(encoding="utf-8")
        again = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert again.status == 200 and again.changed is False
        assert len(parse.calls) == 1
        assert pl_file.read_text(encoding="utf-8") == written

    asyncio.run(scenario())


def test_real_platform_config_service_failure_leaves_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module
        import services.platform_config as platform_config_module

        seed_yaml = (
            "platforms:\n"
            "  facebook:\n"
            "    parser_proxies:\n"
            "    - http://fb-proxy.example:8080\n"
            "    cookies:\n"
            f"    - '{OLD_COOKIE}'\n"
        )
        pl_file = tmp_path / "platform_config.yaml"
        pl_file.write_text(seed_yaml, encoding="utf-8")
        before = pl_file.read_bytes()
        config = PlatformsConfig.parse_text(seed_yaml)
        health = CookieHealth()
        health.record_failure("facebook", OLD_COOKIE, ParseError("seed"), URL_FB, alert=False)
        monkeypatch.setattr(platform_config_module, "PLATFORM_CONFIG_FILE", pl_file)
        monkeypatch.setattr(platform_config_module, "pl_cfg", config)
        monkeypatch.setattr(platform_config_module, "cookie_health", health)
        monkeypatch.setattr(cookie_sync_module, "pl_cfg", config)
        service = CookieSyncService(
            parse_service=FakeParseService(lambda url, cookie: ParseError("rejected")),
            config_service=PlatformConfigService(),
            health=health,
            settings=make_settings(tmp_path, {"facebook": URL_FB}),
            config=config,
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 422
        assert pl_file.read_bytes() == before
        assert health.last_failed_url("facebook") == URL_FB
        assert health.get(CANDIDATE) is None

    asyncio.run(scenario())


def test_config_edit_exception_returns_503_without_health_mutation(tmp_path: Path) -> None:
    async def scenario() -> None:
        class FailingConfigService(StubConfigService):
            async def edit(self, fn: Any) -> None:
                raise RuntimeError("raw secret c_user=1; xs=newsecretvalue")

        config = make_config()
        health = CookieHealth()
        parse = FakeParseService()
        settings = make_settings(tmp_path, {"facebook": URL_FB})
        service = CookieSyncService(
            parse_service=parse,
            config_service=FailingConfigService(config, health),
            health=health,
            settings=settings,
            config=config,
        )
        result = await service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW})
        assert result.status == 503 and result.ok is False
        assert "newsecretvalue" not in (result.message or "")
        assert health.get(CANDIDATE) is None
        assert config.platforms["facebook"].cookies is not None
        assert config.platforms["facebook"].cookies[0].get_secret_value() == OLD_COOKIE

    asyncio.run(scenario())


def test_admin_cookie_edit_during_validation_is_not_overwritten(tmp_path: Path) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        admin_cookie = "c_user=100000000000001; xs=adminfresh"
        config = make_config()
        health = CookieHealth()
        cfg_service = StubConfigService(config, health)

        async def handler(url: str, cookie: str) -> None:
            entered.set()
            await release.wait()

        parse = FakeParseService(handler)
        service = CookieSyncService(
            parse_service=parse,
            config_service=cfg_service,
            health=health,
            settings=make_settings(tmp_path, {"facebook": URL_FB}),
            config=config,
        )
        task = asyncio.create_task(service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW}))
        await asyncio.wait_for(entered.wait(), 1)
        await cfg_service.edit(
            lambda cfg: setattr(cfg.platforms["facebook"], "cookies", [MaskedSecretStr(admin_cookie)])
        )
        release.set()
        result = await asyncio.wait_for(task, 2)
        assert result.status == 503 and result.error == "sync_conflict"
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [admin_cookie]
        assert health.get(CANDIDATE) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_url",
    ["https://www.facebook.com/someprofile", "https://www.facebook.com/login/"],
)
def test_non_content_facebook_validation_url_is_treated_as_not_configured(
    tmp_path: Path, bad_url: str
) -> None:
    class HostClassifyingParseService(FakeParseService):
        def classify(self, text: str) -> Platform | None:
            if "facebook.com" in text:
                return Platform.FACEBOOK
            return super().classify(text)

    config = make_config()
    health = CookieHealth()
    cfg_service = StubConfigService(config, health)
    parse = HostClassifyingParseService()
    service = CookieSyncService(
        parse_service=parse,
        config_service=cfg_service,
        health=health,
        settings=make_settings(tmp_path, {"facebook": bad_url}),
        config=config,
    )
    result = asyncio.run(service.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW}))
    assert result.status == 503 and result.error == "validation_not_configured"
    assert parse.calls == []
    assert cfg_service.edits == 0


def test_facebook_zero_config_probe_replaces_and_rejects(tmp_path: Path) -> None:
    from parsehub.errors import LoginRequiredError

    class ProbingParseService(FakeParseService):
        def __init__(self, *, authed: bool) -> None:
            super().__init__()
            self.authed = authed
            self.probed: list[str] = []

        async def probe_facebook_session(self, cookie: str) -> None:
            self.probed.append(cookie)
            if not self.authed:
                raise LoginRequiredError("Facebook 需要登录")

    config = make_config()
    health = CookieHealth()
    cfg_service = StubConfigService(config, health)
    parse_ok = ProbingParseService(authed=True)
    svc_ok = CookieSyncService(
        parse_service=parse_ok,
        config_service=cfg_service,
        health=health,
        settings=make_settings(tmp_path, {}),
        config=config,
    )
    ok_res = asyncio.run(svc_ok.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW}))
    assert ok_res.status == 200 and ok_res.ok and ok_res.changed is True
    assert parse_ok.probed == [CANDIDATE]
    assert parse_ok.calls == []
    assert cfg_service.edits == 1

    config2 = make_config()
    health2 = CookieHealth()
    cfg_service2 = StubConfigService(config2, health2)
    parse_bad = ProbingParseService(authed=False)
    svc_bad = CookieSyncService(
        parse_service=parse_bad,
        config_service=cfg_service2,
        health=health2,
        settings=make_settings(tmp_path, {}),
        config=config2,
    )
    bad_res = asyncio.run(svc_bad.handle_payload({"platform": "facebook", "cookies": CANDIDATE_RAW}))
    assert bad_res.status == 422 and bad_res.error == "validation_rejected"
    assert parse_bad.probed == [CANDIDATE]
    assert cfg_service2.edits == 0
