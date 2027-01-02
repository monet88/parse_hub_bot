import re
import subprocess
from typing import Literal, Self

import httpx
from parsehub import ParseHub, Platform
from parsehub.errors import InvalidUrlError, LoginRequiredError, ParseHubError, UnsupportedError
from parsehub.types import (
    AnyParseResult,
    ContentUnavailableError,
    FallbackAttempt,
)
from parsehub.utils.helpers import SecretCookie

from core import pl_cfg
from core.platforms import SHOPEE, AnyPlatform
from log import logger
from utils.parsehub_speed import configure_parsehub_speed
from utils.redaction import redact_error, redact_secrets

from .cookie_health import cookie_health
from .facebook_photo_post import (
    FacebookVideoOnlyPostError,
    is_facebook_post_url,
    parse_facebook_photo_post,
)
from .facebook_story import parse_facebook_story
from .facebook_story import probe_facebook_session as _probe_facebook_session
from .facebook_url import (
    canonicalize_facebook_url,
    is_facebook_story_url,
    is_facebook_url,
    is_short_share_url,
    resolve_facebook_url,
)
from .facebook_video import parse_facebook_video
from .instagram_story import (
    parse_instagram_story,
    validate_instagram_story_cookie,
)
from .instagram_story import probe_instagram_session as _probe_instagram_session
from .instagram_url import canonicalize_instagram_story_url, is_instagram_story_url
from .shopee_video import is_shopee_url, parse_shopee_video, resolve_shopee_url
from .threads_session import probe_threads_session as _probe_threads_session
from .tiktok_fallback import parse_tiktok_fallback

logger = logger.bind(name="ParseService")

# ASCII URL characters only: share text often appends CJK punctuation, captions
# or emoji directly after the link without a separating space. Exclude wrapper
# punctuation so markdown-style [url](url) text yields usable candidate tokens.
_URL_CHARS = r"A-Za-z0-9\-._~:/?#\[\]@!$&*+,;=%"
_CANDIDATE_URL_RE = re.compile(
    rf"(?i)(?:https?://[{_URL_CHARS}]+|"
    rf"(?<![a-z0-9._@/-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{{2,}}(?::\d+)?"
    rf"/(?=[{_URL_CHARS}]*[a-z0-9])[{_URL_CHARS}]+)"
)
_TRAILING_PUNCTUATION = ".,;:!?'`)}>"

_TRANSIENT_TYPES = (TimeoutError, OSError, subprocess.SubprocessError, httpx.HTTPError)
_HTTP_503_RE = re.compile(r"(?i)\bHTTP(?:\s+Error)?\s+(?:407|429|5\d{2})\b")
_HTTP_4XX_RE = re.compile(r"(?i)\bHTTP(?:\s+Error)?\s+(?!407\b|429\b)4\d{2}\b")
_TRANSPORT_503_RE = re.compile(  # verified vs yt_dlp/networking/{_requests,_urllib,_curlcffi,_helper}.py & socks.py
    r"(?i)(?:\b(?:ProxyError|SSLError|CertificateVerifyError|TransportError|IncompleteRead|"
    r"ConnectTimeoutError|ReadTimeoutError|MaxRetryError|NewConnectionError|NameResolutionError|"
    r"URLError|CurlError)\b|curl:\s*\(\d+\)|tunnel connection failed|"
    r"\b(?:proxy\s+(?:error|fail\w*|connection|server|refused|unreachable|auth\w*)|connect to proxy)\b|"
    r"\bsocks[45]?\b.*?\b(?:error|fail\w*|reject\w*|unreachable|refused)\b|"
    r"\b(?:timed?\s*out|(?:socket|connect(?:ion)?|read|request|network|ssl|tls)\s+timeout)\b|"
    r"getaddrinfo failed|name or service not known|temporary failure in name resolution|"
    r"nodename nor servname|no address associated with hostname|failed to resolve|"
    r"\bdns\s+(?:error|fail\w*|lookup|resolution)\b|network is unreachable|no route to host|"
    r"host is unreachable|connection (?:refused|reset|aborted|closed)|remote end closed connection|"
    r"unexpected eof|error reading response|\bSSL:\s*[A-Z0-9_]+|\bTLS(?:/SSL)?\s+(?:handshake|connect|error))"
)


