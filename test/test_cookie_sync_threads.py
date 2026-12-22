import asyncio
import contextlib
import inspect
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from parsehub import Platform
from parsehub.errors import (
    ContentUnavailableError,
    FallbackError,
    InvalidUrlError,
    LoginRequiredError,
    ParseError,
    UnsupportedError,
)
from parsehub.provider_api.threads import ThreadsAPIError
from parsehub.types import FallbackAttempt

from core.config import BotSettings
from core.platform_config import PlatformsConfig, url_str
from services.cookie_health import CookieHealth
from services.cookie_sync import CookieSyncEndpoint, CookieSyncService
from services.parser import ParseService as RealParseService
from services.platform_config import PlatformConfigService

THREADS_URL = "https://www.threads.com/@author/post/abc"
THREADS_URL_ALT = "https://threads.com/@author/post/def"
FB_URL = "https://www.facebook.com/watch/?v=1"
OLD_FB_COOKIE = "c_user=100000000000001; xs=old-fb-secret"
OLD_THREADS_COOKIE = "sessionid=old-threads-session; ds_user_id=1"
THREADS_CANDIDATE_RAW = "sessionid=new-threads-session; ds_user_id=1"
THREADS_CANDIDATE = "ds_user_id=1; sessionid=new-threads-session"
FB_CANDIDATE_RAW = "xs=new-fb-secret; c_user=100000000000001"
FB_CANDIDATE = "c_user=100000000000001; xs=new-fb-secret"


class ThreadsParseStub:
    def __init__(self, handler: Any = None, platform_map: dict[str, Platform | None] | None = None) -> None:
        self.handler = handler
        self.platform_map = platform_map
        self.calls: list[tuple[str, str, bool]] = []

    def classify(self, text: str | None) -> Platform | None:
        if self.platform_map is not None:
            return self.platform_map.get(text or "")
        return RealParseService().classify(text)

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


def make_settings(tmp_path: Path, urls: dict[str, str]) -> BotSettings:
    return BotSettings(  # type: ignore[call-arg]
        bot_token="123:placeholder",
        api_id="123",
        api_hash="abc",
        data_path=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
        cookie_sync_test_urls=urls,
        _env_file=None,
    )


def make_config() -> PlatformsConfig:
    return PlatformsConfig.from_data(
        {
            "default_parser_proxies": ["http://default.example:8080"],
            "default_downloader_proxies": ["socks5://default-dl.example:1080"],
            "platforms": {
                "facebook": {
                    "cookies": [OLD_FB_COOKIE],
                    "parser_proxies": ["http://fb-proxy.example:8080"],
                },
                "threads": {
                    "disable_parser_proxy": True,
                    "disable_downloader_proxy": False,
                    "parser_proxies": ["http://threads-proxy.example:8080"],
                    "downloader_proxies": ["socks5://threads-dl.example:1080"],
                    "cookies": [OLD_THREADS_COOKIE],
                },
                "tiktok": {"cookies": ["tiktok=keepme"]},
            },
        }
    )


def build_service(
    tmp_path: Path,
    *,
    handler: Any = None,
    urls: dict[str, str] | None = None,
    config: PlatformsConfig | None = None,
    health: CookieHealth | None = None,
    events: list[str] | None = None,
    platform_map: dict[str, Platform | None] | None = None,
) -> tuple[CookieSyncService, ThreadsParseStub, StubConfigService, CookieHealth, PlatformsConfig]:
    config = config if config is not None else make_config()
    health = health if health is not None else CookieHealth()
    parse = ThreadsParseStub(handler, platform_map)
    cfg_service = StubConfigService(config, health, events)
    settings = make_settings(tmp_path, urls if urls is not None else {"threads": THREADS_URL})
    service = CookieSyncService(
        parse_service=parse,
        config_service=cfg_service,
        health=health,
        settings=settings,
        config=config,
    )
    return service, parse, cfg_service, health, config


@contextlib.asynccontextmanager
async def running_endpoint(service: Any) -> AsyncIterator[CookieSyncEndpoint]:
    endpoint = CookieSyncEndpoint("127.0.0.1", 0, service)
    await endpoint.start()
    try:
        yield endpoint
    finally:
        await endpoint.stop()


