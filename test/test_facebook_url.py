import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
from parsehub.errors import InvalidUrlError, LoginRequiredError, ParseError, UnsupportedError
from parsehub.types import Platform

from core.platform_config import MaskedSecretStr
from services import ParseService
from services.cookie_health import CookieHealth
from services.facebook_url import (
    MAX_RESOLVE_HTML_BYTES,
    canonicalize_facebook_url,
    is_facebook_story_url,
    is_facebook_url,
    is_short_share_url,
    resolve_facebook_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/watch/?v=123",
        "https://www.facebook.com/watch?v=123",
        "https://m.facebook.com/watch/123/",
        "https://web.facebook.com/watch/?v=123",
        "https://mbasic.facebook.com/watch/?v=123",
        "https://www.facebook.com/reel/456",
        "https://facebook.com/share/v/abc/",
        "https://www.facebook.com/share/r/def/",
        "https://www.facebook.com/share/p/ghi/",
        "https://fb.watch/abc/",
        "https://fb.me/abc",
    ],
)
def test_static_classification_recognizes_facebook_forms(url: str) -> None:
    svc = ParseService()
    assert svc.classify(url) is Platform.FACEBOOK
    assert svc.classify(f"xem {url} nhé") is Platform.FACEBOOK
    assert svc.extract_candidate_urls(f"caption 😀 {url}") == [url]


def test_classification_recognizes_scheme_less_facebook_text() -> None:
    svc = ParseService()
    assert svc.classify("fb.watch/abc/") is Platform.FACEBOOK
    assert svc.classify("xem fb.watch/abc/ nha") is Platform.FACEBOOK
    assert svc.looks_like_facebook("xem https://fb.watch/abc/ nha") is True
    assert svc.looks_like_facebook("xem fb.watch/abc/ nha") is True
    assert svc.looks_like_facebook("https://www.tiktok.com/@u/video/1 facebook.com") is False
    assert svc.looks_like_facebook("https://www.tiktok.com/@u/video/1 https://fb.watch/abc/") is False
    assert svc.looks_like_facebook("https://example.com/not-supported https://fb.watch/abc/") is True
    assert svc.looks_like_facebook("https://example.com/not-facebook") is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://facebook.com/watch/12345/", "https://www.facebook.com/watch/?v=12345"),
        ("https://m.facebook.com/watch?v=12345&mibextid=x&__cft__=z", "https://www.facebook.com/watch/?v=12345"),
        ("https://www.facebook.com/watch/?v=12345", "https://www.facebook.com/watch/?v=12345"),
        ("https://www.facebook.com/watch/live/?v=12345", "https://www.facebook.com/watch/?v=12345"),
        ("https://www.facebook.com/watch/live?v=12345&story_fbid=99", "https://www.facebook.com/watch/?v=12345"),
        ("https://www.facebook.com/videos/12345/", "https://www.facebook.com/watch/?v=12345"),
        (
            "https://web.facebook.com/watch/?v=12345&fbid=99&rdid=x&fbclid=y",
            "https://www.facebook.com/watch/?v=12345",
        ),
        (
            "https://www.facebook.com/watch?v=12345&story_fbid=99",
            "https://www.facebook.com/watch/?v=12345",
        ),
        (
            "https://www.facebook.com/watch/?story_fbid=99&v=12345",
            "https://www.facebook.com/watch/?v=12345",
        ),
        ("https://mbasic.facebook.com/reel/456/?mibextid=x", "https://www.facebook.com/reel/456"),
        ("https://www.facebook.com/owner.name/videos/789?foo=bar", "https://www.facebook.com/owner.name/videos/789"),
        (
            "https://www.facebook.com/owner.name/videos/slug/789?foo=bar",
            "https://www.facebook.com/owner.name/videos/789",
        ),
        (
            "https://www.facebook.com/owner.name/posts/pfbid123?foo=bar",
            "https://www.facebook.com/owner.name/posts/pfbid123",
        ),
        (
            "https://m.facebook.com/video.php?v=12345&fref=nf",
            "https://www.facebook.com/watch/?v=12345",
        ),
        (
            "https://www.facebook.com/groups/42/posts/12345/",
            "https://www.facebook.com/groups/42/posts/12345",
        ),
        (
            "https://www.facebook.com/groups/42/posts/abcdef/12345/",
            "https://www.facebook.com/groups/42/posts/12345",
        ),
        (
            "https://www.facebook.com/permalink.php?story_fbid=111&id=222&rdid=x",
            "https://www.facebook.com/permalink.php?id=222&story_fbid=111",
        ),
        (
            "https://www.facebook.com/story.php?id=222&story_fbid=111",
            "https://www.facebook.com/story.php?id=222&story_fbid=111",
        ),
        ("https://www.facebook.com//reel//456/#frag", "https://www.facebook.com/reel/456"),
        ("https://www.facebook.com:443/reel/456/", "https://www.facebook.com/reel/456"),
    ],
)
def test_canonicalize_facebook_url(raw: str, expected: str) -> None:
    assert canonicalize_facebook_url(raw) == expected


