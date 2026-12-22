from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from parsehub import Platform
from parsehub.errors import (
    ContentUnavailableError,
    InvalidUrlError,
    LoginRequiredError,
    UnsupportedError,
)
from parsehub.types import ImageFile, VideoFile
from pydantic import SecretStr
from pyrogram.enums import ChatType

from core.platform_config import MaskedSecretStr
from core.shortcut_tokens import ShortcutTokenStore
from i18n import t_
from plugins.parse.reporters import MessageStatusReporter
from repo.settings import SettingsConfig
from services.cookie_health import CookieHealth
from services.facebook_story import (
    FacebookStoryPhotoParseResult,
    FacebookStoryVideoParseResult,
    has_authenticated_facebook_viewer,
    parse_facebook_story,
    probe_facebook_session,
)
from services.facebook_video import FacebookVideoParseResult
from services.gallery_media import NormalizedGalleryItem
from services.parser import ParseService
from services.shortcut_api import create_shortcut_app
from services.shortcut_jobs import ShortcutJobManager, create_jobs_extension

COOKIE = "c_user=100012345; xs=secret_token_xyz"


def _make_ssr_html(payload: dict[str, Any]) -> str:
    return (
        "<!doctype html><html><head></head><body>"
        f'<script type="application/json">{json.dumps(payload)}</script>'
        "</body></html>"
    )


def _wrap_story(container_key: str, story_node: dict[str, Any]) -> dict[str, Any]:
    if container_key == "story_bucket":
        return {"data": {"story_bucket": {"unified_stories": {"edges": [{"node": story_node}]}}}}
    return {"data": {container_key: {"edges": [{"node": story_node}]}}}


def _mpd_xml(
    *,
    video_url: str = "https://video.xx.fbcdn.net/v/dash_1080.m4v",
    audio_url: str = "https://video.xx.fbcdn.net/v/dash_audio.m4a",
    width: int = 1080,
    height: int = 1920,
    vcodec: str = "avc1.640028",
    acodec: str = "mp4a.40.2",
) -> str:
    return (
        '<?xml version="1.0"?>'
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'
        "<Period>"
        '<AdaptationSet contentType="video" mimeType="video/mp4">'
        f'<Representation id="v1" width="{width}" height="{height}" bandwidth="3500000" codecs="{vcodec}">'
        f"<BaseURL>{video_url}</BaseURL>"
        "</Representation>"
        "</AdaptationSet>"
        '<AdaptationSet contentType="audio" mimeType="audio/mp4">'
        f'<Representation id="a1" bandwidth="128000" codecs="{acodec}">'
        f"<BaseURL>{audio_url}</BaseURL>"
        "</Representation>"
        "</AdaptationSet>"
        "</Period>"
        "</MPD>"
    )


def _mock_html_transport(html: str, *, seen_requests: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen_requests is not None:
            seen_requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text=html, request=request)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    "container_key",
    [
        "unified_stories_with_notes",
        "unified_stories",
        "unified_stories_with_seen_state",
        "story_bucket",
    ],
)
def test_story_container_traversal_and_base64_relay_id_matching(container_key: str) -> None:
    relay_id = "S:_I100012345678901:987654321012345"
    # URL-safe Base64 without '=' padding
    token = base64.urlsafe_b64encode(relay_id.encode("utf-8")).decode("ascii").rstrip("=")
    story_url = f"https://www.facebook.com/stories/100012345678901/{token}"
    node = {
        "id": "987654321012345",
        "owner": {"name": "Alice"},
        "attachments": [
            {
                "media": {
                    "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/t39.30808-6/story_full.jpg",
                        "width": 1080,
                        "height": 1920,
                    }
                }
            }
        ],
    }
    seen: list[httpx.Request] = []
    html = _make_ssr_html(_wrap_story(container_key, node))
    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html, seen_requests=seen),
        )
    )
    assert isinstance(result, FacebookStoryPhotoParseResult)
    assert result.raw_url == story_url
    assert result.platform is Platform.FACEBOOK
    assert result.title == "Alice"
    assert str(seen[0].url) == f"{story_url}?view_single=1"
    assert seen[0].headers.get("cookie") is not None
    assert "c_user=100012345" in (seen[0].headers.get("cookie") or "")
    assert isinstance(result.selected_cookie, SecretStr)
    assert "secret_token_xyz" not in repr(result.selected_cookie)