def parse_response(raw: bytes) -> tuple[int, dict[str, str], dict[str, Any]]:
    assert raw, "expected an HTTP response"
    head, sep, body = raw.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n"
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, value = line.split(":", 1)
        headers[name.lower()] = value.strip()
    return status, headers, json.loads(body.decode("utf-8"))


async def post_cookie(
    port: int,
    platform: str,
    cookies: str,
    *,
    timeout: float = 3.0,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    body = json.dumps({"platform": platform, "cookies": cookies}).encode()
    headers = [
        f"Host: 127.0.0.1:{port}",
        "Content-Type: application/json",
        f"Content-Length: {len(body)}",
    ]
    raw = ("POST /cookie-sync HTTP/1.1\r\n" + "".join(h + "\r\n" for h in headers) + "\r\n").encode("latin-1")
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw + body)
        await writer.drain()
        chunks: list[bytes] = []
        async with asyncio.timeout(timeout):
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return parse_response(b"".join(chunks))
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def chained(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException:
            raise outer from inner
    except BaseException as exc:
        return exc


def suppressed(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException:
            raise outer from None
    except BaseException as exc:
        return exc


@pytest.mark.parametrize(
    "cookies",
    [
        "",
        "ds_user_id=1",
        "sessionid=",
        "sessionid=   ; ds_user_id=1",
        "sessionid",
        "sessionid=abc; sessionid=def",
        "not-json",
        '{"sessionid":"abc"}',
    ],
)
def test_endpoint_rejects_threads_missing_or_invalid_session_cookie(
    tmp_path: Path, cookies: str
) -> None:
    async def scenario() -> None:
        service, parse, cfg_service, health, config = build_service(tmp_path)
        async with running_endpoint(service) as endpoint:
            status, headers, payload = await post_cookie(endpoint.port, "threads", cookies)
        assert status == 400
        assert payload["ok"] is False
        assert payload["error"] in ("invalid_cookie", "missing_session_cookie")
        assert headers["content-type"] == "application/json"
        assert parse.calls == []
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None
        assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [OLD_THREADS_COOKIE]

    asyncio.run(scenario())


@pytest.mark.parametrize("platform", ["Instagram", "tiktok", "douyin", "threads_extra", "Threads"])
def test_endpoint_rejects_unsupported_platforms(tmp_path: Path, platform: str) -> None:
    async def scenario() -> None:
        service, parse, cfg_service, health, config = build_service(tmp_path)
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, platform, "sessionid=abc; c_user=1; xs=2"
            )
        assert status == 400
        assert payload["ok"] is False
        assert payload["error"] == "unsupported_platform"
        assert parse.calls == []
        assert cfg_service.edits == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("url", [THREADS_URL, THREADS_URL_ALT])
def test_endpoint_replaces_threads_with_real_classified_validation_url(
    tmp_path: Path, url: str
) -> None:
    async def scenario() -> None:
        service, parse, cfg_service, health, config = build_service(tmp_path, urls={"threads": url})
        async with running_endpoint(service) as endpoint:
            status, headers, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 200
        assert payload == {"ok": True, "platform": "threads", "changed": True}
        assert headers["content-type"] == "application/json"
        assert parse.calls == [(url, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 1
        threads = config.platforms["threads"]
        assert [c.get_secret_value() for c in threads.cookies or []] == [THREADS_CANDIDATE]
        assert threads.disable_parser_proxy is True
        assert [url_str(u) for u in threads.parser_proxies or []] == ["http://threads-proxy.example:8080"]
        assert [url_str(u) for u in threads.downloader_proxies or []] == ["socks5://threads-dl.example:1080"]
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [OLD_FB_COOKIE]
        assert [c.get_secret_value() for c in config.platforms["tiktok"].cookies or []] == ["tiktok=keepme"]
        stat = health.get(THREADS_CANDIDATE)
        assert stat is not None and stat.fail_streak == 0
        assert health.last_failed_url("threads") is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "invalid_url",
    [
        "",
        "not-a-url",
        "https://www.threads.net/@author/post/abc",
        "https://threads.net/@author/post/abc",
        "threads.com/@author/post/abc",
        "www.threads.com/@author/post/abc",
        "http://www.threads.com/@author/post/abc",
        "https://www.facebook.com/watch/?v=1",
        "https://evilthreads.com/@author/post/abc",
        "https://www.threads.com.evil.example/@author/post/abc",
        "https://example.com/@author/post/abc",
    ],
)
def test_invalid_threads_validation_urls_return_503_without_side_effects(
    tmp_path: Path, invalid_url: str
) -> None:
    async def scenario() -> None:
        config = make_config()
        before_config = config.to_data()
        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            urls={"threads": invalid_url} if invalid_url else {},
            config=config,
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 503
        assert payload["ok"] is False
        assert payload["error"] == "validation_not_configured"
        assert parse.calls == []
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


def test_threads_zero_config_probe_replaces_and_rejects(tmp_path: Path) -> None:
    from parsehub.errors import LoginRequiredError

    class ProbingParseService(ThreadsParseStub):
        def __init__(self, *, authed: bool) -> None:
            super().__init__(None)
            self.authed = authed
            self.probed: list[str] = []

        async def probe_threads_session(self, cookie: str) -> None:
            self.probed.append(cookie)
            if not self.authed:
                raise LoginRequiredError("Threads 需要登录")

    async def scenario() -> None:
        service, _parse_ok, cfg_ok, _health, _cfg = build_service(tmp_path, urls={})
        prober_ok = ProbingParseService(authed=True)
        service._get_parse_service = lambda: prober_ok  # type: ignore[method-assign]
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(endpoint.port, "threads", THREADS_CANDIDATE_RAW)
        assert status == 200 and payload["ok"] is True and payload["changed"] is True
        assert prober_ok.probed == [THREADS_CANDIDATE]
        assert cfg_ok.edits == 1

        service_bad, _parse_bad, cfg_bad, _health2, _cfg2 = build_service(tmp_path, urls={})
        prober_bad = ProbingParseService(authed=False)
        service_bad._get_parse_service = lambda: prober_bad  # type: ignore[method-assign]
        async with running_endpoint(service_bad) as endpoint:
            status, _, payload = await post_cookie(endpoint.port, "threads", THREADS_CANDIDATE_RAW)
        assert status == 422 and payload["error"] == "validation_rejected"
        assert prober_bad.probed == [THREADS_CANDIDATE]
        assert cfg_bad.edits == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "invalid_url",
    [
        "https://www.threads.net/@author/post/abc",
        "https://threads.net/@author/post/abc",
        "threads.com/@author/post/abc",
        "www.threads.com/@author/post/abc",
        "https://www.facebook.com/watch/?v=1",
        "https://evilthreads.com/@author/post/abc",
    ],
)
def test_invalid_threads_last_failed_url_is_skipped_for_configured_url(
    tmp_path: Path, invalid_url: str
) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), invalid_url, alert=False)
        service, parse, cfg_service, health, config = build_service(
            tmp_path, urls={"threads": THREADS_URL_ALT}, health=health
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 200 and payload["changed"] is True
        assert parse.calls == [(THREADS_URL_ALT, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 1
        assert health.last_failed_url("threads") is None

    asyncio.run(scenario())


def test_valid_threads_last_failed_url_preferred_over_configured(tmp_path: Path) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), THREADS_URL, alert=False)
        service, parse, cfg_service, health, config = build_service(
            tmp_path, urls={"threads": THREADS_URL_ALT}, health=health
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 200 and payload["changed"] is True
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 1
        assert health.last_failed_url("threads") is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
        lambda: ContentUnavailableError("post is private or deleted"),
        lambda: LoginRequiredError("login wall"),
        lambda: UnsupportedError("unsupported post"),
        lambda: InvalidUrlError("invalid threads url"),
        lambda: chained(
            ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
            ThreadsAPIError("Fetching Post metadata failed."),
        ),
        lambda: chained(
            ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
            ThreadsAPIError("Threads GraphQL 返回非 JSON 响应(可能需要登录)"),
        ),
        lambda: chained(
            ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
            ThreadsAPIError("Threads GraphQL 返回错误: {'message': 'execution error'}"),
        ),
        lambda: FallbackError([FallbackAttempt("threads", LoginRequiredError("login wall"))]),
        lambda: suppressed(
            ParseError("无法获取帖子内容: Cookie 已失效"),
            httpx.ConnectTimeout("timed out getaddrinfo failed"),
        ),
    ],
)
def test_threads_validation_422_classification_through_endpoint(
    tmp_path: Path, error_factory: Any
) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), THREADS_URL, alert=False)
        stat = health.get(OLD_THREADS_COOKIE)
        assert stat is not None
        before = (stat.fail_streak, stat.last_error, stat.alerted, health.last_failed_url("threads"))
        config = make_config()
        before_config = config.to_data()
        error = error_factory()
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: error, urls={}, config=config, health=health
        )
        async with running_endpoint(service) as endpoint:
            status, headers, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 422
        assert payload == {
            "ok": False,
            "error": "validation_rejected",
            "message": "Candidate cookie was rejected during validation.",
        }
        assert headers["content-type"] == "application/json"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert (stat.fail_streak, stat.last_error, stat.alerted, health.last_failed_url("threads")) == before
        assert health.get(THREADS_CANDIDATE) is None
        assert "new-threads-session" not in json.dumps(payload)

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [401, 403])
def test_threads_explicit_4xx_html_body_with_transport_markers_stays_422(
    tmp_path: Path, status_code: int
) -> None:
    async def scenario() -> None:
        html = (
            '<!doctype html><html><head><link rel="dns-prefetch" href="//static.xx">'
            "<script>setTimeout(function(){}, 1)</script></head><body>"
            "Proxy Error: timed out; getaddrinfo failed; socket timeout; login required"
            "</body></html>"
        )
        error = chained(
            ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
            ThreadsAPIError(f"Threads GraphQL 返回 HTTP {status_code}: {html}"),
        )
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: error, urls={"threads": THREADS_URL}
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 422
        assert payload["error"] == "validation_rejected"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_threads_api_http_429_5xx_multi_level_chain_returns_503(
    tmp_path: Path, status_code: int
) -> None:
    async def scenario() -> None:
        error = chained(
            ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
            ThreadsAPIError(f"Threads GraphQL 返回 HTTP {status_code}: upstream busy"),
        )
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: error, urls={"threads": THREADS_URL}
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 503
        assert payload == {
            "ok": False,
            "error": "validation_unavailable",
            "message": "Cookie validation is unavailable.",
        }
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("depth", [2, 3])
@pytest.mark.parametrize("inner", [httpx.ConnectError(""), httpx.ReadTimeout(""), httpx.RemoteProtocolError("")])
def test_threads_network_http_error_multilevel_chain_returns_503(
    tmp_path: Path, depth: int, inner: httpx.HTTPError
) -> None:
    async def scenario() -> None:
        api_error = chained(ThreadsAPIError("请求 Threads GraphQL 失败"), inner)
        if depth == 2:
            error = chained(
                ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"), api_error
            )
        else:
            error = chained(
                ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
                chained(ParseError("外层包装"), api_error),
            )
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: error, urls={"threads": THREADS_URL}
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 503
        assert payload["error"] == "validation_unavailable"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: ParseError("Unable to download webpage: getaddrinfo failed"),
        lambda: ParseError("ProxyError: proxy connection refused"),
        lambda: ParseError("unexpected socket timeout while connecting"),
        lambda: ParseError("HTTP Error 407: Proxy Authentication Required"),
        lambda: ContentUnavailableError("HTTP Error 503: Service Unavailable"),
        lambda: FallbackError([FallbackAttempt("threads", httpx.ReadTimeout(""))]),
        lambda: httpx.ProxyError("tunnel connection failed"),
        lambda: TimeoutError("validation timed out"),
    ],
)
def test_threads_transport_or_unexpected_failures_return_503(
    tmp_path: Path, error_factory: Any
) -> None:
    async def scenario() -> None:
        error = error_factory()
        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=lambda url, cookie: error, urls={"threads": THREADS_URL}
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 503
        assert payload["ok"] is False
        assert payload["error"] == "validation_unavailable"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


