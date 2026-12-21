import asyncio
from types import SimpleNamespace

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
from parsehub.utils.helpers import SecretCookie

from core.platform_config import MaskedSecretStr
from services import ParseService, classify_validation_error
from services.cookie_health import CookieHealth
from services.facebook_video import _metadata_failure

COOKIE = "sessionid=threads-secret; ds_user_id=1"
FB_COOKIE = "c_user=100000000000001; xs=fbsecretvalue123"
THREADS_URL = "https://www.threads.com/@author/post/abc"
FACEBOOK_URL = "https://www.facebook.com/watch/?v=1"
PROXY = "http://alice:proxypass@proxy.example:8080"


class ForbiddenHealth:
    def __getattr__(self, name: str) -> None:
        raise AssertionError(f"CookieHealth.{name} must not be touched when record_health=False")


def _stub_config(monkeypatch: pytest.MonkeyPatch, cookie: str | None = None) -> None:
    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr | None:
            if cookie is None:
                raise AssertionError("test_cookie must not roll a different cookie")
            return MaskedSecretStr(cookie)

        def roll_parser_proxy(self, platform_id: str) -> str | None:
            return PROXY

    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())


def _chained(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException:
            raise outer from inner
    except BaseException as exc:
        return exc


def _validation_error_from_threads(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> BaseException:
    calls: list[tuple[str, str | None, str | None]] = []

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            calls.append((url, cookie, proxy))
            raise error

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", ForbiddenHealth())
    _stub_config(monkeypatch)
    with pytest.raises(type(error)) as exc_info:
        asyncio.run(svc.test_cookie(THREADS_URL, COOKIE, record_health=False))
    assert exc_info.value is error
    assert calls == [(THREADS_URL, COOKIE, PROXY)]
    return exc_info.value


def _validation_error_from_facebook(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, *, from_resolver: bool = False
) -> BaseException:
    parsed: list[tuple[str, str | None, str | None]] = []

    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        if from_resolver:
            raise error
        return "https://www.facebook.com/reel/123"

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> SimpleNamespace:
        parsed.append((url, cookie, proxy))
        raise error

    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.cookie_health", ForbiddenHealth())
    _stub_config(monkeypatch)
    with pytest.raises(type(error)) as exc_info:
        asyncio.run(svc.test_cookie(FACEBOOK_URL, FB_COOKIE, record_health=False))
    assert exc_info.value is error
    if from_resolver:
        assert parsed == []
    else:
        assert parsed == [("https://www.facebook.com/reel/123", FB_COOKIE, PROXY)]
    return exc_info.value


def test_parse_success_clears_platform_last_failed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            return SimpleNamespace(fallback_errors=[])

    health = CookieHealth()
    health.record_failure("threads", COOKIE, ParseError("expired"), THREADS_URL, alert=False)
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch, COOKIE)

    asyncio.run(svc.parse(THREADS_URL))

    assert health.last_failed_url("threads") is None
    stat = health.get(COOKIE)
    assert stat is not None and stat.fail_streak == 0


def test_admin_test_cookie_success_clears_platform_last_failed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str | None, str | None]] = []

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            captured.append((url, cookie, proxy))
            return SimpleNamespace(fallback_errors=[])

    health = CookieHealth()
    health.record_failure("threads", COOKIE, ParseError("expired"), THREADS_URL, alert=False)
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    asyncio.run(svc.test_cookie(THREADS_URL, COOKIE))

    assert captured == [(THREADS_URL, COOKIE, PROXY)]
    assert health.last_failed_url("threads") is None
    stat = health.get(COOKIE)
    assert stat is not None
    assert stat.fail_streak == 0
    assert stat.last_success_at is not None


def test_admin_test_cookie_facebook_success_clears_last_failed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    health = CookieHealth()
    failed_url = "https://www.facebook.com/watch/?v=1"
    health.record_failure("facebook", COOKIE, ParseError("expired"), failed_url, alert=False)
    resolved: list[str] = []

    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        resolved.append(url)
        return "https://www.facebook.com/reel/123"

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> SimpleNamespace:
        return SimpleNamespace(url=url)

    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    asyncio.run(svc.test_cookie(failed_url, COOKIE))

    assert resolved == [failed_url]
    assert health.last_failed_url("facebook") is None
    stat = health.get(COOKIE)
    assert stat is not None and stat.fail_streak == 0