def test_video_story_legacy_progressive_and_fresh_reextract_on_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryTok1"
    fetch_count = 0
    cdn_cookies: list[str | None] = []
    cdn_urls: list[str] = []

    def ssr_handler(request: httpx.Request) -> httpx.Response:
        nonlocal fetch_count
        fetch_count += 1
        hd_url = (
            "https://video.xx.fbcdn.net/v/expired_hd.mp4"
            if fetch_count == 1
            else "https://video.xx.fbcdn.net/v/fresh_hd.mp4"
        )
        node = {
            "id": "StoryTok1",
            "attachments": [
                {
                    "media": {
                        "original_width": 720,
                        "original_height": 1280,
                        "playable_duration_in_ms": 12500,
                        "videoDeliveryLegacyFields": {
                            "browser_native_sd_url": "https://video.xx.fbcdn.net/v/sd.mp4",
                            "browser_native_hd_url": hd_url,
                            "width": 720,
                            "height": 1280,
                        },
                    }
                }
            ],
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=_make_ssr_html(_wrap_story("unified_stories", node)),
            request=request,
        )

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        cdn_urls.append(str(request.url))
        cdn_cookies.append(request.headers.get("cookie"))
        return httpx.Response(200, content=b"MP4VIDEO_BYTES", request=request)

    monkeypatch.setattr(
        "services.facebook_story.MediaInfoReader.read",
        lambda *_a, **_kw: SimpleNamespace(width=1080, height=1920, duration=12),
    )

    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=httpx.MockTransport(ssr_handler),
            cdn_transport=httpx.MockTransport(cdn_handler),
        )
    )
    assert isinstance(result, FacebookStoryVideoParseResult)
    assert fetch_count == 1
    assert result.media.width == 720
    assert result.media.height == 1280
    assert result.media.duration == 12

    dl = asyncio.run(result.download(tmp_path))
    assert fetch_count == 2
    assert cdn_urls == ["https://video.xx.fbcdn.net/v/fresh_hd.mp4"]
    assert cdn_cookies == [None]
    assert isinstance(dl.media, VideoFile)
    assert Path(dl.media.path).read_bytes() == b"MP4VIDEO_BYTES"