def test_threads_last_failed_422_retries_once_on_distinct_configured_url(tmp_path: Path) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), THREADS_URL, alert=False)

        def handler(url: str, cookie: str) -> None:
            if url == THREADS_URL:
                raise ParseError("post is private or deleted")
            return None

        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=handler, urls={"threads": THREADS_URL_ALT}, health=health
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 200 and payload == {"ok": True, "platform": "threads", "changed": True}
        assert parse.calls == [
            (THREADS_URL, THREADS_CANDIDATE, False),
            (THREADS_URL_ALT, THREADS_CANDIDATE, False),
        ]
        assert cfg_service.edits == 1
        assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [THREADS_CANDIDATE]
        assert health.last_failed_url("threads") is None

    asyncio.run(scenario())


def test_threads_503_on_last_failed_never_retries_configured_url(tmp_path: Path) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), THREADS_URL, alert=False)
        stat = health.get(OLD_THREADS_COOKIE)
        assert stat is not None
        before = (stat.fail_streak, stat.last_error, health.last_failed_url("threads"))
        config = make_config()
        before_config = config.to_data()
        error = chained(
            ParseError("无法获取帖子内容"),
            ThreadsAPIError("Threads GraphQL 返回 HTTP 503: upstream busy"),
        )
        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=lambda url, cookie: error,
            urls={"threads": THREADS_URL_ALT},
            health=health,
            config=config,
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 503
        assert payload["error"] == "validation_unavailable"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert (stat.fail_streak, stat.last_error, health.last_failed_url("threads")) == before
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("first_error", "second_error", "expected_status", "expected_calls"),
    [
        (ParseError("rejected"), ParseError("rejected too"), 422, 2),
        (
            ParseError("rejected"),
            chained(ParseError("outer"), ThreadsAPIError("Threads GraphQL 返回 HTTP 500: busy")),
            503,
            2,
        ),
    ],
)
def test_threads_fallback_failures_map_final_status_without_writes(
    tmp_path: Path,
    first_error: BaseException,
    second_error: BaseException,
    expected_status: int,
    expected_calls: int,
) -> None:
    async def scenario() -> None:
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), THREADS_URL, alert=False)
        config = make_config()
        before_config = config.to_data()

        def handler(url: str, cookie: str) -> None:
            raise first_error if url == THREADS_URL else second_error

        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=handler, urls={"threads": THREADS_URL_ALT}, health=health, config=config
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == expected_status
        assert payload["ok"] is False
        assert len(parse.calls) == expected_calls
        assert cfg_service.edits == 0
        assert config.to_data() == before_config
        assert health.last_failed_url("threads") == THREADS_URL
        assert health.get(THREADS_CANDIDATE) is None

    asyncio.run(scenario())