def test_record_success_with_platform_id_clears_only_that_last_failed_url() -> None:
    health = CookieHealth()
    error = ParseError("expired session")
    health.record_failure("threads", COOKIE, error, "https://www.threads.com/@a/post/1", alert=False)
    health.record_failure("facebook", COOKIE, error, "https://www.facebook.com/watch/?v=1", alert=False)

    health.record_success(COOKIE, platform_id="threads")

    assert health.last_failed_url("threads") is None
    assert health.last_failed_url("facebook") == "https://www.facebook.com/watch/?v=1"
    stat = health.get(COOKIE)
    assert stat is not None
    assert stat.fail_streak == 0
    assert stat.last_success_at is not None


def test_record_success_without_platform_id_keeps_last_failed_url() -> None:
    health = CookieHealth()
    health.record_failure("threads", COOKIE, ParseError("expired"), "https://www.threads.com/@a/post/1", alert=False)

    health.record_success(COOKIE)

    assert health.last_failed_url("threads") == "https://www.threads.com/@a/post/1"


def test_test_cookie_facebook_validation_mode_has_no_health_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        calls.append({"step": "resolve", "url": url, "cookie": cookie, "proxy": proxy})
        return "https://www.facebook.com/reel/123"

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> SimpleNamespace:
        calls.append({"step": "parse", "url": url, "cookie": cookie, "proxy": proxy})
        return SimpleNamespace(url=url)

    health = CookieHealth()
    health.record_failure("facebook", FB_COOKIE, ParseError("seed"), FACEBOOK_URL, alert=False)
    alerts: list[object] = []

    async def notifier(alert: object) -> None:
        alerts.append(alert)

    health.set_notifier(notifier)
    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    assert asyncio.run(svc.test_cookie(FACEBOOK_URL, FB_COOKIE, record_health=False)) is None

    assert calls == [
        {"step": "resolve", "url": FACEBOOK_URL, "cookie": FB_COOKIE, "proxy": PROXY},
        {"step": "parse", "url": "https://www.facebook.com/reel/123", "cookie": FB_COOKIE, "proxy": PROXY},
    ]
    assert health.last_failed_url("facebook") == FACEBOOK_URL
    stat = health.get(FB_COOKIE)
    assert stat is not None
    assert stat.fail_streak == 1
    assert stat.last_success_at is None
    assert stat.last_error is not None and "seed" in stat.last_error
    assert alerts == []


def test_test_cookie_facebook_validation_mode_never_touches_health_object(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        return "https://www.facebook.com/reel/123"

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> SimpleNamespace:
        raise ParseError("HTTP Error 503: Service Unavailable") from httpx.ConnectError("boom")

    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.cookie_health", ForbiddenHealth())
    _stub_config(monkeypatch)

    with pytest.raises(ParseError):
        asyncio.run(svc.test_cookie(FACEBOOK_URL, FB_COOKIE, record_health=False))


def test_test_cookie_threads_validation_mode_success_is_metadata_only_and_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str | None, str | None]] = []

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            calls.append((url, cookie, proxy))
            return SimpleNamespace(fallback_errors=[])

    health = CookieHealth()
    health.record_failure("threads", COOKIE, ParseError("seed"), THREADS_URL, alert=False)
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    assert asyncio.run(svc.test_cookie(THREADS_URL, COOKIE, record_health=False)) is None

    assert calls == [(THREADS_URL, COOKIE, PROXY)]
    assert health.last_failed_url("threads") == THREADS_URL
    stat = health.get(COOKIE)
    assert stat is not None
    assert stat.fail_streak == 1
    assert stat.last_success_at is None
    assert stat.last_error is not None and "seed" in stat.last_error


def test_test_cookie_threads_validation_mode_does_not_touch_health_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            raise LoginRequiredError("expired session", cookie=SecretCookie(cookie))

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", ForbiddenHealth())
    _stub_config(monkeypatch)

    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.test_cookie(THREADS_URL, COOKIE, record_health=False))


def test_test_cookie_threads_validation_mode_raises_cookie_fallback_failure_without_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed_attempt = FallbackAttempt(
        "threads", LoginRequiredError("expired session", cookie=SecretCookie(COOKIE)), cookie=True
    )

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            return SimpleNamespace(fallback_errors=[failed_attempt])

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", ForbiddenHealth())
    _stub_config(monkeypatch)

    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.test_cookie(THREADS_URL, COOKIE, record_health=False))


def test_admin_test_cookie_failure_records_without_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            raise ContentUnavailableError("expired session", cookie=SecretCookie(cookie))

    health = CookieHealth()
    alerts: list[object] = []

    async def notifier(alert: object) -> None:
        alerts.append(alert)

    health.set_notifier(notifier)
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    for _ in range(4):
        with pytest.raises(ContentUnavailableError):
            asyncio.run(svc.test_cookie(THREADS_URL, COOKIE))

    stat = health.get(COOKIE)
    assert stat is not None
    assert stat.fail_streak == 4
    assert stat.alerted is False
    assert health.last_failed_url("threads") == THREADS_URL
    assert alerts == []