def classify_validation_error(exc: BaseException) -> Literal[422, 503]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, _TRANSIENT_TYPES):
            return 503
        msg = cur.message if isinstance(cur, ParseHubError) else str(cur)
        if _HTTP_503_RE.search(msg) or (not _HTTP_4XX_RE.search(msg) and _TRANSPORT_503_RE.search(msg)):
            return 503
        for att in getattr(cur, "attempts", ()) or ():
            if isinstance(err := getattr(att, "error", None), BaseException):
                stack.append(err)
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        elif not cur.__suppress_context__ and cur.__context__ is not None:
            stack.append(cur.__context__)
    return 422 if isinstance(exc, ParseHubError) else 503


def _trim_url(url: str) -> str:
    """Strip trailing punctuation and unmatched closing brackets while keeping params like __cft__[0]."""
    while url:
        stripped = url.rstrip(_TRAILING_PUNCTUATION)
        if stripped != url:
            url = stripped
            continue
        if url.endswith("]") and url.count("]") > url.count("["):
            url = url[:-1]
            continue
        break
    return url


def extract_url_candidates(text: str | None) -> list[str]:
    """Extract HTTP(S) and scheme-less URL candidates in order, deduplicated."""
    urls: list[str] = []
    seen: set[str] = set()
    for match in _CANDIDATE_URL_RE.finditer(text or ""):
        url = _trim_url(match.group(0))
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _used_cookie(e: BaseException) -> bool:
    return isinstance(e, ParseHubError) and bool(getattr(e, "cookie", None))


def _cookie_failure(pr: AnyParseResult) -> FallbackAttempt | None:
    return next((a for a in pr.fallback_errors if _used_cookie(a.error)), None)