def test_threads_422_on_configured_url_without_last_failed_does_not_retry(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=lambda url, cookie: ParseError("rejected"),
            urls={"threads": THREADS_URL},
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 422
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0

    asyncio.run(scenario())


def test_threads_validation_timeout_through_endpoint_returns_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module

        monkeypatch.setattr(cookie_sync_module, "VALIDATION_TIMEOUT", 0.05)

        async def slow(url: str, cookie: str) -> None:
            await asyncio.sleep(5)

        service, parse, cfg_service, health, config = build_service(
            tmp_path, handler=slow, urls={"threads": THREADS_URL}
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 503
        assert payload["error"] == "validation_unavailable"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None
        assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [OLD_THREADS_COOKIE]

    asyncio.run(scenario())


def test_manual_threads_replacement_end_to_end_preserves_other_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module
        import services.platform_config as platform_config_module

        seed_yaml = (
            "default_parser_proxies:\n"
            "- http://default.example:8080\n"
            "default_downloader_proxies:\n"
            "- socks5://default-dl.example:1080\n"
            "platforms:\n"
            "  facebook:\n"
            "    cookies:\n"
            f"    - '{OLD_FB_COOKIE}'\n"
            "    parser_proxies:\n"
            "    - http://fb-proxy.example:8080\n"
            "  threads:\n"
            "    disable_parser_proxy: true\n"
            "    disable_downloader_proxy: false\n"
            "    parser_proxies:\n"
            "    - http://threads-proxy.example:8080\n"
            "    downloader_proxies:\n"
            "    - socks5://threads-dl.example:1080\n"
            "    cookies:\n"
            f"    - '{OLD_THREADS_COOKIE}'\n"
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
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("seed"), THREADS_URL, alert=False)
        health.record_failure("facebook", OLD_FB_COOKIE, ParseError("fb seed"), FB_URL, alert=False)
        fb_stat = health.get(OLD_FB_COOKIE)
        assert fb_stat is not None
        fb_before = (fb_stat.fail_streak, fb_stat.last_error, health.last_failed_url("facebook"))

        monkeypatch.setattr(platform_config_module, "PLATFORM_CONFIG_FILE", pl_file)
        monkeypatch.setattr(platform_config_module, "pl_cfg", config)
        monkeypatch.setattr(platform_config_module, "cookie_health", health)
        monkeypatch.setattr(cookie_sync_module, "pl_cfg", config)
        parse = ThreadsParseStub()
        service = CookieSyncService(
            parse_service=parse,
            config_service=PlatformConfigService(),
            health=health,
            settings=make_settings(tmp_path, {"threads": THREADS_URL_ALT, "facebook": FB_URL}),
            config=config,
        )
        async with running_endpoint(service) as endpoint:
            status, headers, payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert status == 200
        assert payload == {"ok": True, "platform": "threads", "changed": True}
        assert headers["content-type"] == "application/json"
        assert headers["connection"] == "close"
        assert parse.calls == [(THREADS_URL, THREADS_CANDIDATE, False)]
        saved = PlatformsConfig.parse_text(pl_file.read_text(encoding="utf-8"))
        threads = saved.platforms["threads"]
        assert [c.get_secret_value() for c in threads.cookies or []] == [THREADS_CANDIDATE]
        assert threads.disable_parser_proxy is True
        assert threads.disable_downloader_proxy is False
        assert [url_str(u) for u in threads.parser_proxies or []] == ["http://threads-proxy.example:8080"]
        assert [url_str(u) for u in threads.downloader_proxies or []] == ["socks5://threads-dl.example:1080"]
        facebook = saved.platforms["facebook"]
        assert [c.get_secret_value() for c in facebook.cookies or []] == [OLD_FB_COOKIE]
        assert [url_str(u) for u in facebook.parser_proxies or []] == ["http://fb-proxy.example:8080"]
        assert [c.get_secret_value() for c in saved.platforms["tiktok"].cookies or []] == ["tiktok=keepme"]
        assert [url_str(u) for u in saved.default_parser_proxies or []] == ["http://default.example:8080"]
        assert [url_str(u) for u in saved.default_downloader_proxies or []] == ["socks5://default-dl.example:1080"]
        assert access_file.read_bytes() == access_before
        assert health.last_failed_url("threads") is None
        threads_stat = health.get(THREADS_CANDIDATE)
        assert threads_stat is not None and threads_stat.fail_streak == 0
        assert health.get(OLD_THREADS_COOKIE) is None
        assert health.last_failed_url("facebook") == FB_URL
        assert (fb_stat.fail_streak, fb_stat.last_error, health.last_failed_url("facebook")) == fb_before

        written = pl_file.read_text(encoding="utf-8")
        async with running_endpoint(service) as endpoint:
            again_status, _, again_payload = await post_cookie(
                endpoint.port, "threads", THREADS_CANDIDATE_RAW
            )
        assert again_status == 200
        assert again_payload == {"ok": True, "platform": "threads", "changed": False}
        assert len(parse.calls) == 1
        assert pl_file.read_text(encoding="utf-8") == written

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("stalled_platform", "stalled_url", "stalled_raw", "other_platform", "other_raw", "other_url"),
    [
        ("threads", THREADS_URL, THREADS_CANDIDATE_RAW, "facebook", FB_CANDIDATE_RAW, FB_URL),
        ("facebook", FB_URL, FB_CANDIDATE_RAW, "threads", THREADS_CANDIDATE_RAW, THREADS_URL_ALT),
    ],
)
def test_platform_locks_are_independent_through_real_endpoint(
    tmp_path: Path,
    stalled_platform: str,
    stalled_url: str,
    stalled_raw: str,
    other_platform: str,
    other_raw: str,
    other_url: str,
) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(url: str, cookie: str) -> None:
            if url == stalled_url:
                entered.set()
                await release.wait()

        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=handler,
            urls={stalled_platform: stalled_url, other_platform: other_url},
        )
        async with running_endpoint(service) as endpoint:
            stalled_task = asyncio.create_task(
                post_cookie(endpoint.port, stalled_platform, stalled_raw, timeout=5.0)
            )
            await asyncio.wait_for(entered.wait(), 1)
            other_status, _, other_payload = await asyncio.wait_for(
                post_cookie(endpoint.port, other_platform, other_raw),
                2.0,
            )
            assert other_status == 200
            assert other_payload == {"ok": True, "platform": other_platform, "changed": True}
            await asyncio.sleep(0.05)
            assert not stalled_task.done()
            release.set()
            stalled_status, _, stalled_payload = await asyncio.wait_for(stalled_task, 2.0)
            assert stalled_status == 200
            assert stalled_payload == {"ok": True, "platform": stalled_platform, "changed": True}
        assert cfg_service.edits == 2
        threads_cookies = [c.get_secret_value() for c in config.platforms["threads"].cookies or []]
        fb_cookies = [c.get_secret_value() for c in config.platforms["facebook"].cookies or []]
        if stalled_platform == "threads":
            assert threads_cookies == [THREADS_CANDIDATE]
            assert fb_cookies == [FB_CANDIDATE]
        else:
            assert threads_cookies == [THREADS_CANDIDATE]
            assert fb_cookies == [FB_CANDIDATE]
        assert health.last_failed_url("threads") is None
        assert health.last_failed_url("facebook") is None

    asyncio.run(scenario())