def test_video_story_dash_chosen_when_strictly_higher_res_than_progressive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryDash1"
    node = {
        "id": "StoryDash1",
        "attachments": [
            {
                "media": {
                    "videoDeliveryResponseFragment": {
                        "progressive_urls": [
                            {
                                "progressive_url": "https://video.xx.fbcdn.net/v/prog_720.mp4",
                                "metadata": {"quality": "HD", "width": 720, "height": 1280},
                            }
                        ],
                        "dash_manifests": [
                            {
                                "manifest_xml": _mpd_xml(
                                    video_url="https://video.xx.fbcdn.net/v/dash_1080.m4v",
                                    audio_url="https://video.xx.fbcdn.net/v/dash_audio.m4a",
                                    width=1080,
                                    height=1920,
                                )
                            }
                        ],
                    }
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories_with_notes", node))
    mux_calls: list[Any] = []

    async def fake_dash_mux(selection: Any, output_path: Path, **kwargs: Any) -> Path:
        mux_calls.append(selection)
        output_path.write_bytes(b"MUXED_DASH_1080P")
        return output_path

    monkeypatch.setattr("services.facebook_story.download_and_mux_dash", fake_dash_mux)
    monkeypatch.setattr(
        "services.facebook_story.MediaInfoReader.read",
        lambda *_a, **_kw: SimpleNamespace(width=1080, height=1920, duration=12),
    )

    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
        )
    )
    assert isinstance(result, FacebookStoryVideoParseResult)
    assert result.media.width == 1080
    assert result.media.height == 1920

    dl = asyncio.run(result.download(tmp_path))
    assert len(mux_calls) == 1
    assert mux_calls[0].video.url == "https://video.xx.fbcdn.net/v/dash_1080.m4v"
    assert mux_calls[0].audio.url == "https://video.xx.fbcdn.net/v/dash_audio.m4a"
    assert isinstance(dl.media, VideoFile)
    assert Path(dl.media.path).read_bytes() == b"MUXED_DASH_1080P"


def test_video_story_progressive_kept_when_dash_is_same_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    story_url = "https://www.facebook.com/stories/10001/StorySameRes"
    node = {
        "id": "StorySameRes",
        "attachments": [
            {
                "media": {
                    "videoDeliveryResponseFragment": {
                        "progressive_urls": [
                            {
                                "progressive_url": "https://video.xx.fbcdn.net/v/prog_720.mp4",
                                "metadata": {"quality": "HD", "width": 720, "height": 1280},
                            }
                        ],
                        "dash_manifests": [
                            {
                                "manifest_xml": _mpd_xml(
                                    video_url="https://video.xx.fbcdn.net/v/dash_720.m4v",
                                    width=720,
                                    height=1280,
                                )
                            }
                        ],
                    }
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))
    mux_called = False

    async def fail_if_mux(*args: Any, **kwargs: Any) -> Path:
        nonlocal mux_called
        mux_called = True
        raise AssertionError("DASH mux must not be used when resolution is not strictly higher")

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://video.xx.fbcdn.net/v/prog_720.mp4"
        return httpx.Response(200, content=b"PROG_720", request=request)

    monkeypatch.setattr("services.facebook_story.download_and_mux_dash", fail_if_mux)
    monkeypatch.setattr(
        "services.facebook_story.MediaInfoReader.read",
        lambda *_a, **_kw: SimpleNamespace(width=1080, height=1920, duration=12),
    )

    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
            cdn_transport=httpx.MockTransport(cdn_handler),
        )
    )
    dl = asyncio.run(result.download(tmp_path))
    assert mux_called is False
    assert isinstance(dl.media, VideoFile)
    assert Path(dl.media.path).read_bytes() == b"PROG_720"


def test_reshared_reel_delegates_with_canonical_url_separate_raw_url_and_pinned_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryReel1"
    node = {
        "id": "StoryReel1",
        "story_overlays": [
            {
                "__typename": "StoryOverlayResharedFbShortsSticker",
                "url": "https://m.facebook.com/reels/987654321/?mibextid=abc",
            }
        ],
        "attachments": [
            {
                "media": {
                    "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/bg_photo.jpg",
                        "width": 1080,
                        "height": 1920,
                    }
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))
    parse_calls: list[tuple[str, Any, str | None]] = []
    download_calls: list[tuple[str, Any]] = []

    async def fake_parse_video(url: str, *, cookie: Any = None, proxy: str | None = None) -> FacebookVideoParseResult:
        parse_calls.append((url, cookie, proxy))
        return FacebookVideoParseResult(
            url=url,
            title="Reel Title",
            download_url=url,
            selected_cookie=cookie,
        )

    async def fake_download_video(url: str, *, output_dir: Path, cookie: Any, **kwargs: Any) -> None:
        download_calls.append((url, cookie))
        (output_dir / "video.mp4").write_bytes(b"REEL_VIDEO_BYTES")

    monkeypatch.setattr("services.facebook_story.parse_facebook_video", fake_parse_video)
    monkeypatch.setattr("services.facebook_video._download_facebook_video", fake_download_video)
    monkeypatch.setattr(
        "services.facebook_video.MediaInfoReader.read",
        lambda *_a, **_kw: SimpleNamespace(width=720, height=1280, duration=15),
    )

    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
        )
    )
    assert isinstance(result, FacebookVideoParseResult)
    assert parse_calls == [("https://www.facebook.com/reel/987654321", COOKIE, None)]
    assert result.raw_url == story_url
    assert result.download_url == "https://www.facebook.com/reel/987654321"
    assert result.selected_cookie is not None
    assert result.selected_cookie.get_secret_value() == COOKIE

    # Cached re-download must reuse download_url (canonical Reel) and pinned selected_cookie
    dl = asyncio.run(result.download(tmp_path))
    assert download_calls == [("https://www.facebook.com/reel/987654321", COOKIE)]
    assert isinstance(dl.media, VideoFile)
    assert Path(dl.media.path).read_bytes() == b"REEL_VIDEO_BYTES"


@pytest.mark.parametrize("fallback_exc", [ContentUnavailableError("deleted"), UnsupportedError("unsupported")])
def test_reshared_reel_falls_back_to_background_photo_only_on_unavailable_or_unsupported(
    fallback_exc: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryReelFallback"
    node = {
        "id": "StoryReelFallback",
        "story_overlays": [
            {
                "__typename": "StoryOverlayResharedFbShortsSticker",
                "target": {"id": "555666777"},
            }
        ],
        "attachments": [
            {
                "media": {
                    "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/bg_fallback.jpg",
                        "width": 1080,
                        "height": 1920,
                    }
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))

    async def failing_video(*args: Any, **kwargs: Any) -> Any:
        raise fallback_exc

    monkeypatch.setattr("services.facebook_story.parse_facebook_video", failing_video)

    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
        )
    )
    assert isinstance(result, FacebookStoryPhotoParseResult)
    assert result.raw_url == story_url
    assert result.media[0].url == "https://scontent.xx.fbcdn.net/v/bg_fallback.jpg"


@pytest.mark.parametrize(
    "propagated_exc",
    [
        LoginRequiredError("login required"),
        TimeoutError("timed out"),
        asyncio.CancelledError(),
    ],
)
def test_reshared_reel_never_swallows_login_timeout_or_cancellation(
    propagated_exc: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryReelPropagate"
    node = {
        "id": "StoryReelPropagate",
        "story_overlays": [
            {
                "__typename": "StoryOverlayResharedFbShortsSticker",
                "url": "https://www.facebook.com/reel/111222333",
            }
        ],
        "attachments": [
            {
                "media": {
                    "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/bg.jpg",
                        "width": 1080,
                        "height": 1920,
                    }
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))

    async def failing_video(*args: Any, **kwargs: Any) -> Any:
        raise propagated_exc

    monkeypatch.setattr("services.facebook_story.parse_facebook_video", failing_video)

    with pytest.raises(type(propagated_exc)):
        asyncio.run(
            parse_facebook_story(
                story_url,
                cookie=COOKIE,
                ssr_transport=_mock_html_transport(html),
            )
        )


def test_photo_story_tier_ranking_filtering_and_cookieless_download(tmp_path: Path) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryPhoto1"
    node = {
        "id": "StoryPhoto1",
        "owner": {
            "name": "Bob",
            "profile_picture": {"uri": "https://scontent.xx.fbcdn.net/v/avatar_big.jpg", "width": 4000, "height": 4000},
        },
        "attachments": [
            {
                "media": {
                    "thumbnail": {"uri": "https://scontent.xx.fbcdn.net/v/thumb.jpg", "width": 500, "height": 500},
                    "image": {"uri": "https://scontent.xx.fbcdn.net/v/image_mid.jpg", "width": 1000, "height": 1000},
                    "photo_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/photo_high.jpg",
                        "width": 1440,
                        "height": 2560,
                    },
                    "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/viewer_best.jpg",
                        "width": 1080,
                        "height": 1920,
                    },
                    "full_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/cropped.jpg?stp=dst-jpg_p160x160",
                        "width": 2000,
                        "height": 2000,
                    },
                    "large_image": {
                        "uri": "https://static.xx.fbcdn.net/rsrc.php/v3/yA/r/icon.png",
                        "width": 3000,
                        "height": 3000,
                    },
                    "preview_image": {
                        "uri": "https://evil.example/not_cdn.jpg",
                        "width": 5000,
                        "height": 5000,
                    },
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))
    cdn_seen: list[tuple[str, str | None]] = []

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        cdn_seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200, content=b"\xff\xd8\xff\xe0JPEGDATA", request=request)

    result = asyncio.run(
        parse_facebook_story(
            story_url,
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
            cdn_transport=httpx.MockTransport(cdn_handler),
        )
    )
    assert isinstance(result, FacebookStoryPhotoParseResult)
    # viewer_image beats photo_image even with smaller dimensions; cropped/static/non-CDN/owner ignored
    assert result.media[0].url == "https://scontent.xx.fbcdn.net/v/viewer_best.jpg"

    dl = asyncio.run(result.download(tmp_path))
    assert cdn_seen == [("https://scontent.xx.fbcdn.net/v/viewer_best.jpg", None)]
    assert isinstance(dl.media, list) and len(dl.media) == 1
    assert isinstance(dl.media[0], ImageFile)
    assert Path(dl.media[0].path).read_bytes() == b"\xff\xd8\xff\xe0JPEGDATA"


def test_missing_cookie_raises_login_required_and_seeds_last_failed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryNoCookie"

    class NoCookieCfg:
        def roll_cookie(self, platform_id: str) -> None:
            return None

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr("services.parser.pl_cfg", NoCookieCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(svc.parse(story_url))
    assert exc_info.value.cookie is None
    assert health.last_failed_url("facebook") == story_url


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://www.facebook.com/login",
        "https://www.facebook.com/login.php?next=%2Fstories%2F1%2F2",
        "https://www.facebook.com/login/?next=foo",
        "https://www.facebook.com/checkpoint",
        "https://www.facebook.com/checkpoint/123456/",
    ],
)
def test_login_and_checkpoint_redirects_attach_cookie_when_sent(redirect_target: str) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryLoginWall"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": redirect_target}, request=request)

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            parse_facebook_story(
                story_url,
                cookie=COOKIE,
                ssr_transport=httpx.MockTransport(handler),
            )
        )
    assert exc_info.value.cookie is not None
    assert exc_info.value.cookie.get_value() == {"c_user": "100012345", "xs": "secret_token_xyz"}