def test_canonical_urls_distinguish_identity() -> None:
    assert canonicalize_facebook_url("https://www.facebook.com/watch/?v=1") != canonicalize_facebook_url(
        "https://www.facebook.com/watch/?v=2"
    )
    assert canonicalize_facebook_url(
        "https://www.facebook.com/story.php?story_fbid=1&id=10"
    ) != canonicalize_facebook_url("https://www.facebook.com/story.php?story_fbid=1&id=20")


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/",
        "https://www.facebook.com/login",
        "https://www.facebook.com/login.php",
        "https://www.facebook.com/checkpoint/123",
        "https://www.facebook.com/watch/?fbid=1",
        "https://www.facebook.com/watch/",
        "https://www.facebook.com/watch/live/",
        "https://www.facebook.com/watch/feed/",
        "https://www.facebook.com/reel/about",
        "https://www.facebook.com/page/posts/about",
        "https://www.facebook.com/groups/42/posts/not-hex/12345",
        "https://www.facebook.com/share/r/xyz/",
        "https://fb.watch/abc/",
    ],
)
def test_canonicalize_rejects_unresolved_or_invalid(url: str) -> None:
    with pytest.raises(InvalidUrlError):
        canonicalize_facebook_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/photo.php?fbid=1",
        "https://www.facebook.com/username/photos/123",
        "https://www.facebook.com/profile.php?id=1",
        "https://www.facebook.com/username",
    ],
)
def test_canonicalize_rejects_static_photo_or_profile(url: str) -> None:
    with pytest.raises(UnsupportedError):
        canonicalize_facebook_url(url)


def test_resolver_redirects_and_scopes_cookie_to_facebook_hosts() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append((url, request.headers.get("cookie")))
        if url == "https://fb.watch/abc/":
            return httpx.Response(302, headers={"location": "https://www.facebook.com/share/r/xyz/"}, request=request)
        if url == "https://www.facebook.com/share/r/xyz/":
            return httpx.Response(
                302, headers={"location": "https://m.facebook.com/reel/123/?mibextid=aaa"}, request=request
            )
        raise AssertionError(url)

    out = asyncio.run(
        resolve_facebook_url(
            "https://fb.watch/abc/",
            cookie="c_user=111111; xs=secretvalue123",
            transport=httpx.MockTransport(handler),
        )
    )
    assert out == "https://www.facebook.com/reel/123"
    assert [url for url, _ in seen] == ["https://fb.watch/abc/", "https://www.facebook.com/share/r/xyz/"]
    assert seen[0][1] is None
    assert seen[1][1] is not None and "c_user=111111" in seen[1][1]


