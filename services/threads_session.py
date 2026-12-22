from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

from curl_cffi import requests as cffi_requests
from parsehub.errors import LoginRequiredError, ParseError
from parsehub.utils.helpers import SecretCookie

from services.facebook_video import CookieInput, _cookie_text

THREADS_ACTIVITY_URL = "https://www.threads.com/activity"
_THREADS_HOSTS = frozenset({"threads.com", "www.threads.com"})
_ZERO_NON_FB_RE = re.compile(r'"NON_FACEBOOK_USER_ID"\s*:\s*"0"')
_LOGGED_OUT_RE = re.compile(r'"is_logged_in"\s*:\s*false\b', re.IGNORECASE)
_NONZERO_NON_FB_RE = re.compile(r'"NON_FACEBOOK_USER_ID"\s*:\s*"[1-9]\d*"')
_VIEWER_OBJ_RE = re.compile(r'"viewer"\s*:\s*\{[^}]{0,200}"id"\s*:\s*"[1-9]\d*"')
_MAX_HOPS = 3
_MAX_HTML_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True)
class ThreadsProbeResponse:
    status_code: int
    url: str
    location: str | None
    text: str


ThreadsFetcher = Callable[[str, str, str | None], Awaitable[ThreadsProbeResponse]]


def _is_threads_host(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return parts.scheme.lower() == "https" and host in _THREADS_HOSTS


def _is_login_or_root_url(url: str, *, treat_root_as_login: bool) -> bool:
    path = (urlsplit(url).path or "/").lower()
    if any(seg in path for seg in ("/login", "/challenge", "/checkpoint")):
        return True
    return treat_root_as_login and path in ("", "/")


def has_authenticated_threads_viewer(html: str) -> bool:
    """Positively verify authenticated Threads viewer markers in SSR HTML/JSON."""
    if not html:
        return False
    if _LOGGED_OUT_RE.search(html) or _ZERO_NON_FB_RE.search(html):
        return False
    return bool(_NONZERO_NON_FB_RE.search(html) or _VIEWER_OBJ_RE.search(html))


def _default_fetch_sync(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
    proxies: Any = {"http": proxy, "https": proxy} if proxy else None
    with cffi_requests.Session(impersonate="chrome") as session:
        resp = session.get(
            url,
            headers={"Cookie": cookie},
            proxies=proxies,
            allow_redirects=False,
            timeout=15.0,
            stream=True,
        )
        content_length = resp.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > _MAX_HTML_BYTES:
                    raise ParseError("Threads 响应过大")
            except ValueError:
                pass
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=65536):
            if len(buf) + len(chunk) > _MAX_HTML_BYTES:
                raise ParseError("Threads 响应过大")
            buf.extend(chunk)
        location = resp.headers.get("location")
        encoding = resp.encoding or "utf-8"
        try:
            text = buf.decode(encoding, errors="replace")
        except LookupError:
            text = buf.decode("utf-8", errors="replace")
        return ThreadsProbeResponse(
            status_code=int(resp.status_code),
            url=str(resp.url),
            location=location,
            text=text,
        )


async def _default_fetch(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
    return await asyncio.to_thread(_default_fetch_sync, url, cookie, proxy)


async def probe_threads_session(
    cookie: CookieInput,
    *,
    url: str = THREADS_ACTIVITY_URL,
    proxy: str | None = None,
    fetcher: ThreadsFetcher | None = None,
) -> bool:
    """Metadata-only authenticated session probe for zero-config Threads Cookie Sync."""
    cookie_text = _cookie_text(cookie)
    if not cookie_text:
        raise LoginRequiredError("Threads 需要登录", cookie=None)
    if not _is_threads_host(url):
        raise ParseError("Threads 验证地址无效")

    fetch = fetcher or _default_fetch
    treat_root_as_login = (urlsplit(url).path or "/") not in ("", "/")
    current = url
    visited: set[str] = set()

    for _ in range(_MAX_HOPS + 1):
        if current in visited:
            raise ParseError("Threads 重定向循环")
        visited.add(current)
        try:
            resp = await fetch(current, cookie_text, proxy)
        except (LoginRequiredError, ParseError):
            raise
        except Exception as exc:
            raise ParseError(f"Threads 验证请求失败: {type(exc).__name__}") from exc

        if resp.status_code in (401, 403):
            raise LoginRequiredError("Threads 需要登录", cookie=SecretCookie(cookie_text))
        if resp.status_code in (301, 302, 303, 307, 308):
            if not resp.location:
                raise ParseError("Threads 重定向无效")
            next_url = urljoin(resp.url or current, resp.location)
            if not _is_threads_host(next_url):
                raise ParseError("Threads 重定向域名无效")
            if _is_login_or_root_url(next_url, treat_root_as_login=treat_root_as_login):
                raise LoginRequiredError("Threads 需要登录", cookie=SecretCookie(cookie_text))
            current = next_url
            continue
        if resp.status_code >= 400:
            raise ParseError(f"Threads 验证失败 (HTTP {resp.status_code})")
        if _is_login_or_root_url(resp.url, treat_root_as_login=treat_root_as_login):
            raise LoginRequiredError("Threads 需要登录", cookie=SecretCookie(cookie_text))
        return has_authenticated_threads_viewer(resp.text)

    raise ParseError("Threads 重定向次数过多")