class ParseService:
    _instance: Self | None = None
    parser: ParseHub

    def __new__(cls) -> Self:
        if cls._instance is None:
            configure_parsehub_speed()
            instance = super().__new__(cls)
            instance.parser = ParseHub()
            cls._instance = instance
        return cls._instance

    def get_platform(self, url: str) -> AnyPlatform:
        p = self.classify(url)
        if not p:
            raise ValueError("不支持的平台")
        return p

    def classify(self, text: str | None) -> AnyPlatform | None:
        """Static, network-free platform classification for a Candidate URL or Share text."""
        match = self._first_supported_candidate(text)
        return match[0] if match else None

    def _classify_url(self, url: str) -> AnyPlatform | None:
        if is_facebook_url(url):
            return Platform.FACEBOOK
        if is_instagram_story_url(url):
            return Platform.INSTAGRAM
        if is_shopee_url(url):
            return SHOPEE
        platform = self.parser.get_platform(url)
        return None if platform is Platform.FACEBOOK else platform

    def _bare_identifier_candidate(self, text: str) -> tuple[AnyPlatform, str] | None:
        """Preserve non-URL ParseHub identifiers such as bare Bilibili BV codes."""
        candidate = text.strip()
        if not candidate or any(ch.isspace() or ch in "/.:" for ch in candidate):
            return None
        platform = self._classify_url(candidate)
        return (platform, candidate) if platform is not None else None

    def _first_supported_candidate(self, text: str | None) -> tuple[AnyPlatform, str] | None:
        if not text:
            return None
        for url in extract_url_candidates(text):
            if platform := self._classify_url(url):
                return platform, url
        return self._bare_identifier_candidate(text)

    def is_facebook(self, url: str | None) -> bool:
        return is_facebook_url(url)

    def looks_like_facebook(self, text: str | None) -> bool:
        return self.classify(text) is Platform.FACEBOOK

    def looks_like_shopee(self, text: str | None) -> bool:
        return self.classify(text) == SHOPEE

    def is_instagram_story(self, url: str | None) -> bool:
        return is_instagram_story_url(url)

    def extract_candidate_urls(self, text: str | None, limit: int = 10) -> list[str]:
        """Extract deduplicated, supported Candidate URLs from Share text in order."""
        if not text:
            return []
        urls = [url for url in extract_url_candidates(text) if self._classify_url(url)][:limit]
        if urls:
            return urls
        if match := self._bare_identifier_candidate(text):
            return [match[1]]
        return []

    async def parse(self, url: str) -> AnyParseResult:
        match = self._first_supported_candidate(url)
        if match is None:
            raise ValueError("不支持的平台")
        p, candidate_url = match
        logger.debug(f"开始解析 {candidate_url}")
        if p is Platform.FACEBOOK:
            return await self._parse_facebook(candidate_url)
        if p is Platform.INSTAGRAM and is_instagram_story_url(candidate_url):
            return await self._parse_instagram_story(candidate_url)
        if p == SHOPEE:
            return await self._parse_shopee(candidate_url)

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            cookie = pl_cfg.roll_cookie(p.id)
            cookie_value = cookie.get_secret_value() if cookie else None
            proxy = pl_cfg.roll_parser_proxy(p.id)
            try:
                logger.debug(
                    redact_secrets(
                        f"使用配置: proxy={proxy}, cookie={'configured' if cookie_value else 'none'}, "
                        f"attempt={attempt}/{max_retries}",
                        [cookie_value] if cookie_value else [],
                    )
                )
                pr = await self.parser.parse(candidate_url, cookie=cookie_value, proxy=proxy)
                logger.debug(f"解析完成: {pr}")
                if pr.fallback_errors:
                    extras = [cookie_value] if cookie_value else []
                    logger.warning(
                        "解析成功, 但前面的回退层失败: "
                        + "; ".join(f"{a.name}: {redact_error(a.error, extras)}" for a in pr.fallback_errors)
                    )
                if cookie_value:
                    if failed := _cookie_failure(pr):
                        cookie_health.record_failure(p.id, cookie_value, failed.error, candidate_url)
                    else:
                        cookie_health.record_success(cookie_value, platform_id=p.id)
                return pr
            except Exception as e:
                logger.warning(
                    redact_secrets(
                        f"解析失败, attempt={attempt}/{max_retries}, err={e}",
                        [cookie_value] if cookie_value else [],
                    )
                )
                if cookie_value and _used_cookie(e):
                    cookie_health.record_failure(p.id, cookie_value, e, candidate_url)
                elif not cookie_value and isinstance(e, LoginRequiredError):
                    cookie_health.record_failed_url(p.id, candidate_url)
                if p is Platform.TIKTOK and isinstance(e, ContentUnavailableError):
                    try:
                        return await parse_tiktok_fallback(candidate_url, proxy=proxy)
                    except Exception as fallback_err:
                        logger.warning(
                            f"TikTok 备用解析失败: {redact_error(fallback_err, [cookie_value] if cookie_value else ())}"
                        )
                if (
                    isinstance(e, (ContentUnavailableError, UnsupportedError, InvalidUrlError))
                    or (not cookie_value and isinstance(e, LoginRequiredError))
                    or attempt >= max_retries
                ):
                    raise
        raise

    async def _parse_facebook_video_with_fallback(
        self,
        url: str,
        *,
        cookie: str | None,
        proxy: str | None,
        allow_cookieless_fallback: bool,
    ) -> AnyParseResult:
        try:
            return await parse_facebook_video(url, cookie=cookie, proxy=proxy)
        except UnsupportedError as exc:
            # Facebook serves a newer Relay schema to some logged-in sessions that omits
            # legacy video fields yt-dlp expects; retry cookieless once for public videos.
            if not cookie or not allow_cookieless_fallback:
                raise
            try:
                return await parse_facebook_video(url, cookie=None, proxy=proxy)
            except Exception:
                raise exc from None

    async def _parse_facebook_canonical(
        self,
        canonical: str,
        *,
        cookie: str | None,
        proxy: str | None,
        allow_cookieless_fallback: bool = True,
    ) -> AnyParseResult:
        if is_facebook_story_url(canonical):
            return await parse_facebook_story(canonical, cookie=cookie, proxy=proxy)
        if is_facebook_post_url(canonical):
            try:
                return await parse_facebook_photo_post(canonical, cookie=cookie, proxy=proxy)
            except FacebookVideoOnlyPostError as video_only:
                # yt-dlp can surface unrelated feed videos for photo posts and drops formats on
                # some story.php wrappers; prefer the SSR Story's direct reel/video URL when unique.
                return await self._parse_facebook_video_with_fallback(
                    video_only.video_url or canonical,
                    cookie=cookie,
                    proxy=proxy,
                    allow_cookieless_fallback=allow_cookieless_fallback,
                )
        return await self._parse_facebook_video_with_fallback(
            canonical,
            cookie=cookie,
            proxy=proxy,
            allow_cookieless_fallback=allow_cookieless_fallback,
        )

    async def _parse_facebook(self, url: str) -> AnyParseResult:
        logger.debug(f"开始解析 Facebook: {url}")
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            cookie = pl_cfg.roll_cookie("facebook")
            cookie_value = cookie.get_secret_value() if cookie else None
            proxy = pl_cfg.roll_parser_proxy("facebook")
            try:
                if is_short_share_url(url):
                    canonical = await resolve_facebook_url(url, cookie=cookie_value, proxy=proxy)
                else:
                    canonical = canonicalize_facebook_url(url)
                result = await self._parse_facebook_canonical(canonical, cookie=cookie_value, proxy=proxy)
                result.platform = Platform.FACEBOOK
                result.raw_url = canonical
                return result
            except Exception as e:
                logger.warning(
                    redact_secrets(
                        f"Facebook 解析失败, attempt={attempt}/{max_retries}, err={e}",
                        [cookie_value] if cookie_value else [],
                    )
                )
                if cookie_value and _used_cookie(e):
                    cookie_health.record_failure("facebook", cookie_value, e, url)
                elif not cookie_value and isinstance(e, LoginRequiredError):
                    cookie_health.record_failed_url("facebook", url)
                if (
                    isinstance(e, ContentUnavailableError)
                    or (not cookie_value and isinstance(e, LoginRequiredError))
                    or attempt >= max_retries
                ):
                    raise
        raise

    async def _parse_instagram_story(self, url: str) -> AnyParseResult:
        canonical = canonicalize_instagram_story_url(url)
        logger.debug(f"开始解析 Instagram Story: {canonical}")
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            cookie = pl_cfg.roll_cookie("instagram")
            cookie_value = cookie.get_secret_value() if cookie else None
            proxy = pl_cfg.roll_parser_proxy("instagram")
            try:
                result = await parse_instagram_story(canonical, cookie=cookie_value, proxy=proxy)
                result.platform = Platform.INSTAGRAM
                result.raw_url = canonical
                return result
            except Exception as e:
                logger.warning(
                    redact_secrets(
                        f"Instagram Story 解析失败, attempt={attempt}/{max_retries}, err={e}",
                        [cookie_value] if cookie_value else [],
                    )
                )
                if cookie_value and _used_cookie(e):
                    cookie_health.record_failure("instagram", cookie_value, e, canonical)
                elif not cookie_value and isinstance(e, LoginRequiredError):
                    cookie_health.record_failed_url("instagram", canonical)
                if (
                    isinstance(e, (ContentUnavailableError, UnsupportedError, InvalidUrlError))
                    or (not cookie_value and isinstance(e, LoginRequiredError))
                    or attempt >= max_retries
                ):
                    raise
        raise

    async def _parse_shopee(self, url: str) -> AnyParseResult:
        logger.debug(f"开始解析 Shopee Video: {url}")
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            cookie = pl_cfg.roll_cookie("shopee")
            cookie_value = cookie.get_secret_value() if cookie else None
            proxy = pl_cfg.roll_parser_proxy("shopee")
            try:
                return await parse_shopee_video(url, cookie=cookie_value, proxy=proxy)
            except Exception as e:
                logger.warning(
                    redact_secrets(
                        f"Shopee 解析失败, attempt={attempt}/{max_retries}, err={e}",
                        [cookie_value] if cookie_value else [],
                    )
                )
                if cookie_value and _used_cookie(e):
                    cookie_health.record_failure("shopee", cookie_value, e, url)
                elif not cookie_value and isinstance(e, LoginRequiredError):
                    cookie_health.record_failed_url("shopee", url)
                if (
                    isinstance(e, (ContentUnavailableError, UnsupportedError, InvalidUrlError))
                    or (not cookie_value and isinstance(e, LoginRequiredError))
                    or attempt >= max_retries
                ):
                    raise
        raise

    async def test_cookie(self, url: str, cookie: str, *, record_health: bool = True) -> None:
        """用指定 cookie 解析一次; record_health=False 时只做元数据校验, 不写 CookieHealth"""
        match = self._first_supported_candidate(url)
        if match is None:
            raise ValueError("不支持的平台")
        p, candidate_url = match
        if p is Platform.FACEBOOK:
            proxy = pl_cfg.roll_parser_proxy("facebook")
            try:
                canonical = await resolve_facebook_url(candidate_url, cookie=cookie, proxy=proxy)
                await self._parse_facebook_canonical(
                    canonical,
                    cookie=cookie,
                    proxy=proxy,
                    allow_cookieless_fallback=False,
                )
            except Exception as e:
                if record_health:
                    cookie_health.record_failure("facebook", cookie, e, candidate_url, alert=False)
                raise
            if record_health:
                cookie_health.record_success(cookie, platform_id="facebook")
            return
        if p is Platform.INSTAGRAM and is_instagram_story_url(candidate_url):
            proxy = pl_cfg.roll_parser_proxy("instagram")
            canonical = canonicalize_instagram_story_url(candidate_url)
            try:
                await validate_instagram_story_cookie(canonical, cookie=cookie, proxy=proxy)
            except Exception as e:
                if record_health and _used_cookie(e):
                    cookie_health.record_failure("instagram", cookie, e, canonical, alert=False)
                raise
            if record_health:
                cookie_health.record_success(cookie, platform_id="instagram")
            return
        if p == SHOPEE:
            proxy = pl_cfg.roll_parser_proxy("shopee")
            try:
                canonical = await resolve_shopee_url(candidate_url, cookie=cookie, proxy=proxy)
                await parse_shopee_video(canonical, cookie=cookie, proxy=proxy)
            except Exception as e:
                if record_health and _used_cookie(e):
                    cookie_health.record_failure("shopee", cookie, e, candidate_url, alert=False)
                raise
            if record_health:
                cookie_health.record_success(cookie, platform_id="shopee")
            return
        try:
            pr = await self.parser.parse(candidate_url, cookie=cookie, proxy=pl_cfg.roll_parser_proxy(p.id))
        except Exception as e:
            if record_health and _used_cookie(e):
                cookie_health.record_failure(p.id, cookie, e, candidate_url, alert=False)
            raise
        if failed := _cookie_failure(pr):
            if record_health:
                cookie_health.record_failure(p.id, cookie, failed.error, candidate_url, alert=False)
            raise failed.error
        if record_health:
            cookie_health.record_success(cookie, platform_id=p.id)

    async def probe_facebook_session(self, cookie: str) -> None:
        """Metadata-only authenticated viewer check for zero-config Facebook Cookie Sync."""
        proxy = pl_cfg.roll_parser_proxy("facebook")
        is_authed = await _probe_facebook_session(cookie, proxy=proxy)
        if not is_authed:
            raise LoginRequiredError("Facebook 需要登录", cookie=SecretCookie(cookie))

    async def probe_instagram_session(self, cookie: str) -> None:
        """Metadata-only authenticated viewer check for zero-config Instagram Cookie Sync."""
        proxy = pl_cfg.roll_parser_proxy("instagram")
        is_authed = await _probe_instagram_session(cookie, proxy=proxy)
        if not is_authed:
            raise LoginRequiredError("Instagram 需要登录", cookie=SecretCookie(cookie))

    async def probe_threads_session(self, cookie: str) -> None:
        """Metadata-only authenticated viewer check for zero-config Threads Cookie Sync."""
        proxy = pl_cfg.roll_parser_proxy("threads")
        is_authed = await _probe_threads_session(cookie, proxy=proxy)
        if not is_authed:
            raise LoginRequiredError("Threads 需要登录", cookie=SecretCookie(cookie))

    async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
        match = self._first_supported_candidate(url)
        if match is None:
            raise ValueError("不支持的平台")
        p, candidate_url = match
        if p is Platform.FACEBOOK:
            cookie = pl_cfg.roll_cookie("facebook")
            cookie_value = cookie.get_secret_value() if cookie else None
            try:
                return await resolve_facebook_url(
                    candidate_url,
                    cookie=cookie_value,
                    proxy=pl_cfg.roll_parser_proxy("facebook"),
                )
            except LoginRequiredError as e:
                if cookie_value and _used_cookie(e):
                    cookie_health.record_failure("facebook", cookie_value, e, candidate_url)
                elif not cookie_value:
                    cookie_health.record_failed_url("facebook", candidate_url)
                raise

        if p is Platform.INSTAGRAM and is_instagram_story_url(candidate_url):
            return canonicalize_instagram_story_url(candidate_url)

        if p == SHOPEE:
            max_retries = 3
            for attempt in range(1, max_retries + 1):
                cookie = pl_cfg.roll_cookie("shopee")
                cookie_value = cookie.get_secret_value() if cookie else None
                try:
                    return await resolve_shopee_url(
                        candidate_url,
                        cookie=cookie_value,
                        proxy=pl_cfg.roll_parser_proxy("shopee"),
                    )
                except (ContentUnavailableError, UnsupportedError, InvalidUrlError):
                    raise
                except Exception as e:
                    logger.warning(
                        redact_secrets(
                            f"获取 Shopee 原始 URL 失败, attempt={attempt}/{max_retries}, err={e}",
                            [cookie_value] if cookie_value else [],
                        )
                    )
                    if cookie_value and _used_cookie(e):
                        cookie_health.record_failure("shopee", cookie_value, e, candidate_url)
                    if attempt >= max_retries:
                        raise
            raise

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                proxy = pl_cfg.roll_parser_proxy(p.id)
                logger.debug(redact_secrets(f"使用配置: proxy={proxy}, attempt={attempt}/{max_retries}"))
                raw_url = await self.parser.get_raw_url(candidate_url, proxy=proxy, clean_all=clean_all)
                raw_url_str = str(raw_url)
                if p is Platform.INSTAGRAM and is_instagram_story_url(raw_url_str):
                    raw_url_str = canonicalize_instagram_story_url(raw_url_str)
                logger.debug(f"原始 URL: {raw_url_str}")
                return raw_url_str
            except Exception as e:
                logger.warning(redact_secrets(f"获取原始 URL 失败, attempt={attempt}/{max_retries}, err={e}"))
                if attempt >= max_retries:
                    raise
        raise
