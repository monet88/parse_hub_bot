import subprocess
from collections.abc import Callable

import httpx
import pytest
from parsehub.errors import (
    ContentUnavailableError,
    ContentUnavailableFallbackError,
    DownloadError,
    FallbackError,
    InvalidUrlError,
    LoginRequiredError,
    ParseError,
    ParseHubError,
    UnsupportedError,
)
from parsehub.provider_api.threads import ThreadsAPIError
from parsehub.types import FallbackAttempt
from parsehub.utils.helpers import SecretCookie

from services import classify_validation_error

COOKIE = "sessionid=threads-secret; ds_user_id=1"
HTML_BODY = (
    '<!doctype html><html><head><link rel="dns-prefetch" href="//static.xx">'
    "<script>setTimeout(function(){}, 1)</script></head><body>"
    "Proxy Error: timed out; getaddrinfo failed; Facebook said: login required</body></html>"
)


def with_cause(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException:
            raise outer from inner
    except BaseException as exc:
        return exc


def with_context(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException:
            raise outer  # noqa: B904 - intentionally keeps the implicit __context__
    except BaseException as exc:
        return exc


def with_suppressed_context(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException:
            raise outer from None
    except BaseException as exc:
        return exc


@pytest.mark.parametrize(
    "inner",
    [
        TimeoutError(""),
        OSError(""),
        subprocess.TimeoutExpired(cmd="yt-dlp", timeout=1),
        subprocess.CalledProcessError(returncode=1, cmd="yt-dlp"),
        httpx.ConnectTimeout(""),
        httpx.ReadError(""),
        httpx.ProxyError(""),
    ],
)
def test_transient_exception_type_anywhere_in_chain_is_503(inner: BaseException) -> None:
    outer = with_cause(ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"), inner)
    assert classify_validation_error(outer) == 503
    assert classify_validation_error(inner) == 503


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 407: Proxy Authentication Required",
        "HTTP Error 407: Proxy Authentication Required",
        "HTTP 429: Too Many Requests",
        "HTTP Error 429: Too Many Requests",
        "HTTP 500: Internal Server Error",
        "HTTP Error 502: Bad Gateway",
        "HTTP Error 503: Service Unavailable",
        "HTTP Error 504: Gateway Timeout",
        "Threads GraphQL 返回 HTTP 429: rate limited",
        "Threads GraphQL 返回 HTTP 503: <html>login</html>",
    ],
)
def test_http_407_429_5xx_on_any_node_maps_to_503(message: str) -> None:
    assert classify_validation_error(ParseError(message)) == 503
    chained = with_cause(ParseError("无法获取帖子内容"), ThreadsAPIError(message))
    assert classify_validation_error(chained) == 503


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>",
        "ERROR: Unable to download webpage: Name or service not known",
        "ERROR: Unable to download webpage: Temporary failure in name resolution",
        "ERROR: Unable to download webpage: nodename nor servname provided",
        "ERROR: Unable to download webpage: No address associated with hostname",
        "ERROR: Unable to download webpage: Failed to resolve 'www.facebook.com'",
        "ERROR: Unable to download webpage: DNS lookup failed",
        "ERROR: Unable to download webpage: [Errno 101] Network is unreachable",
        "ERROR: Unable to download webpage: [Errno 113] No route to host",
        "ERROR: Unable to download webpage: Host is unreachable",
        "ERROR: Unable to download webpage: [Errno 111] Connection refused",
        "ERROR: Unable to download webpage: [Errno 104] Connection reset by peer",
        "ERROR: Unable to download webpage: Connection aborted",
        "ERROR: Unable to download webpage: Connection closed",
        "ERROR: Unable to download webpage: Remote end closed connection without response",
        "ERROR: Unable to download webpage: Unexpected EOF while reading",
        "ERROR: Unable to download webpage: error reading response",
        "ERROR: Unable to download webpage: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed>",
        "ERROR: Unable to download webpage: <urlopen error [SSL: WRONG_VERSION_NUMBER] wrong version number>",
        "ERROR: Unable to download webpage: TLS handshake failed",
        "ERROR: Unable to download webpage: curl: (7) Failed to connect",
        "ERROR: Unable to download webpage: Tunnel connection failed: 407 Proxy Authentication Required",
        "ERROR: Unable to download webpage: <urllib3.exceptions.ProxyError: proxy connection refused>",
        "ERROR: Unable to download webpage: SSLError certificate verify failed",
        "ERROR: Unable to download webpage: CertificateVerifyError",
        "ERROR: Unable to download webpage: TransportError",
        "ERROR: Unable to download webpage: IncompleteRead",
        "ERROR: Unable to download webpage: ConnectTimeoutError",
        "ERROR: Unable to download webpage: ReadTimeoutError",
        "ERROR: Unable to download webpage: MaxRetryError",
        "ERROR: Unable to download webpage: NewConnectionError",
        "ERROR: Unable to download webpage: NameResolutionError",
        "ERROR: Unable to download webpage: URLError",
        "ERROR: Unable to download webpage: CurlError",
        "ERROR: Unable to download webpage: proxy error",
        "ERROR: Unable to download webpage: proxy failed",
        "ERROR: Unable to download webpage: Unable to connect to proxy",
        "ERROR: Unable to download webpage: SOCKS5 authentication failed",
        "ERROR: Unable to download webpage: socks5 connection rejected",
        "ERROR: Unable to download webpage: <urlopen error timed out>",
        "ERROR: Unable to download webpage: Read timed out",
        "ERROR: Unable to download webpage: socket timeout",
        "ERROR: Unable to download webpage: connection timeout",
        "ERROR: Unable to download webpage: network timeout",
        "ERROR: Unable to download webpage: ssl timeout",
        "ERROR: Unable to download webpage: tls timeout",
    ],
)
def test_transport_messages_map_to_503_even_on_parsehub_errors(message: str) -> None:
    assert classify_validation_error(ParseError(message)) == 503
    assert classify_validation_error(ContentUnavailableError(message)) == 503
    assert classify_validation_error(LoginRequiredError(message, cookie=SecretCookie(COOKIE))) == 503