def test_expired_or_missing_story_raises_content_unavailable_without_cookie_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    story_url = "https://www.facebook.com/stories/10001/ExpiredStoryToken"
    other_node = {
        "id": "DifferentStoryToken",
        "attachments": [{"media": {"viewer_image": {"uri": "https://scontent.xx.fbcdn.net/v/other.jpg"}}}],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", other_node))

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            return MaskedSecretStr(COOKIE)

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    async def fake_parse_story(url: str, *, cookie: Any = None, proxy: str | None = None) -> Any:
        return await parse_facebook_story(
            url,
            cookie=cookie,
            proxy=proxy,
            ssr_transport=_mock_html_transport(html),
        )

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    monkeypatch.setattr("services.parser.parse_facebook_story", fake_parse_story)

    with pytest.raises(ContentUnavailableError):
        asyncio.run(svc.parse(story_url))
    assert health.get(COOKIE) is None
    assert health.last_failed_url("facebook") is None


def test_parse_service_test_cookie_routes_story_url_to_story_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    story_url = "https://www.facebook.com/stories/10001/StoryTestCookie"
    calls: list[tuple[str, Any]] = []

    async def fake_story(url: str, *, cookie: Any = None, proxy: str | None = None) -> Any:
        calls.append((url, cookie))
        return SimpleNamespace()

    async def fail_video(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("parse_facebook_video must not be called for story URLs")

    class FakeCfg:
        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    monkeypatch.setattr("services.parser.parse_facebook_story", fake_story)
    monkeypatch.setattr("services.parser.parse_facebook_video", fail_video)

    asyncio.run(svc.test_cookie(story_url, COOKIE, record_health=True))
    assert calls == [(story_url, COOKIE)]
    assert health.get(COOKIE) is not None


def test_passive_group_silence_vs_private_and_command_for_facebook_stories() -> None:
    story_url = "https://www.facebook.com/stories/10001/ExpiredStory"

    async def scenario() -> None:
        # 1. Passive group message (no command) -> silent
        group_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1001, type=ChatType.SUPERGROUP),
            command=None,
            text=story_url,
            caption=None,
        )
        cli = SimpleNamespace(send_message=AsyncMock())
        reporter = MessageStatusReporter(
            cli,  # type: ignore[arg-type]
            group_msg,  # type: ignore[arg-type]
            t=t_[None],
            config=SettingsConfig(),
            is_facebook=True,
        )
        for err in (
            ContentUnavailableError("expired"),
            UnsupportedError("unsupported"),
            InvalidUrlError("invalid"),
        ):
            await reporter.report_error("解析", err)
        assert cli.send_message.await_count == 0

        # 2. Private chat -> reports localized error
        priv_msg = SimpleNamespace(
            chat=SimpleNamespace(id=42, type=ChatType.PRIVATE),
            command=None,
            text=story_url,
            caption=None,
            reply_text=AsyncMock(),
        )
        priv_reporter = MessageStatusReporter(
            cli,  # type: ignore[arg-type]
            priv_msg,  # type: ignore[arg-type]
            t=t_[None],
            config=SettingsConfig(keep_error_log=True),
            is_facebook=True,
        )
        priv_edits: list[str] = []

        async def capture_edit(text: str, **kwargs: Any) -> None:
            priv_edits.append(text)

        priv_reporter._edit_text = capture_edit  # type: ignore[method-assign]
        await priv_reporter.report_error("解析", ContentUnavailableError("expired"))
        assert len(priv_edits) == 1

        # 3. Explicit /jx command in group -> reports localized error
        cmd_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1001, type=ChatType.SUPERGROUP),
            command=["jx", story_url],
            text=f"/jx {story_url}",
            caption=None,
        )
        cmd_reporter = MessageStatusReporter(
            cli,  # type: ignore[arg-type]
            cmd_msg,  # type: ignore[arg-type]
            t=t_[None],
            config=SettingsConfig(keep_error_log=True),
            is_facebook=True,
        )
        cmd_edits: list[str] = []

        async def capture_cmd_edit(text: str, **kwargs: Any) -> None:
            cmd_edits.append(text)

        cmd_reporter._edit_text = capture_cmd_edit  # type: ignore[method-assign]
        await cmd_reporter.report_error("解析", ContentUnavailableError("expired"))
        assert len(cmd_edits) == 1

    asyncio.run(scenario())


