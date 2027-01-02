from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

import httpx
from parsehub import DownloadResult, Platform
from parsehub.errors import ContentUnavailableError, LoginRequiredError, ParseError, UnsupportedError
from parsehub.types import VideoParseResult, VideoRef
from parsehub.utils.helpers import UA, SecretCookie
from pydantic import SecretStr

from core.platforms import SHOPEE
from services.story_media import host_matches_suffixes, is_ip_or_private_host

SHOPEE_ORIGIN = "https://sv.shopee.vn"
MAX_RESOLVE_HOPS = 5
MAX_SSR_HTML_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT = 20.0
_HTML_CHUNK_SIZE = 65536

_SHOPEE_SHORT_HOSTS = frozenset({"vn.shp.ee", "s.shopee.vn"})
_SHOPEE_PAGE_HOSTS = frozenset({"sv.shopee.vn", "shopee.vn", "www.shopee.vn"})
_SHOPEE_ALLOWED_HOSTS = _SHOPEE_SHORT_HOSTS | _SHOPEE_PAGE_HOSTS
_SHOPEE_VIDEO_CDN_SUFFIXES = frozenset({"vod.susercontent.com"})
_SHOPEE_COVER_CDN_SUFFIXES = frozenset({"susercontent.com"})

_SHARE_VIDEO_PATH_RE = re.compile(r"^/share-video/([A-Za-z0-9_+=-]+)/?$")
_WATERMARKED_VARIANT_RE = re.compile(r"\.\d{8,}\.\d+\.mp4$")
_MEDIA_FILE_RE = re.compile(r"^(.*/)([^/]+?)\.mp4$")
_STRIP_TS_REND_RE = re.compile(r"\.\d{8,}\.\d+$")
_STRIP_REND_RE = re.compile(r"\.\d+$")
_NEXT_DATA_RE = re.compile(r"""<script[^>]*\bid=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""", re.S | re.I)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)\s*$")

_BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def _normalize_input_url(url: str | None) -> str | None:
    if not url:
        return None
    text = url.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or is_ip_or_private_host(host):
        return None
    return text


def _clean_cookie_header(cookie: str | None) -> str | None:
    if not cookie:
        return None
    cleaned = cookie.replace("\r", "").replace("\n", "").strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned[7:].strip()
    return cleaned or None


def _headers_for_host(host: str, *, cookie: str | None = None) -> dict[str, str]:
    headers = dict(_BASE_HEADERS)
    if cookie and host in _SHOPEE_PAGE_HOSTS:
        headers["Cookie"] = cookie
    return headers


def _safe_cdn_url(raw: Any, *, suffixes: frozenset[str]) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or is_ip_or_private_host(host):
        return None
    if not host_matches_suffixes(host, suffixes, require_subdomain=True):
        return None
    return text


def is_shopee_short_url(url: str | None) -> bool:
    normalized = _normalize_input_url(url)
    if normalized is None:
        return False
    parts = urlsplit(normalized)
    host = (parts.hostname or "").lower().rstrip(".")
    return host in _SHOPEE_SHORT_HOSTS and bool(parts.path.strip("/"))


def is_shopee_url(url: str | None) -> bool:
    """Static, network-free check for Shopee Vietnam short links and /share-video/ URLs."""
    normalized = _normalize_input_url(url)
    if normalized is None:
        return False
    parts = urlsplit(normalized)
    host = (parts.hostname or "").lower().rstrip(".")
    if host in _SHOPEE_SHORT_HOSTS:
        return bool(parts.path.strip("/"))
    if host in _SHOPEE_PAGE_HOSTS:
        return _SHARE_VIDEO_PATH_RE.match(parts.path) is not None
    return False


def canonicalize_shopee_url(url: str) -> str:
    normalized = _normalize_input_url(url)
    if normalized is None:
        raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
    parts = urlsplit(normalized)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _SHOPEE_PAGE_HOSTS:
        raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
    match = _SHARE_VIDEO_PATH_RE.match(parts.path)
    if match is None:
        raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
    post_id = match.group(1)
    return f"{SHOPEE_ORIGIN}/share-video/{post_id}"