@pytest.mark.parametrize(
    "message",
    [
        "dns",
        "DNS configuration is invalid",
        "dns-prefetch",
        "setTimeout",
        "proxy",
        "Proxy",
        "proxy setting invalid",
        "unavailable",
        "Service Unavailable",
        "content unavailable",
        "login required",
        "private post",
        "Cookie 已失效",
    ],
)
def test_bare_transport_words_never_trigger_503(message: str) -> None:
    assert classify_validation_error(ParseError(message)) == 422
    chained = with_cause(ParseError("login wall"), ValueError(message))
    assert classify_validation_error(chained) == 422


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 418, 499])
def test_explicit_4xx_short_circuits_transport_markers_on_that_node(status: int) -> None:
    outer = with_cause(
        ParseError("无法获取帖子内容(可能为私人或受限内容, 或 Cookie 已失效)"),
        ThreadsAPIError(f"Threads GraphQL 返回 HTTP {status}: {HTML_BODY}"),
    )
    assert classify_validation_error(outer) == 422

    direct_parse = ParseError(f"HTTP Error {status}: Forbidden\n{HTML_BODY}")
    assert classify_validation_error(direct_parse) == 422

    login = LoginRequiredError(f"HTTP Error {status}: Forbidden\n{HTML_BODY}", cookie=SecretCookie(COOKIE))
    assert classify_validation_error(login) == 422


@pytest.mark.parametrize("status", [407, 429])
def test_explicit_407_and_429_are_not_short_circuited(status: int) -> None:
    error = ContentUnavailableError(f"HTTP Error {status}: {HTML_BODY}")
    assert classify_validation_error(error) == 503


def test_explicit_4xx_does_not_hide_deeper_transient_cause() -> None:
    mid = with_cause(ParseError(f"HTTP Error 403: Forbidden\n{HTML_BODY}"), httpx.ConnectError(""))
    assert classify_validation_error(mid) == 503


def test_fallback_attempts_walk_transient_type_hidden_from_outer_message() -> None:
    error = FallbackError([FallbackAttempt("primary", httpx.ReadTimeout(""))])
    assert "HTTP" not in error.message
    assert "timed out" not in error.message
    assert classify_validation_error(error) == 503