def test_resolver_does_not_send_cookie_to_fb_me() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        if request.url.path == "/abc":
            return httpx.Response(302, headers={"location": "https://www.facebook.com/reel/321"}, request=request)
        raise AssertionError(request.url)

    out = asyncio.run(
        resolve_facebook_url(
            "https://fb.me/abc",
            cookie="c_user=111111; xs=secretvalue123",
            transport=httpx.MockTransport(handler),
        )
    )
    assert out == "https://www.facebook.com/reel/321"
    assert seen == [None]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<meta http-equiv="refresh" content="0; url=/watch/?v=555">', "https://www.facebook.com/watch/?v=555"),
        (
            '<link rel="canonical" href="https://www.facebook.com/reel/777?mibextid=x">',
            "https://www.facebook.com/reel/777",
        ),
        (
            '<meta property="og:url" content="https://m.facebook.com/watch/?v=888&rdid=z">',
            "https://www.facebook.com/watch/?v=888",
        ),
        (
            '<html><head><noscript><meta http-equiv="refresh" content="0; URL=/?_fb_noscript=1" /></noscript>'
            '<link rel="canonical" href="https://www.facebook.com/reel/999/" />'
            '<meta property="og:url" content="https://www.facebook.com/reel/999/" /></head></html>',
            "https://www.facebook.com/reel/999",
        ),
        (
            '<html><head><noscript><link rel="canonical" href="https://www.facebook.com/reel/111/" />'
            '<meta property="og:url" content="https://www.facebook.com/reel/222/" /></noscript>'
            '<meta property="og:url" content="https://www.facebook.com/reel/999/" /></head></html>',
            "https://www.facebook.com/reel/999",
        ),
        (
            '<html><head><noscript><link rel="canonical" href="https://www.facebook.com/reel/111/" />'
            '</head><body><meta http-equiv="refresh" content="0; url=/watch/?v=333" /></body></html>',
            "https://www.facebook.com/watch/?v=333",
        ),
    ],
)
def test_resolver_follows_html_targets(html: str, expected: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html, request=request)

    out = asyncio.run(
        resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
    )
    assert out == expected


def test_resolver_rejects_external_html_target() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<link rel="canonical" href="https://example.com/watch/?v=1">',
            request=request,
        )

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )


def test_resolver_rejects_redirect_loop() -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if request.url.path.endswith("/a/"):
            return httpx.Response(302, headers={"location": "https://www.facebook.com/share/p/b/"}, request=request)
        return httpx.Response(302, headers={"location": "https://www.facebook.com/share/p/a/"}, request=request)

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/p/a/", transport=httpx.MockTransport(handler))
        )
    assert count == 2


def _chain_transport(redirects: int) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        index = int(request.url.path.strip("/").split("/")[-1])
        if index < redirects:
            return httpx.Response(
                302, headers={"location": f"https://www.facebook.com/share/p/{index + 1}/"}, request=request
            )
        return httpx.Response(
            302, headers={"location": "https://www.facebook.com/watch/?v=999"}, request=request
        )

    return httpx.MockTransport(handler)


def test_resolver_allows_five_hops() -> None:
    out = asyncio.run(
        resolve_facebook_url("https://www.facebook.com/share/p/0/", transport=_chain_transport(4))
    )
    assert out == "https://www.facebook.com/watch/?v=999"


def test_resolver_rejects_six_hops() -> None:
    with pytest.raises(InvalidUrlError):
        asyncio.run(resolve_facebook_url("https://www.facebook.com/share/p/0/", transport=_chain_transport(5)))


def test_resolver_rejects_non_facebook_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/video"}, request=request)

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )


def test_resolver_rejects_unresolved_target() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"location": "https://www.facebook.com/help/12345"}, request=request
        )

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )


def test_direct_content_url_skips_network() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be used for direct content URLs")

    out = asyncio.run(
        resolve_facebook_url(
            "https://m.facebook.com/watch/?v=123",
            transport=httpx.MockTransport(handler),
        )
    )
    assert out == "https://www.facebook.com/watch/?v=123"


def test_short_share_detection() -> None:
    assert is_short_share_url("https://fb.watch/abc/") is True
    assert is_short_share_url("https://fb.me/abc") is True
    assert is_short_share_url("https://fb.watch/") is False
    assert is_short_share_url("https://fb.me/") is False
    assert is_short_share_url("https://www.facebook.com/share/r/abc/") is True
    assert is_short_share_url("https://www.facebook.com/watch/?v=1") is False
    assert is_short_share_url("https://vt.tiktok.com/abc/") is False


def test_resolver_rejects_bare_fb_watch_root_without_network() -> None:
    with pytest.raises(InvalidUrlError):
        asyncio.run(resolve_facebook_url("https://fb.watch/"))


