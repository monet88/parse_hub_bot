from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from parsehub import Platform
from parsehub.errors import ContentUnavailableError
from parsehub.types import ImageParseResult, ImageRef, VideoParseResult, VideoRef

from services.parser import ParseService
from services.tiktok_fallback import parse_tiktok_fallback


def test_parse_tiktok_fallback_prefers_hdplay_and_rejects_private_hosts() -> None:
    url = "https://www.tiktok.com/@user/video/7717890728050969863"
    seen_headers: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen_headers.update({k.lower(): v for k, v in req.headers.items()})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "title": "#xuhuongtiktok",
                    "duration": 59,
                    "hdplay": "https://v16.tiktokcdn-us.com/hd.mp4",
                    "play": "https://v19.tiktokcdn-us.com/sd.mp4",
                    "origin_cover": "https://p16.tiktokcdn-us.com/cover.jpg",
                },
            },
        )

    res = asyncio.run(parse_tiktok_fallback(url, transport=httpx.MockTransport(handler)))
    assert isinstance(res, VideoParseResult)
    assert res.platform is Platform.TIKTOK
    assert res.raw_url == url
    assert res.title == "#xuhuongtiktok"
    assert isinstance(res.media, VideoRef)
    assert res.media.url == "https://v16.tiktokcdn-us.com/hd.mp4"
    assert res.media.duration == 59
    assert "cookie" not in seen_headers

    private_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={"code": 0, "data": {"hdplay": "http://127.0.0.1/secret.mp4", "play": ""}},
        )
    )
    with pytest.raises(ContentUnavailableError):
        asyncio.run(parse_tiktok_fallback(url, transport=private_transport))


def test_parse_tiktok_fallback_supports_image_slideshows() -> None:
    url = "https://www.tiktok.com/@user/photo/123456"
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "title": "Slideshow",
                    "images": [
                        "https://p16.tiktokcdn-us.com/1.jpg",
                        "https://p16.tiktokcdn-us.com/2.jpg",
                    ],
                },
            },
        )
    )
    res = asyncio.run(parse_tiktok_fallback(url, transport=transport))
    assert isinstance(res, ImageParseResult)
    assert [m.url for m in res.media if isinstance(m, ImageRef)] == [
        "https://p16.tiktokcdn-us.com/1.jpg",
        "https://p16.tiktokcdn-us.com/2.jpg",
    ]


def test_parser_falls_back_for_tiktok_content_unavailable() -> None:
    url = "https://www.tiktok.com/@user/video/7717890728050969863"
    fallback_res = VideoParseResult(title="ok", video=VideoRef(url="https://v16.tiktokcdn-us.com/hd.mp4"))
    fallback_res.platform = Platform.TIKTOK
    fallback_res.raw_url = url
    ps = ParseService()
    fake_cfg = SimpleNamespace(roll_cookie=lambda _p: None, roll_parser_proxy=lambda _p: None)
    with (
        patch.object(
            ps.parser,
            "parse",
            new=AsyncMock(side_effect=ContentUnavailableError("未获取到无水印视频下载地址")),
        ),
        patch("services.parser.parse_tiktok_fallback", new=AsyncMock(return_value=fallback_res)) as mock_fb,
        patch("services.parser.pl_cfg", fake_cfg),
    ):
        result = asyncio.run(ps.parse(url))
    assert result is fallback_res
    mock_fb.assert_awaited_once_with(url, proxy=None)