def test_fallback_attempts_walk_nested_fallback_errors() -> None:
    inner = FallbackError([FallbackAttempt("api", ThreadsAPIError("Threads GraphQL 返回 HTTP 429: slow down"))])
    outer = FallbackError([FallbackAttempt("outer", inner)])
    assert classify_validation_error(outer) == 503


def test_suppressed_context_is_ignored() -> None:
    inner = httpx.ConnectTimeout("timed out getaddrinfo failed")
    outer = with_suppressed_context(ParseError("无法获取帖子内容: Cookie 已失效"), inner)
    assert outer.__suppress_context__ is True
    assert outer.__cause__ is None
    assert outer.__context__ is inner
    assert classify_validation_error(outer) == 422


def test_unsuppressed_context_is_walked() -> None:
    inner = httpx.ConnectTimeout("")
    outer = with_context(ParseError("无法获取帖子内容: Cookie 已失效"), inner)
    assert outer.__suppress_context__ is False
    assert outer.__cause__ is None
    assert outer.__context__ is inner
    assert classify_validation_error(outer) == 503


def test_cause_is_walked_even_when_outer_message_looks_like_rejection() -> None:
    outer = with_cause(ParseError("无法获取帖子内容: Cookie 已失效"), httpx.ConnectError(""))
    assert classify_validation_error(outer) == 503


def test_parsehub_cause_without_markers_stays_422() -> None:
    outer = with_cause(ParseError("outer"), LoginRequiredError("expired session"))
    assert classify_validation_error(outer) == 422


def test_self_cause_cycle_is_guarded() -> None:
    error = ParseError("login wall")
    error.__cause__ = error
    assert classify_validation_error(error) == 422


def test_mutual_cause_and_context_cycles_are_guarded() -> None:
    first, second = ParseError("a"), ParseError("b")
    first.__cause__ = second
    second.__cause__ = first
    assert classify_validation_error(first) == 422

    left, right = ParseError("c"), ParseError("d")
    left.__context__ = right
    right.__context__ = left
    assert classify_validation_error(left) == 422


def test_fallback_attempt_cycle_is_guarded() -> None:
    first, second = FallbackError([]), FallbackError([])
    first.attempts.append(FallbackAttempt("to-second", second))
    second.attempts.append(FallbackAttempt("to-first", first))
    assert classify_validation_error(first) == 422


@pytest.mark.parametrize(
    "error",
    [
        ParseError("login wall"),
        LoginRequiredError("expired session"),
        ContentUnavailableError("private content"),
        UnsupportedError("no video"),
        InvalidUrlError("invalid link"),
        DownloadError("download failed"),
        FallbackError([]),
        ContentUnavailableFallbackError([FallbackAttempt("login", LoginRequiredError("expired session"))]),
        with_cause(ParseError("无法获取帖子内容"), ThreadsAPIError("Threads GraphQL 返回非 JSON 响应(可能需要登录)")),
        with_cause(
            ParseError("无法获取帖子内容"), ThreadsAPIError("Threads GraphQL 返回错误: {'message': 'login wall'}")
        ),
        with_cause(ParseError("无法获取帖子内容"), ThreadsAPIError("Fetching Post metadata failed.")),
    ],
)
def test_remaining_parsehub_errors_map_to_422(error: BaseException) -> None:
    assert isinstance(error, ParseHubError)
    assert classify_validation_error(error) == 422


def test_parsehub_error_classification_uses_message_not_str_with_cookie() -> None:
    class LeakyCookie:
        def __str__(self) -> str:
            return "sessionid=HTTP Error 503 ProxyError getaddrinfo failed timed out"

    error = ParseError("login wall")
    error.cookie = LeakyCookie()
    assert "HTTP Error 503" in str(error)
    assert "HTTP Error 503" not in error.message
    assert classify_validation_error(error) == 422


@pytest.mark.parametrize(
    "factory",
    [
        lambda: RuntimeError("internal error"),
        lambda: ValueError("bad value"),
        lambda: KeyError("missing"),
    ],
)
def test_unexpected_non_parsehub_errors_map_to_503(factory: Callable[[], BaseException]) -> None:
    assert classify_validation_error(factory()) == 503


def test_transport_regex_is_case_insensitive() -> None:
    variants = ["proxy connection refused", "PROXY CONNECTION REFUSED", "Proxy Connection Refused"]
    for message in variants:
        assert classify_validation_error(ParseError(message)) == 503