def test_facade_get_raw_url_uses_facebook_cookie_and_parser_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_resolver(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        captured.update(url=url, cookie=cookie, proxy=proxy)
        return "https://www.facebook.com/watch/?v=1"

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            captured["cookie_pid"] = platform_id
            return MaskedSecretStr("c_user=123456; xs=abcdef")

        def roll_parser_proxy(self, platform_id: str) -> str:
            captured["proxy_pid"] = platform_id
            return "http://alice:pass@proxy.example:8080"

    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolver)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    out = asyncio.run(svc.get_raw_url("https://fb.watch/abc/"))
    assert out == "https://www.facebook.com/watch/?v=1"
    assert captured["url"] == "https://fb.watch/abc/"
    assert captured["cookie"] == "c_user=123456; xs=abcdef"
    assert captured["cookie_pid"] == "facebook"
    assert captured["proxy"] == "http://alice:pass@proxy.example:8080"
    assert captured["proxy_pid"] == "facebook"


def test_facade_get_raw_url_normalizes_facebook_share_text(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_resolver(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        captured.update(url=url, cookie=cookie, proxy=proxy)
        return "https://www.facebook.com/watch/?v=1"

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            return MaskedSecretStr("c_user=123456; xs=abcdef")

        def roll_parser_proxy(self, platform_id: str) -> str:
            return "http://alice:pass@proxy.example:8080"

    svc = ParseService()
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolver)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    out = asyncio.run(svc.get_raw_url("@Bot https://fb.watch/abc/ xem ngay!"))
    assert out == "https://www.facebook.com/watch/?v=1"
    assert captured["url"] == "https://fb.watch/abc/"
    asyncio.run(svc.get_raw_url("@Bot fb.watch/abc/ xem ngay!"))
    assert captured["url"] == "fb.watch/abc/"


def test_facade_parse_routes_facebook_share_text_to_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []

    async def fake_parse_facebook(url: str) -> object:
        captured.append(url)
        return object()

    svc = ParseService()
    monkeypatch.setattr(svc, "_parse_facebook", fake_parse_facebook)
    asyncio.run(svc.parse("@Bot https://fb.watch/abc/ xem ngay!"))
    asyncio.run(svc.parse("@Bot fb.watch/abc/ xem ngay!"))
    asyncio.run(svc.parse("@Bot www.facebook.com/watch?v=12345 xem ngay!"))
    assert captured == [
        "https://fb.watch/abc/",
        "fb.watch/abc/",
        "www.facebook.com/watch?v=12345",
    ]


def test_facade_schemeless_non_facebook_share_text_not_hijacked(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver_calls: list[str] = []

    async def fake_resolver(url: str, **kwargs: object) -> str:
        resolver_calls.append(url)
        return "https://www.facebook.com/watch/?v=1"

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.TIKTOK

        async def get_raw_url(self, url: str, proxy: str | None = None, clean_all: bool = True) -> str:
            return "https://www.tiktok.com/@u/video/1"

    class FakeCfg:
        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolver)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    out = asyncio.run(
        svc.get_raw_url("@Bot www.tiktok.com/@u/video/1 facebook.com.evil.com/foo")
    )
    assert out == "https://www.tiktok.com/@u/video/1"
    assert resolver_calls == []


def test_facade_get_raw_url_non_facebook_uses_first_supported_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str | None, bool]] = []

    class FakeParser:
        def get_platform(self, text: str) -> Platform | None:
            return Platform.XHS if "xiaohongshu.com" in text else None

        async def get_raw_url(self, url: str, proxy: str | None = None, clean_all: bool = True) -> str:
            captured.append((url, proxy, clean_all))
            return url

    class FakeCfg:
        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    target = "https://www.xiaohongshu.com/explore/abc123?xsec_token=tok"
    out = asyncio.run(svc.get_raw_url(f"@Bot https://example.com/blog {target}"))
    assert out == target
    assert captured == [(target, None, True)]