def test_failure_for_one_platform_does_not_mutate_other_platform_health_or_credentials(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("threads seed"), THREADS_URL, alert=False)
        health.record_failure("facebook", OLD_FB_COOKIE, ParseError("fb seed"), FB_URL, alert=False)
        threads_stat = health.get(OLD_THREADS_COOKIE)
        fb_stat = health.get(OLD_FB_COOKIE)
        assert threads_stat is not None and fb_stat is not None
        threads_before = (threads_stat.fail_streak, threads_stat.last_error, health.last_failed_url("threads"))
        fb_before = (fb_stat.fail_streak, fb_stat.last_error, health.last_failed_url("facebook"))

        def handler(url: str, cookie: str) -> None:
            if url == THREADS_URL:
                raise chained(
                    ParseError("无法获取帖子内容"),
                    ThreadsAPIError("Threads GraphQL 返回 HTTP 503: upstream busy"),
                )
            return None

        service, parse, cfg_service, health, config = build_service(
            tmp_path,
            handler=handler,
            urls={"threads": THREADS_URL_ALT, "facebook": FB_URL},
            health=health,
            events=events,
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(endpoint.port, "threads", THREADS_CANDIDATE_RAW)
            assert status == 503 and payload["ok"] is False
            assert health.last_failed_url("facebook") == FB_URL
            assert (fb_stat.fail_streak, fb_stat.last_error, health.last_failed_url("facebook")) == fb_before
            threads_now = (
                threads_stat.fail_streak,
                threads_stat.last_error,
                health.last_failed_url("threads"),
            )
            assert threads_now == threads_before
            assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [OLD_FB_COOKIE]
            assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [OLD_THREADS_COOKIE]
            assert cfg_service.edits == 0

            fb_status, _, fb_payload = await post_cookie(endpoint.port, "facebook", FB_CANDIDATE_RAW)
            assert fb_status == 200
            assert fb_payload == {"ok": True, "platform": "facebook", "changed": True}
            assert cfg_service.edits == 1
            assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [FB_CANDIDATE]
            assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [OLD_THREADS_COOKIE]
            assert health.last_failed_url("facebook") is None
            threads_now = (
                threads_stat.fail_streak,
                threads_stat.last_error,
                health.last_failed_url("threads"),
            )
            assert threads_now == threads_before
            fb_new = health.get(FB_CANDIDATE)
            assert fb_new is not None and fb_new.fail_streak == 0
            assert parse.calls == [
                (THREADS_URL, THREADS_CANDIDATE, False),
                (FB_URL, FB_CANDIDATE, False),
            ]

    asyncio.run(scenario())


def test_threads_success_clears_only_threads_health_and_last_failed_url(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        health = CookieHealth()
        health.record_failure("threads", OLD_THREADS_COOKIE, ParseError("threads seed"), THREADS_URL, alert=False)
        health.record_failure("facebook", OLD_FB_COOKIE, ParseError("fb seed"), FB_URL, alert=False)
        fb_stat = health.get(OLD_FB_COOKIE)
        assert fb_stat is not None
        fb_before = (fb_stat.fail_streak, fb_stat.last_error, health.last_failed_url("facebook"))
        service, parse, cfg_service, health, config = build_service(
            tmp_path, urls={"threads": THREADS_URL, "facebook": FB_URL}, health=health, events=events
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(endpoint.port, "threads", THREADS_CANDIDATE_RAW)
        assert status == 200 and payload["changed"] is True
        assert events == ["edit"]
        assert [c.get_secret_value() for c in config.platforms["threads"].cookies or []] == [THREADS_CANDIDATE]
        assert [c.get_secret_value() for c in config.platforms["facebook"].cookies or []] == [OLD_FB_COOKIE]
        assert health.last_failed_url("threads") is None
        assert health.last_failed_url("facebook") == FB_URL
        assert (fb_stat.fail_streak, fb_stat.last_error, health.last_failed_url("facebook")) == fb_before
        threads_new = health.get(THREADS_CANDIDATE)
        assert threads_new is not None and threads_new.fail_streak == 0
        assert health.get(OLD_THREADS_COOKIE) is None

    asyncio.run(scenario())


def test_threads_validation_uses_real_parser_service_metadata_only_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        from parsehub.utils.helpers import SecretCookie

        import services.parser as parser_module

        captured: list[tuple[str, str | None, str | None]] = []

        class FakeParser:
            def get_platform(self, text: str) -> Platform:
                return Platform.THREADS

            async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> Any:
                captured.append((url, cookie, proxy))
                raise LoginRequiredError("expired threads session", cookie=SecretCookie(cookie))

        class ForbiddenHealth:
            def __getattr__(self, name: str) -> Any:
                raise AssertionError("record_health=False validation must not touch CookieHealth")

        monkeypatch.setattr(parser_module, "cookie_health", ForbiddenHealth())
        monkeypatch.setattr(
            parser_module,
            "pl_cfg",
            type("FakeCfg", (), {"roll_parser_proxy": staticmethod(lambda platform_id: "http://proxy.example:8080")})(),
        )
        real_parse = RealParseService()
        monkeypatch.setattr(real_parse, "parser", FakeParser())

        config = make_config()
        health = CookieHealth()
        cfg_service = StubConfigService(config, health)
        service = CookieSyncService(
            parse_service=real_parse,
            config_service=cfg_service,
            health=health,
            settings=make_settings(tmp_path, {"threads": THREADS_URL}),
            config=config,
        )
        async with running_endpoint(service) as endpoint:
            status, _, payload = await post_cookie(endpoint.port, "threads", THREADS_CANDIDATE_RAW)
        assert status == 422
        assert payload["error"] == "validation_rejected"
        assert captured == [(THREADS_URL, THREADS_CANDIDATE, "http://proxy.example:8080")]
        assert cfg_service.edits == 0
        assert health.get(THREADS_CANDIDATE) is None
        assert health.last_failed_url("threads") is None

    asyncio.run(scenario())