def test_shortcut_job_manager_e2e_facebook_story_to_gallery_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    story_url = "https://m.facebook.com/stories/10001/StoryGallery1/?view_single=1&mibextid=abc"
    canonical_story = "https://www.facebook.com/stories/10001/StoryGallery1"

    node = {
        "id": "StoryGallery1",
        "attachments": [
            {
                "media": {
                    "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/gallery_story.jpg",
                        "width": 1080,
                        "height": 1920,
                    }
                }
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"\xff\xd8\xff\xe0STORY_JPEG_BYTES", request=request)

    class StoryParseService:
        def extract_candidate_urls(self, text: str | None, limit: int = 10) -> list[str]:
            return ParseService().extract_candidate_urls(text, limit=limit)

        def is_facebook(self, url: str | None) -> bool:
            return ParseService().is_facebook(url)

        def get_platform(self, url: str) -> Platform:
            return Platform.FACEBOOK

        async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
            return canonical_story

        async def parse(self, url: str) -> Any:
            return await parse_facebook_story(
                url,
                cookie=COOKIE,
                ssr_transport=_mock_html_transport(html),
                cdn_transport=httpx.MockTransport(cdn_handler),
            )

    class FakeNormalizer:
        def __init__(self, output_dir: Path) -> None:
            self.output_dir = Path(output_dir)
            self.output_dir.mkdir(parents=True, exist_ok=True)

        async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
            assert isinstance(media_file, ImageFile)
            raw = Path(media_file.path).read_bytes()
            out = self.output_dir / f"story_{index}.jpg"
            out.write_bytes(raw)
            return NormalizedGalleryItem(
                path=out,
                kind="image",
                content_type="image/jpeg",
                filename=out.name,
                size_bytes=len(raw),
            )

    monkeypatch.setattr("services.pipeline.bs.download_dir", dl_dir)
    monkeypatch.setattr("services.pipeline.ParseService", lambda: StoryParseService())

    async def scenario() -> None:
        _, secret = await store.create("iphone-story")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: StoryParseService(),  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        await manager.startup()
        try:
            app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
            async with TestClient(TestServer(app)) as client:
                resp = await client.post(
                    "/api/v1/jobs?wait=15",
                    json={"text": f"Save {story_url}"},
                    headers={"Authorization": f"Bearer {secret}"},
                )
                assert resp.status == 200
                body = await resp.json()
                assert body["ok"] is True
                assert body["status"] == "ready"
                assert len(body["items"]) == 1
                assert body["items"][0]["kind"] == "image"
                assert body["items"][0]["content_type"] == "image/jpeg"
                assert body["items"][0]["download_path"] == f"/api/v1/jobs/{body['job_id']}/files/0"

                file_resp = await client.get(
                    body["items"][0]["download_path"],
                    headers={"Authorization": f"Bearer {secret}"},
                )
                assert file_resp.status == 200
                assert await file_resp.read() == b"\xff\xd8\xff\xe0STORY_JPEG_BYTES"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_relay_vk_prefix_does_not_collide_between_sibling_stories() -> None:
    import base64

    wrong_b64 = base64.urlsafe_b64encode(b"S:_I10001:VK:111111111").decode().rstrip("=")
    target_b64 = base64.urlsafe_b64encode(b"S:_I10001:VK:222222222").decode().rstrip("=")
    html = _make_ssr_html(
        {
            "unified_stories_with_notes": {
                "edges": [
                    {
                        "node": {
                            "id": wrong_b64,
                            "attachments": [
                                {"media": {"viewer_image": {"uri": "https://scontent.xx.fbcdn.net/v/wrong.jpg"}}}
                            ],
                        }
                    },
                    {
                        "node": {
                            "id": target_b64,
                            "attachments": [
                                {"media": {"viewer_image": {"uri": "https://scontent.xx.fbcdn.net/v/target.jpg"}}}
                            ],
                        }
                    },
                ]
            }
        }
    )
    res = asyncio.run(
        parse_facebook_story(
            f"https://www.facebook.com/stories/10001/{target_b64}",
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
        )
    )
    assert isinstance(res, FacebookStoryPhotoParseResult)
    assert isinstance(res.media, list) and res.media[0].url == "https://scontent.xx.fbcdn.net/v/target.jpg"


def test_reshared_sticker_prefers_reel_url_over_sticker_own_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_urls: list[str] = []

    async def fake_video(url: str, *, cookie: Any = None, proxy: str | None = None) -> FacebookVideoParseResult:
        captured_urls.append(url)
        return FacebookVideoParseResult(url=url, title="Reel", download_url=url, selected_cookie=COOKIE)

    monkeypatch.setattr("services.facebook_story.parse_facebook_video", fake_video)
    node = {
        "id": "StorySticker1",
        "story_overlays": [
            {
                "__typename": "StoryOverlayResharedFbShortsSticker",
                "id": "99999999",
                "owner": {"id": "88888888"},
                "target": {"permalink_url": "https://www.facebook.com/reel/123456789?mibextid=abc"},
            }
        ],
    }
    html = _make_ssr_html(_wrap_story("unified_stories", node))
    res = asyncio.run(
        parse_facebook_story(
            "https://www.facebook.com/stories/10001/StorySticker1",
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(html),
        )
    )
    assert captured_urls == ["https://www.facebook.com/reel/123456789"]
    assert res.raw_url == "https://www.facebook.com/stories/10001/StorySticker1"


def test_relative_meta_refresh_login_raises_login_required_and_duration_fallback() -> None:
    login_html = '<html><head><meta http-equiv="refresh" content="0;url=/login.php?next=%2Fstories"></head></html>'
    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            parse_facebook_story(
                "https://www.facebook.com/stories/10001/RelLogin",
                cookie=COOKIE,
                ssr_transport=_mock_html_transport(login_html),
            )
        )
    assert exc_info.value.cookie is not None

    node = {
        "id": "StoryDur1",
        "playable_duration_in_ms": 0,
        "length_in_second": 15,
        "videoDeliveryLegacyFields": {
            "browser_native_hd_url": "https://video.xx.fbcdn.net/v/story_dur.mp4",
            "width": 720,
            "height": 1280,
        },
    }
    res = asyncio.run(
        parse_facebook_story(
            "https://www.facebook.com/stories/10001/StoryDur1",
            cookie=COOKIE,
            ssr_transport=_mock_html_transport(_make_ssr_html(_wrap_story("unified_stories", node))),
        )
    )
    assert isinstance(res, FacebookStoryVideoParseResult)
    from parsehub.types import VideoRef

    assert isinstance(res.media, VideoRef) and res.media.duration == 15