def test_facade_parse_non_facebook_uses_first_supported_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []

    class FakeParser:
        def get_platform(self, text: str) -> Platform | None:
            return Platform.INSTAGRAM if "instagram.com" in text else None

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            captured.append(url)
            return SimpleNamespace(fallback_errors=[])

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> None:
            return None

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    target = "https://www.instagram.com/reel/ABC123/"
    result = asyncio.run(svc.parse(f"t.me/channel {target}"))
    assert result.fallback_errors == []
    assert captured == [target]


def test_facade_test_cookie_non_facebook_uses_first_supported_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str | None]] = []

    class FakeParser:
        def get_platform(self, text: str) -> Platform | None:
            return Platform.INSTAGRAM if "instagram.com" in text else None

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            captured.append((url, cookie))
            return SimpleNamespace(fallback_errors=[])

    class FakeCfg:
        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    target = "https://www.instagram.com/reel/ABC123/"
    asyncio.run(svc.test_cookie(f"t.me/channel {target}", "supplied-token"))
    assert captured == [(target, "supplied-token")]


@pytest.mark.parametrize(
    "url",
    [
        "https://vt.tiktok.com/abc/",
        "https://v.douyin.com/iAbCdEf/",
        "https://www.iesdouyin.com/share/video/123/",
        "http://xhslink.com/a/abc123",
        "https://www.instagram.com/share/reel/abc/",
    ],
)
def test_facade_non_facebook_short_link_bypasses_facebook_resolver(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    calls: list[str] = []

    async def fake_resolver(*args: object, **kwargs: object) -> str:
        calls.append("resolver")
        return "https://www.facebook.com/watch/?v=1"

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.TIKTOK

        async def get_raw_url(self, target: str, proxy: str | None = None, clean_all: bool = True) -> str:
            calls.append("parsehub")
            return target

    class FakeCfg:
        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolver)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    out = asyncio.run(svc.get_raw_url(url))
    assert out == url
    assert calls == ["parsehub"]


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_resolver_maps_transient_statuses_to_parse_error(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, request=request)

    with pytest.raises(ParseError) as exc_info:
        asyncio.run(resolve_facebook_url("https://fb.watch/abc/", transport=httpx.MockTransport(handler)))
    assert not isinstance(exc_info.value, InvalidUrlError)


def test_resolver_maps_network_error_to_parse_error_and_404_to_invalid() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    with pytest.raises(ParseError) as exc_info:
        asyncio.run(resolve_facebook_url("https://fb.watch/abc/", transport=httpx.MockTransport(timeout_handler)))
    assert not isinstance(exc_info.value, InvalidUrlError)

    def not_found_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    with pytest.raises(InvalidUrlError):
        asyncio.run(resolve_facebook_url("https://fb.watch/abc/", transport=httpx.MockTransport(not_found_handler)))


def test_resolver_rejects_malformed_json_cookie_as_parse_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be called for malformed cookie")

    with pytest.raises(ParseError) as exc_info:
        asyncio.run(
            resolve_facebook_url(
                "https://fb.watch/abc/",
                cookie="{malformed-json}",
                transport=httpx.MockTransport(handler),
            )
        )
    assert not isinstance(exc_info.value, InvalidUrlError)


class _CountingByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.chunks_read = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "content_type",
    ["application/octet-stream", "video/mp4", "application/json", ""],
)
def test_resolver_rejects_non_html_without_reading_body(content_type: str) -> None:
    stream = _CountingByteStream([b"<html><meta property='og:url' content='https://www.facebook.com/reel/1'></html>"])

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": content_type} if content_type else {}
        return httpx.Response(200, headers=headers, stream=stream, request=request)

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )
    assert stream.chunks_read == 0
    assert stream.closed is True


def test_resolver_accepts_xhtml_content_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/xhtml+xml; charset=utf-8"},
            text='<meta property="og:url" content="https://www.facebook.com/reel/555">',
            request=request,
        )

    out = asyncio.run(
        resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
    )
    assert out == "https://www.facebook.com/reel/555"


def test_resolver_aborts_oversized_content_length_before_reading() -> None:
    stream = _CountingByteStream([b"x" * 1024])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "text/html; charset=utf-8",
                "content-length": str(MAX_RESOLVE_HTML_BYTES + 1),
            },
            stream=stream,
            request=request,
        )

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )
    assert stream.chunks_read == 0
    assert stream.closed is True