def is_watermarked_variant(url: str) -> bool:
    return _WATERMARKED_VARIANT_RE.search(url.split("?", 1)[0]) is not None


def derive_variant_candidates(watermark_url: str) -> list[str]:
    clean = watermark_url.split("?", 1)[0].split("#", 1)[0]
    match = _MEDIA_FILE_RE.match(clean)
    if match is None:
        return [clean] if _safe_cdn_url(clean, suffixes=_SHOPEE_VIDEO_CDN_SUFFIXES) else []
    directory, name = match.group(1), match.group(2)
    short = _STRIP_TS_REND_RE.sub("", name)
    with_ts = _STRIP_REND_RE.sub("", name)
    ordered = (
        f"{directory}{short}.mp4",
        f"{directory}{short}.default.mp4",
        f"{directory}{with_ts}.mp4",
        f"{directory}{with_ts}.default.mp4",
        clean,
    )
    out: list[str] = []
    seen: set[str] = set()
    for candidate in ordered:
        if candidate not in seen and _safe_cdn_url(candidate, suffixes=_SHOPEE_VIDEO_CDN_SUFFIXES):
            seen.add(candidate)
            out.append(candidate)
    return out


def _extract_media_info(html: str) -> dict[str, Any]:
    match = _NEXT_DATA_RE.search(html)
    if match is not None:
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            page_props = (payload.get("props") or {}).get("pageProps")
            if isinstance(page_props, dict):
                media_info = page_props.get("mediaInfo")
                return media_info if isinstance(media_info, dict) else {}

    idx = html.find('"mediaInfo"')
    if idx < 0:
        return {}
    brace = html.find("{", idx)
    if brace < 0:
        return {}
    try:
        decoded, _ = json.JSONDecoder().raw_decode(html, brace)
    except json.JSONDecodeError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _parse_positive_int(raw: str | None) -> int:
    if not raw:
        return 0
    try:
        value = int(raw.strip())
    except ValueError:
        return 0
    return value if value > 0 else 0


async def _probe_variant(client: httpx.AsyncClient, url: str) -> tuple[bool, int, BaseException | None]:
    try:
        head = await client.head(url, headers={"User-Agent": UA})
    except httpx.HTTPError as exc:
        return False, 0, exc

    if head.status_code == 200:
        size = _parse_positive_int(head.headers.get("content-length"))
        if size > 0:
            return True, size, None

    if head.status_code == 429 or head.status_code >= 500:
        return False, 0, ParseError(f"Shopee CDN HTTP {head.status_code}")

    if head.status_code not in (200, 405, 501):
        return False, 0, None

    try:
        async with client.stream("GET", url, headers={"User-Agent": UA, "Range": "bytes=0-1"}) as resp:
            if resp.status_code == 206:
                cr = resp.headers.get("content-range") or ""
                cr_match = _CONTENT_RANGE_TOTAL_RE.search(cr)
                if cr_match:
                    return True, int(cr_match.group(1)), None
                return True, 0, None
            if resp.status_code == 200:
                return True, _parse_positive_int(resp.headers.get("content-length")), None
            if resp.status_code == 429 or resp.status_code >= 500:
                return False, 0, ParseError(f"Shopee CDN HTTP {resp.status_code}")
    except httpx.HTTPError as exc:
        return False, 0, exc
    return False, 0, None


def select_best_variant(probed: list[tuple[str, bool, int]]) -> tuple[str, list[str]]:
    clean: list[tuple[int, int, str]] = []
    watermarked: list[tuple[int, int, str]] = []
    for idx, (url, ok, size) in enumerate(probed):
        if not ok:
            continue
        item = (-size, idx, url)
        if is_watermarked_variant(url):
            watermarked.append(item)
        else:
            clean.append(item)

    if clean:
        clean.sort()
        return clean[0][2], [entry[2] for entry in clean[1:]]
    if watermarked:
        watermarked.sort()
        return watermarked[0][2], [entry[2] for entry in watermarked[1:]]
    raise ContentUnavailableError("无法获取 Shopee Video 下载地址")


