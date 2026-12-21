import re
from typing import Self

from parsehub import ParseHub, Platform
from parsehub.errors import ParseHubError
from parsehub.types import (
    AnyParseResult,
    ContentUnavailableError,
    FallbackAttempt,
)

from core import pl_cfg
from log import logger
from utils.redaction import redact_error, redact_secrets

from .cookie_health import cookie_health
from .facebook_url import (
    canonicalize_facebook_url,
    is_facebook_url,
    is_short_share_url,
    resolve_facebook_url,
)
from .facebook_video import parse_facebook_video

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
            instance = super().__new__(cls)
            instance.parser = ParseHub()
            cls._instance = instance
        return cls._instance

    def get_platform(self, url: str) -> Platform:
        p = self.classify(url)
        if not p:
            raise ValueError("不支持的平台")
        return p

    def classify(self, text: str | None) -> Platform | None:
        """Static, network-free platform classification for a Candidate URL or Share text."""
        match = self._first_supported_candidate(text)
        return match[0] if match else None

    def _classify_url(self, url: str) -> Platform | None:
        if is_facebook_url(url):
            return Platform.FACEBOOK
        platform = self.parser.get_platform(url)
        return None if platform is Platform.FACEBOOK else platform

    def _bare_identifier_candidate(self, text: str) -> tuple[Platform, str] | None:
        """Preserve non-URL ParseHub identifiers such as bare Bilibili BV codes."""
        candidate = text.strip()
        if not candidate or any(ch.isspace() or ch in "/.:" for ch in candidate):
            return None
        platform = self._classify_url(candidate)
        return (platform, candidate) if platform is not None else None

    def _first_supported_candidate(self, text: str | None) -> tuple[Platform, str] | None:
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

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            cookie = pl_cfg.roll_cookie(p.id)
            cookie_value = cookie.get_secret_value() if cookie else None
            try:
                proxy = pl_cfg.roll_parser_proxy(p.id)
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
                        cookie_health.record_success(cookie_value)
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
                if isinstance(e, ContentUnavailableError):
                    raise
                if attempt >= max_retries:
                    raise
        raise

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
                result = await parse_facebook_video(canonical, cookie=cookie_value, proxy=proxy)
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
                if isinstance(e, ContentUnavailableError) or attempt >= max_retries:
                    raise
        raise

    async def test_cookie(self, url: str, cookie: str) -> None:
        """用指定 cookie 解析一次, 结果计入该 cookie 的统计"""
        match = self._first_supported_candidate(url)
        if match is None:
            raise ValueError("不支持的平台")
        p, candidate_url = match
        if p is Platform.FACEBOOK:
            proxy = pl_cfg.roll_parser_proxy("facebook")
            try:
                canonical = await resolve_facebook_url(candidate_url, cookie=cookie, proxy=proxy)
                await parse_facebook_video(canonical, cookie=cookie, proxy=proxy)
            except Exception as e:
                cookie_health.record_failure("facebook", cookie, e, candidate_url, alert=False)
                raise
            cookie_health.record_success(cookie)
            return
        try:
            pr = await self.parser.parse(candidate_url, cookie=cookie, proxy=pl_cfg.roll_parser_proxy(p.id))
        except Exception as e:
            if _used_cookie(e):
                cookie_health.record_failure(p.id, cookie, e, candidate_url, alert=False)
            raise
        if failed := _cookie_failure(pr):
            cookie_health.record_failure(p.id, cookie, failed.error, candidate_url, alert=False)
            raise failed.error
        cookie_health.record_success(cookie)

    async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
        match = self._first_supported_candidate(url)
        if match is None:
            raise ValueError("不支持的平台")
        p, candidate_url = match
        if p is Platform.FACEBOOK:
            cookie = pl_cfg.roll_cookie("facebook")
            return await resolve_facebook_url(
                candidate_url,
                cookie=cookie.get_secret_value() if cookie else None,
                proxy=pl_cfg.roll_parser_proxy("facebook"),
            )

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                proxy = pl_cfg.roll_parser_proxy(p.id)
                logger.debug(redact_secrets(f"使用配置: proxy={proxy}, attempt={attempt}/{max_retries}"))
                raw_url = await self.parser.get_raw_url(candidate_url, proxy=proxy, clean_all=clean_all)
                logger.debug(f"原始 URL: {raw_url}")
                return str(raw_url)
            except Exception as e:
                logger.warning(redact_secrets(f"获取原始 URL 失败, attempt={attempt}/{max_retries}, err={e}"))
                if attempt >= max_retries:
                    raise
        raise