def test_resolver_aborts_oversized_stream_early() -> None:
    chunk_size = 64 * 1024
    total_chunks = (MAX_RESOLVE_HTML_BYTES // chunk_size) + 20
    stream = _CountingByteStream([b"a" * chunk_size for _ in range(total_chunks)])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            stream=stream,
            request=request,
        )

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )
    assert stream.chunks_read == (MAX_RESOLVE_HTML_BYTES // chunk_size) + 1
    assert stream.chunks_read < total_chunks
    assert stream.closed is True


@pytest.mark.parametrize(
    "target",
    [
        "https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Freel%2F1",
        "https://m.facebook.com/login.php?next=https%3A%2F%2Fwww.facebook.com%2Freel%2F1",
        "https://www.facebook.com/login/device-based/regular/login/",
        "https://www.facebook.com/checkpoint/123456/",
    ],
)
def test_resolver_login_or_checkpoint_redirect_raises_login_required(target: str) -> None:
    cookie_str = "c_user=111111; xs=secretvalue123"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": target}, request=request)

    with pytest.raises(LoginRequiredError) as exc_with_cookie:
        asyncio.run(
            resolve_facebook_url(
                "https://www.facebook.com/share/v/abc/",
                cookie=cookie_str,
                transport=httpx.MockTransport(handler),
            )
        )
    assert exc_with_cookie.value.cookie is not None
    assert exc_with_cookie.value.cookie.get_value() == {"c_user": "111111", "xs": "secretvalue123"}

    with pytest.raises(LoginRequiredError) as exc_without_cookie:
        asyncio.run(
            resolve_facebook_url(
                "https://www.facebook.com/share/v/abc/",
                transport=httpx.MockTransport(handler),
            )
        )
    assert exc_without_cookie.value.cookie is None


def test_resolver_login_wall_og_url_raises_login_required() -> None:
    cookie_str = "c_user=111111; xs=secretvalue123"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<meta property="og:url" content="https://www.facebook.com/login.php?next=%2Fwatch%2F%3Fv%3D1">',
            request=request,
        )

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            resolve_facebook_url(
                "https://www.facebook.com/share/v/abc/",
                cookie=cookie_str,
                transport=httpx.MockTransport(handler),
            )
        )
    assert exc_info.value.cookie is not None
    assert exc_info.value.cookie.get_value() == {"c_user": "111111", "xs": "secretvalue123"}