def test_has_authenticated_facebook_viewer_checks_positive_and_zero_markers() -> None:
    assert has_authenticated_facebook_viewer('{"USER_ID":"123456","ACCOUNT_ID":"123456"}') is True
    assert has_authenticated_facebook_viewer('{"USER_ID":"0","ACCOUNT_ID":"0"}') is False
    assert has_authenticated_facebook_viewer('{"USER_ID":"123456","ACCOUNT_ID":"0"}') is False
    assert has_authenticated_facebook_viewer('{"USER_ID":"123456","is_logged_in":false}') is False
    assert has_authenticated_facebook_viewer("<html>anonymous shell</html>") is False
    assert has_authenticated_facebook_viewer("") is False


def test_probe_facebook_session_authed_and_redirects() -> None:
    authed_html = '<html><script>{"USER_ID":"123456","ACCOUNT_ID":"123456"}</script></html>'
    authed_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=authed_html)
    )
    assert asyncio.run(probe_facebook_session("c_user=123456; xs=tok", transport=authed_transport)) is True

    anon_html = '<html><script>{"USER_ID":"0","ACCOUNT_ID":"0"}</script></html>'
    anon_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=anon_html)
    )
    assert asyncio.run(probe_facebook_session("c_user=123456; xs=tok", transport=anon_transport)) is False

    login_redirect = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={"location": "https://www.facebook.com/login.php"})
    )
    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_facebook_session("c_user=123456; xs=tok", transport=login_redirect))

    root_redirect = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={"location": "https://www.facebook.com/"})
    )
    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_facebook_session("c_user=123456; xs=tok", transport=root_redirect))

    meta_login = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<meta http-equiv="refresh" content="0;url=/login.php">',
        )
    )
    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_facebook_session("c_user=123456; xs=tok", transport=meta_login))

    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_facebook_session("", transport=authed_transport))