def test_threads_validation_expired_session_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chained(
        ParseError("无法获取帖子内容: 该帖子可能位于登录墙内, 请为 threads 平台配置 Cookie"),
        ThreadsAPIError("Fetching Post metadata failed."),
    )
    raised = _validation_error_from_threads(monkeypatch, error)
    assert classify_validation_error(raised) == 422


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_threads_validation_api_http_429_5xx_is_503(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    error = _chained(
        ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
        ThreadsAPIError(f"Threads GraphQL 返回 HTTP {status}: upstream busy"),
    )
    raised = _validation_error_from_threads(monkeypatch, error)
    assert classify_validation_error(raised) == 503


@pytest.mark.parametrize("depth", [2, 3])
@pytest.mark.parametrize("inner", [httpx.ConnectError(""), httpx.ReadTimeout(""), httpx.RemoteProtocolError("")])
def test_threads_validation_nested_httpx_http_error_is_503(
    monkeypatch: pytest.MonkeyPatch, inner: httpx.HTTPError, depth: int
) -> None:
    api_error = _chained(ThreadsAPIError("请求 Threads GraphQL 失败"), inner)
    if depth == 2:
        error = _chained(ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"), api_error)
    else:
        error = _chained(
            ParseError("无法获取帖子内容"),
            _chained(ParseError("外层包装"), api_error),
        )
    raised = _validation_error_from_threads(monkeypatch, error)
    assert classify_validation_error(raised) == 503


@pytest.mark.parametrize("status", [401, 403])
def test_threads_validation_explicit_4xx_html_body_is_422(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    body = (
        '<!doctype html><html><head><link rel="dns-prefetch" href="//static.xx">'
        "<script>setTimeout(function(){}, 1)</script></head><body>"
        "Proxy Error: timed out; getaddrinfo failed; Facebook said: login required</body></html>"
    )
    error = _chained(
        ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
        ThreadsAPIError(f"Threads GraphQL 返回 HTTP {status}: {body[:500]}"),
    )
    raised = _validation_error_from_threads(monkeypatch, error)
    assert classify_validation_error(raised) == 422


@pytest.mark.parametrize(
    "api_message",
    [
        "Threads GraphQL 返回非 JSON 响应(可能需要登录)",
        "Threads GraphQL 返回错误: {'message': 'execution error'}",
        "Fetching Post metadata failed.",
    ],
)
def test_threads_validation_login_wall_non_json_and_graphql_errors_are_422(
    monkeypatch: pytest.MonkeyPatch, api_message: str
) -> None:
    error = _chained(
        ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
        ThreadsAPIError(api_message),
    )
    raised = _validation_error_from_threads(monkeypatch, error)
    assert classify_validation_error(raised) == 422


def test_threads_validation_ignores_suppressed_context(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        try:
            raise httpx.ConnectTimeout("timed out getaddrinfo failed")
        except httpx.HTTPError:
            raise ParseError("无法获取帖子内容: Cookie 已失效") from None
    except ParseError as exc:
        error = exc
    raised = _validation_error_from_threads(monkeypatch, error)
    assert raised.__suppress_context__ is True
    assert classify_validation_error(raised) == 422


def test_threads_validation_walks_unsuppressed_context(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        try:
            raise httpx.ConnectTimeout("")
        except httpx.HTTPError:
            raise ParseError("无法获取帖子内容: Cookie 已失效")  # noqa: B904 - keep unsuppressed __context__
    except ParseError as exc:
        error = exc
    raised = _validation_error_from_threads(monkeypatch, error)
    assert raised.__suppress_context__ is False
    assert classify_validation_error(raised) == 503


def test_threads_validation_walks_fallback_error_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    error = FallbackError([FallbackAttempt("threads", httpx.ReadTimeout(""))])
    raised = _validation_error_from_threads(monkeypatch, error)
    assert classify_validation_error(raised) == 503


def test_facebook_validation_resolver_transport_failure_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chained(ParseError("解析 Facebook 链接网络失败"), httpx.ProxyError("proxy tunnel failed"))
    raised = _validation_error_from_facebook(monkeypatch, error, from_resolver=True)
    assert classify_validation_error(raised) == 503


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_facebook_validation_resolver_http_429_5xx_is_503(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    error = ParseError(f"解析 Facebook 链接失败 (HTTP {status})")
    raised = _validation_error_from_facebook(monkeypatch, error, from_resolver=True)
    assert classify_validation_error(raised) == 503


def test_facebook_validation_resolver_explicit_4xx_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    error = InvalidUrlError("链接格式无效")
    raised = _validation_error_from_facebook(monkeypatch, error, from_resolver=True)
    assert classify_validation_error(raised) == 422


@pytest.mark.parametrize(
    ("stderr", "wrapper", "expected"),
    [
        (
            "ERROR: Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>",
            ParseError,
            503,
        ),
        (
            "ERROR: Unable to download webpage: <urllib3.exceptions.ProxyError: proxy connection refused>",
            ParseError,
            503,
        ),
        ("ERROR: Unable to download webpage: <urlopen error timed out>", ParseError, 503),
        ("ERROR: Unable to download webpage: socket timeout", ParseError, 503),
        ("ERROR: Unable to download webpage: HTTP Error 503: Service Unavailable", ContentUnavailableError, 503),
        ("ERROR: Unable to download webpage: HTTP Error 407: Proxy Authentication Required", LoginRequiredError, 503),
        ("ERROR: Unable to download webpage: SOCKS5 authentication failed", LoginRequiredError, 503),
        (
            "ERROR: Unable to download webpage: HTTP Error 403: Forbidden\n"
            '<html><head><link rel="dns-prefetch"></head><body><script>setTimeout(function(){}, 1)</script>'
            "Proxy Error: timed out; getaddrinfo failed; Facebook said: login required</body></html>",
            LoginRequiredError,
            422,
        ),
        (
            "ERROR: Unable to download webpage: HTTP Error 401: Unauthorized\n"
            '<html><head><link rel="dns-prefetch"></head><body><script>setTimeout(function(){}, 1)</script>'
            "Proxy Error: timed out; getaddrinfo failed; Facebook said: login required</body></html>",
            LoginRequiredError,
            422,
        ),
    ],
)
def test_facebook_validation_ytdlp_stderr_failures(
    monkeypatch: pytest.MonkeyPatch, stderr: str, wrapper: type[Exception], expected: int
) -> None:
    error = _metadata_failure("", stderr, cookie=FB_COOKIE)
    assert isinstance(error, wrapper)
    raised = _validation_error_from_facebook(monkeypatch, error)
    assert classify_validation_error(raised) == expected


@pytest.mark.parametrize(
    "error",
    [
        LoginRequiredError("login required", cookie=SecretCookie(FB_COOKIE)),
        ContentUnavailableError("video is private"),
        UnsupportedError("no video"),
        ParseError("解析 yt-dlp JSON 失败: login wall"),
    ],
)
def test_facebook_validation_metadata_rejections_are_422(monkeypatch: pytest.MonkeyPatch, error: ParseError) -> None:
    raised = _validation_error_from_facebook(monkeypatch, error)
    assert classify_validation_error(raised) == 422


def test_validation_failure_leaves_real_cookie_health_and_last_failed_url_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = CookieHealth()
    seed_url = "https://www.threads.com/@seed/post/1"
    health.record_failure("threads", COOKIE, ParseError("seed one"), seed_url, alert=False)
    health.record_failure("threads", COOKIE, ParseError("seed two"), seed_url, alert=False)
    before = health.get(COOKIE)
    assert before is not None
    before_last_error = before.last_error
    alerts: list[object] = []

    async def notifier(alert: object) -> None:
        alerts.append(alert)

    health.set_notifier(notifier)

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.THREADS

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            raise ParseError("Threads GraphQL 返回 HTTP 503: upstream busy")

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    with pytest.raises(ParseError):
        asyncio.run(svc.test_cookie(THREADS_URL, COOKIE, record_health=False))

    stat = health.get(COOKIE)
    assert stat is not None
    assert stat.fail_streak == 2
    assert stat.alerted is False
    assert stat.last_error == before_last_error
    assert health.last_failed_url("threads") == seed_url
    assert alerts == []


def test_admin_test_cookie_facebook_failure_records_without_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        return "https://www.facebook.com/reel/123"

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> SimpleNamespace:
        raise ParseError("解析 yt-dlp JSON 失败")

    health = CookieHealth()
    for _ in range(2):
        health.record_failure("facebook", FB_COOKIE, ParseError("seed"), FACEBOOK_URL, alert=False)
    alerts: list[object] = []

    async def notifier(alert: object) -> None:
        alerts.append(alert)

    health.set_notifier(notifier)
    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.cookie_health", health)
    _stub_config(monkeypatch)

    with pytest.raises(ParseError):
        asyncio.run(svc.test_cookie(FACEBOOK_URL, FB_COOKIE))

    stat = health.get(FB_COOKIE)
    assert stat is not None
    assert stat.fail_streak == 3
    assert stat.alerted is False
    assert health.last_failed_url("facebook") == FACEBOOK_URL
    assert alerts == []