@pytest.mark.parametrize(
    "direct_url",
    [
        "https://www.facebook.com/login",
        "https://www.facebook.com/login/?next=foo",
        "https://www.facebook.com/login.php",
        "https://www.facebook.com/login/device-based/regular/login/",
        "https://www.facebook.com/checkpoint/123",
    ],
)
def test_direct_login_or_checkpoint_url_stays_invalid(direct_url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be called for direct login URLs")

    with pytest.raises(InvalidUrlError) as exc_info:
        asyncio.run(resolve_facebook_url(direct_url, cookie="c_user=1; xs=2", transport=httpx.MockTransport(handler)))
    assert not isinstance(exc_info.value, LoginRequiredError)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.facebook.com/reel/123?v=abc&story_fbid=999&id=1", "https://www.facebook.com/reel/123"),
        ("https://www.facebook.com/reels/123?v=abc&story_fbid=999", "https://www.facebook.com/reel/123"),
        ("https://www.facebook.com/videos/123?fbid=99&set=10&id=20", "https://www.facebook.com/watch/?v=123"),
        ("https://www.facebook.com/watch/?v=123&v=123&fbid=99&set=10", "https://www.facebook.com/watch/?v=123"),
        ("https://www.facebook.com/owner/videos/789?v=1&story_fbid=2", "https://www.facebook.com/owner/videos/789"),
        ("https://www.facebook.com/owner/posts/pfbid123?v=1&id=2", "https://www.facebook.com/owner/posts/pfbid123"),
        ("https://www.facebook.com/groups/42/posts/12345?v=1&fbid=2", "https://www.facebook.com/groups/42/posts/12345"),
        (
            "https://www.facebook.com/story.php?story_fbid=111&story_fbid=111&id=222&id=222&v=999&fbid=888",
            "https://www.facebook.com/story.php?id=222&story_fbid=111",
        ),
    ],
)
def test_canonicalize_strips_extraneous_and_deduplicates_identity_params(raw: str, expected: str) -> None:
    assert canonicalize_facebook_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.facebook.com/watch?v=123&v=garbage",
        "https://www.facebook.com/watch?v=123&v=456",
        "https://www.facebook.com/video.php?v=123&v=456",
        "https://www.facebook.com/story.php?story_fbid=111&story_fbid=999&id=222",
        "https://www.facebook.com/permalink.php?story_fbid=111&id=222&id=333",
    ],
)
def test_canonicalize_rejects_conflicting_duplicate_identity_params(raw: str) -> None:
    with pytest.raises(InvalidUrlError):
        canonicalize_facebook_url(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://touch.facebook.com/watch/?v=12345", "https://www.facebook.com/watch/?v=12345"),
        ("https://vi-vn.facebook.com/reel/456/", "https://www.facebook.com/reel/456"),
        ("https://en-gb.facebook.com/reels/789/?mibextid=x", "https://www.facebook.com/reel/789"),
        ("https://fr.facebook.com/watch/12345/", "https://www.facebook.com/watch/?v=12345"),
        ("https://www.facebook.com/reels/456", "https://www.facebook.com/reel/456"),
    ],
)
def test_canonicalize_accepts_locale_mobile_hosts_and_plural_reels(raw: str, expected: str) -> None:
    assert is_facebook_url(raw) is True
    assert ParseService().classify(raw) is Platform.FACEBOOK
    assert canonicalize_facebook_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com",
        "https://l.facebook.com/watch/?v=123",
        "https://lm.facebook.com/watch/?v=123",
        "https://ad.facebook.com/watch/?v=123",
        "https://dl.facebook.com/watch/?v=123",
        "https://fb.facebook.com/watch/?v=123",
        "https://xx-yy.facebook.com/reel/123",
        "https://developers.facebook.com/watch/?v=123",
        "https://graph.facebook.com/reel/123",
        "https://a.b.facebook.com/reel/123",
        "https://www.facebook.com/reels/",
        "https://www.facebook.com/reels/about",
    ],
)
def test_rejects_link_shim_non_web_subdomains_and_invalid_reels(bad_url: str) -> None:
    with pytest.raises(InvalidUrlError):
        canonicalize_facebook_url(bad_url)


@pytest.mark.parametrize(
    "shim_url",
    [
        "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com",
        "https://lm.facebook.com/l.php?u=https%3A%2F%2Fexample.com",
        "https://ad.facebook.com/watch/?v=123",
        "https://xx-yy.facebook.com/reel/123",
        "https://developers.facebook.com/docs/",
    ],
)
def test_is_facebook_url_and_resolver_reject_link_shim_and_non_web_hosts(shim_url: str) -> None:
    assert is_facebook_url(shim_url) is False

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": shim_url}, request=request)

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
        )


def test_resolver_falls_back_to_utf8_on_unknown_charset() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=bogus"},
            content=b'<meta property="og:url" content="https://www.facebook.com/reel/555">',
            request=request,
        )

    out = asyncio.run(
        resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(handler))
    )
    assert out == "https://www.facebook.com/reel/555"


def test_resolver_fb_watch_login_redirect_does_not_blame_unsent_cookie() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("cookie") is None
        return httpx.Response(
            302,
            headers={"location": "https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Freel%2F1"},
            request=request,
        )

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            resolve_facebook_url(
                "https://fb.watch/abc/",
                cookie="c_user=111111; xs=secretvalue123",
                transport=httpx.MockTransport(handler),
            )
        )
    assert exc_info.value.cookie is None


