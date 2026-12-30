from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from parsehub import Platform
from parsehub.errors import ContentUnavailableError, ParseError
from parsehub.types import AnyParseResult, ImageParseResult, ImageRef, VideoParseResult, VideoRef

from services.story_media import is_ip_or_private_host

# shortcut: relies on public tikwm.com/api/ (~1 req/s free tier) only when ParseHub web SSR
# lacks playAddr (e.g. TikTok Shop/restricted web items); replace if TikTok fallback traffic grows.
TIKWM_API_URL = "https://www.tikwm.com/api/"
TIKWM_ORIGIN = "https://www.tikwm.com"
TIKWM_TIMEOUT = 15.0


def _safe_media_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    if text.startswith("/"):
        text = urljoin(TIKWM_ORIGIN, text)
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme.lower() not in ("http", "https") or not host or is_ip_or_private_host(host):
        return None
    return text


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def parse_tiktok_fallback(
    url: str,
    *,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AnyParseResult:
    """Resolve watermark-free TikTok media via tikwm without forwarding any cookies."""
    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            timeout=TIKWM_TIMEOUT,
            follow_redirects=True,
            transport=transport,
        ) as client:
            response = await client.post(TIKWM_API_URL, data={"url": url, "hd": "1"})
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ParseError("TikTok 备用接口请求失败") from exc

    if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        raise ContentUnavailableError("未获取到无水印视频下载地址")

    data = payload["data"]
    title = str(data.get("title") or "").strip()

    raw_images = data.get("images")
    if isinstance(raw_images, list) and raw_images:
        images = [ImageRef(url=img_url) for item in raw_images if (img_url := _safe_media_url(item))]
        if images:
            image_res = ImageParseResult(title=title, photo=images)
            image_res.platform = Platform.TIKTOK
            image_res.raw_url = url
            return image_res

    video_url = _safe_media_url(data.get("hdplay")) or _safe_media_url(data.get("play"))
    if not video_url:
        raise ContentUnavailableError("未获取到无水印视频下载地址")

    cover = _safe_media_url(data.get("origin_cover")) or _safe_media_url(data.get("cover"))
    result = VideoParseResult(
        title=title,
        video=VideoRef(url=video_url, thumb_url=cover, duration=_as_int(data.get("duration"))),
    )
    result.platform = Platform.TIKTOK
    result.raw_url = url
    return result