async def resolve_shopee_url(
    url: str,
    *,
    cookie: str | None = None,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Resolve Shopee VN short/share links to canonical sv.shopee.vn/share-video/<postId>."""
    normalized = _normalize_input_url(url)
    if normalized is None:
        raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
    if not is_shopee_short_url(normalized):
        return canonicalize_shopee_url(normalized)

    clean_cookie = _clean_cookie_header(cookie)
    cur = normalized
    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            timeout=HTTP_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            for _ in range(MAX_RESOLVE_HOPS):
                cur_norm = _normalize_input_url(cur)
                if cur_norm is None:
                    raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
                parts = urlsplit(cur_norm)
                host = (parts.hostname or "").lower().rstrip(".")
                if host not in _SHOPEE_ALLOWED_HOSTS:
                    raise UnsupportedError("该 Shopee 链接不是 Shopee Video")

                headers = _headers_for_host(host, cookie=clean_cookie)
                async with client.stream("GET", cur_norm, headers=headers) as resp:
                    status_code = resp.status_code
                    location = resp.headers.get("location") if resp.is_redirect else None

                if not location:
                    if status_code == 404:
                        raise ContentUnavailableError("Shopee Video 不存在或已被删除")
                    if status_code in (401, 403):
                        cookie_obj = (
                            SecretCookie(clean_cookie) if (clean_cookie and host in _SHOPEE_PAGE_HOSTS) else None
                        )
                        raise LoginRequiredError("Shopee 需要登录", cookie=cookie_obj)
                    if status_code >= 400:
                        raise ParseError(f"Shopee HTTP {status_code}")
                    return canonicalize_shopee_url(cur_norm)

                next_url = _normalize_input_url(urljoin(cur_norm, location))
                if next_url is None:
                    raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
                next_parts = urlsplit(next_url)
                next_host = (next_parts.hostname or "").lower().rstrip(".")
                if next_host not in _SHOPEE_ALLOWED_HOSTS:
                    raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
                if next_host in _SHOPEE_PAGE_HOSTS and _SHARE_VIDEO_PATH_RE.match(next_parts.path):
                    return canonicalize_shopee_url(next_url)
                cur = next_url
    except httpx.HTTPError as exc:
        raise ParseError("Shopee 短链接解析失败") from exc

    raise ParseError("Shopee 短链接重定向次数过多")


async def _fetch_share_html(
    canonical_url: str,
    *,
    cookie: str | None = None,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    clean_cookie = _clean_cookie_header(cookie)
    cur = canonical_url
    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            timeout=HTTP_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            for _ in range(MAX_RESOLVE_HOPS):
                cur_norm = _normalize_input_url(cur)
                if cur_norm is None:
                    raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
                parts = urlsplit(cur_norm)
                host = (parts.hostname or "").lower().rstrip(".")
                if host not in _SHOPEE_PAGE_HOSTS:
                    raise UnsupportedError("该 Shopee 链接不是 Shopee Video")

                headers = _headers_for_host(host, cookie=clean_cookie)
                async with client.stream("GET", cur_norm, headers=headers) as resp:
                    if resp.is_redirect and (location := resp.headers.get("location")):
                        next_url = _normalize_input_url(urljoin(cur_norm, location))
                        if next_url is None:
                            raise UnsupportedError("该 Shopee 链接不是 Shopee Video")
                        cur = next_url
                        continue
                    if resp.status_code == 404:
                        raise ContentUnavailableError("Shopee Video 不存在或已被删除")
                    if resp.status_code in (401, 403):
                        raise LoginRequiredError(
                            "Shopee 需要登录",
                            cookie=SecretCookie(clean_cookie) if clean_cookie else None,
                        )
                    if resp.status_code >= 400:
                        raise ParseError(f"Shopee HTTP {resp.status_code}")

                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=_HTML_CHUNK_SIZE):
                        buf.extend(chunk)
                        if len(buf) > MAX_SSR_HTML_BYTES:
                            raise ParseError("Shopee 页面体积超出限制")
                    encoding = resp.encoding or "utf-8"
                    try:
                        return bytes(buf).decode(encoding, errors="replace")
                    except LookupError:
                        return bytes(buf).decode("utf-8", errors="replace")
    except httpx.HTTPError as exc:
        raise ParseError("Shopee 页面请求失败") from exc

    raise ParseError("Shopee 页面重定向次数过多")


class ShopeeVideoParseResult(VideoParseResult):
    def __init__(
        self,
        *,
        url: str,
        title: str = "",
        content: str = "",
        thumbnail: str | None = None,
        duration: int = 0,
        download_url: str,
        backup_urls: list[str] | None = None,
        selected_cookie: str | SecretStr | None = None,
    ) -> None:
        video = VideoRef(
            url=download_url,
            thumb_url=thumbnail,
            duration=duration,
            backup_urls=list(backup_urls or ()),
        )
        super().__init__(title=title, video=video, content=content)
        # parsehub.Platform is a closed third-party enum; callers use .id, .display_name, and str().
        self.platform = cast(Platform, SHOPEE)
        self.raw_url = url
        self.direct_url = download_url
        self.is_watermarked = is_watermarked_variant(download_url)
        if isinstance(selected_cookie, SecretStr):
            self.selected_cookie: SecretStr | None = selected_cookie
        elif selected_cookie:
            self.selected_cookie = SecretStr(selected_cookie)
        else:
            self.selected_cookie = None

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: Callable[..., Any] | None = None,
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        # CDN downloads never receive Shopee page cookies.
        return await super()._do_download(
            output_dir=output_dir,
            callback=callback,
            callback_args=callback_args,
            callback_kwargs=callback_kwargs,
            proxy=proxy,
            headers={"User-Agent": UA},
            connections=connections,
            concurrency=concurrency,
        )


def _duration_seconds(raw: Any) -> int:
    try:
        ms = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, ms // 1000)


async def parse_shopee_video(
    url: str,
    *,
    cookie: str | None = None,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ShopeeVideoParseResult:
    canonical = await resolve_shopee_url(url, cookie=cookie, proxy=proxy, transport=transport)
    html = await _fetch_share_html(canonical, cookie=cookie, proxy=proxy, transport=transport)

    media_info = _extract_media_info(html)
    if not media_info:
        raise ContentUnavailableError("Shopee Video 不存在或已被删除")

    video = media_info.get("video")
    if not isinstance(video, dict):
        raise UnsupportedError("该 Shopee 链接不包含可下载视频")

    wm_raw = video.get("watermarkVideoUrl")
    if not isinstance(wm_raw, str) or not wm_raw.strip():
        raise UnsupportedError("该 Shopee 链接不包含可下载视频")

    wm_url = _safe_cdn_url(wm_raw, suffixes=_SHOPEE_VIDEO_CDN_SUFFIXES)
    if wm_url is None:
        raise UnsupportedError("Shopee 视频 CDN 地址不受支持")

    candidates = derive_variant_candidates(wm_url)
    if not candidates:
        raise ContentUnavailableError("无法获取 Shopee Video 下载地址")

    async with httpx.AsyncClient(
        proxy=proxy,
        timeout=HTTP_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    ) as cdn_client:
        probe_results = await asyncio.gather(*(_probe_variant(cdn_client, cand) for cand in candidates))

    probed = [(cand, ok, size) for cand, (ok, size, _err) in zip(candidates, probe_results, strict=True)]
    transient_errors = [err for _ok, _size, err in probe_results if err is not None]
    if all(not ok for _cand, ok, _size in probed) and transient_errors:
        raise ParseError("Shopee CDN 探测失败") from transient_errors[0]
    best_url, backup_urls = select_best_variant(probed)

    user_info = media_info.get("userInfo")
    raw_user = str(user_info.get("videoUserName") or "").strip() if isinstance(user_info, dict) else ""
    title = raw_user if not raw_user or raw_user.startswith("@") else f"@{raw_user}"
    caption = str(video.get("caption") or "").strip()
    cover = _safe_cdn_url(video.get("watermarkCoverUrl"), suffixes=_SHOPEE_COVER_CDN_SUFFIXES)
    clean_cookie = _clean_cookie_header(cookie)

    return ShopeeVideoParseResult(
        url=canonical,
        title=title,
        content=caption,
        thumbnail=cover,
        duration=_duration_seconds(video.get("duration")),
        download_url=best_url,
        backup_urls=backup_urls,
        selected_cookie=clean_cookie,
    )