def test_resolver_checkpoint_prefix_boundary_not_login_wall() -> None:
    def video_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "https://www.facebook.com/checkpointfoo/videos/123"},
            request=request,
        )

    out = asyncio.run(
        resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(video_handler))
    )
    assert out == "https://www.facebook.com/checkpointfoo/videos/123"

    def root_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "https://www.facebook.com/checkpointfoo"},
            request=request,
        )

    with pytest.raises(UnsupportedError) as exc_info:
        asyncio.run(
            resolve_facebook_url("https://www.facebook.com/share/v/abc/", transport=httpx.MockTransport(root_handler))
        )
    assert not isinstance(exc_info.value, LoginRequiredError)

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://www.facebook.com/stories/100012345678901/UzpfST123AbC==/?view_single=1&mibextid=x&v=1&story_fbid=2",
            "https://www.facebook.com/stories/100012345678901/UzpfST123AbC==",
        ),
        (
            "https://m.facebook.com/stories/my.page_slug-1/S:_I100012345678901:987654321?bucket_count=5",
            "https://www.facebook.com/stories/my.page_slug-1/S:_I100012345678901:987654321",
        ),
        (
            "https://touch.facebook.com/stories/100012345678901/AbCdEfGh_123-456/",
            "https://www.facebook.com/stories/100012345678901/AbCdEfGh_123-456",
        ),
        (
            "https://vi-vn.facebook.com/stories/Meta/UzpfSV8xMjM0NTY3ODk6OTg3NjU0MzIx?foo=bar",
            "https://www.facebook.com/stories/Meta/UzpfSV8xMjM0NTY3ODk6OTg3NjU0MzIx",
        ),
        (
            "https://en-gb.facebook.com/stories/10001/UzpfST123%3D%3D#frag",
            "https://www.facebook.com/stories/10001/UzpfST123%3D%3D",
        ),
    ],
)
def test_canonicalize_facebook_story_url(raw: str, expected: str) -> None:
    assert is_facebook_url(raw) is True
    assert is_facebook_story_url(raw) is True
    assert canonicalize_facebook_url(raw) == expected
    assert is_facebook_story_url(expected) is True


def test_canonicalize_story_preserves_exact_token_case() -> None:
    upper = canonicalize_facebook_url("https://www.facebook.com/stories/10001/AbCdEf")
    lower = canonicalize_facebook_url("https://www.facebook.com/stories/10001/abcdef")
    assert upper == "https://www.facebook.com/stories/10001/AbCdEf"
    assert lower == "https://www.facebook.com/stories/10001/abcdef"
    assert upper != lower


@pytest.mark.parametrize(
    "bad_story_url",
    [
        "https://www.facebook.com/stories/",
        "https://www.facebook.com/stories/100012345678901",
        "https://www.facebook.com/stories/100012345678901/",
        "https://www.facebook.com/stories/my.page_slug/",
        "https://www.facebook.com/stories/100012345678901/token/extra",
        "https://www.facebook.com/stories/../12345",
        "https://www.facebook.com/stories/10001/..",
        "https://l.facebook.com/stories/10001/UzpfST123==",
        "https://lm.facebook.com/stories/10001/UzpfST123==",
        "https://developers.facebook.com/stories/10001/UzpfST123==",
        "https://xx-yy.facebook.com/stories/10001/UzpfST123==",
    ],
)
def test_canonicalize_rejects_invalid_story_urls(bad_story_url: str) -> None:
    assert is_facebook_story_url(bad_story_url) is False
    with pytest.raises(InvalidUrlError):
        canonicalize_facebook_url(bad_story_url)


def test_story_php_remains_excluded_from_stories() -> None:
    url = "https://www.facebook.com/story.php?story_fbid=111&id=222"
    assert is_facebook_story_url(url) is False
    assert canonicalize_facebook_url(url) == "https://www.facebook.com/story.php?id=222&story_fbid=111"


def test_resolver_resolves_share_link_to_canonical_story() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={
                "location": "https://m.facebook.com/stories/100012345678901/UzpfST123AbC==/?view_single=1&mibextid=z"
            },
            request=request,
        )

    out = asyncio.run(
        resolve_facebook_url(
            "https://www.facebook.com/share/s/abc123/",
            cookie="c_user=111111; xs=secretvalue123",
            transport=httpx.MockTransport(handler),
        )
    )
    assert out == "https://www.facebook.com/stories/100012345678901/UzpfST123AbC=="
    assert is_facebook_story_url(out) is True

