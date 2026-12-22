from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from parsehub import Platform
from parsehub.errors import (
    ContentUnavailableError,
    InvalidUrlError,
    LoginRequiredError,
    ParseError,
    UnsupportedError,
)
from parsehub.types import ImageFile, ImageParseResult

from core.shortcut_tokens import ShortcutTokenStore
from i18n import t_
from plugins.parse.reporters import MessageStatusReporter
from repo.settings import SettingsConfig
from services.cache import CacheEntry, CacheParseResult, PersistentCache, cache_scope_key
from services.cookie_health import cookie_health
from services.gallery_media import NormalizedGalleryItem
from services.instagram_story import (
    MAX_INSTAGRAM_STORY_ITEMS,
    STORY_ITEM_LIMIT_MESSAGE,
    InstagramStoryMultimediaParseResult,
    InstagramStoryPhotoParseResult,
    StoryItemLimitError,
    has_authenticated_instagram_viewer,
    parse_instagram_story,
    probe_instagram_session,
    validate_instagram_story_cookie,
)
from services.instagram_url import (
    canonicalize_instagram_story_url,
    is_instagram_story_url,
    is_instagram_user_bucket_url,
    parse_instagram_story_target,
)
from services.parser import ParseService
from services.shortcut_api import create_shortcut_app
from services.shortcut_jobs import ShortcutJobManager, _map_error, create_jobs_extension

COOKIE = "sessionid=ig_secret_session_987654321; ds_user_id=123456789"
AUTH_HTML_PREFIX = '<html><head></head><body><script type="application/json">{"viewerId":"123456789"}</script>'


def _make_ssr_html(payload: dict[str, Any], *, viewer_id: str | None = "123456789") -> str:
    viewer_script = (
        f'<script type="application/json">{json.dumps({"viewerId": viewer_id})}</script>'
        if viewer_id is not None
        else ""
    )
    data_script = f'<script type="application/json">{json.dumps(payload)}</script>'
    return f"<html><body>{viewer_script}{data_script}</body></html>"


def _mock_transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _photo_item(
    pk: str,
    url: str = "https://scontent.cdninstagram.com/v/photo_hd.jpg",
    *,
    width: int = 1080,
    height: int = 1920,
) -> dict[str, Any]:
    return {
        "pk": pk,
        "id": f"{pk}_123456789",
        "media_type": 1,
        "original_width": width,
        "original_height": height,
        "image_versions2": {
            "candidates": [
                {"url": "https://scontent.cdninstagram.com/v/photo_small.jpg", "width": 320, "height": 568},
                {"url": url, "width": width, "height": height},
            ]
        },
        "caption": {"text": f"caption-{pk}"},
    }


def _video_item(
    pk: str,
    *,
    video_versions: list[dict[str, Any]] | None = None,
    dash_manifest: str | None = None,
    has_audio: bool | None = True,
    original_width: int = 0,
    original_height: int = 0,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "pk": pk,
        "id": f"{pk}_123456789",
        "media_type": 2,
        "video_duration": 12.4,
        "image_versions2": {
            "candidates": [
                {"url": "https://scontent.cdninstagram.com/v/thumb.jpg", "width": 720, "height": 1280},
            ]
        },
    }
    if original_width:
        item["original_width"] = original_width
    if original_height:
        item["original_height"] = original_height
    if has_audio is not None:
        item["has_audio"] = has_audio
    if video_versions is not None:
        item["video_versions"] = video_versions
    if dash_manifest is not None:
        item["video_dash_manifest"] = dash_manifest
    return item


def _dash_xml(
    *,
    video_url: str = "https://scontent.cdninstagram.com/v/dash_1080.m4v",
    video_codecs: str = "avc1.640028",
    video_width: int = 1080,
    video_height: int = 1920,
    audio_url: str | None = "https://scontent.cdninstagram.com/v/dash_audio.m4a",
    audio_codecs: str = "mp4a.40.2",
) -> str:
    audio_block = ""
    if audio_url is not None:
        audio_block = f"""
        <AdaptationSet contentType="audio" mimeType="audio/mp4">
          <Representation id="a1" codecs="{audio_codecs}" bandwidth="128000">
            <BaseURL>{audio_url}</BaseURL>
          </Representation>
        </AdaptationSet>
        """
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="video" mimeType="video/mp4">
          <Representation id="v1" codecs="{video_codecs}"
            width="{video_width}" height="{video_height}" bandwidth="2500000">
            <BaseURL>{video_url}</BaseURL>
          </Representation>
        </AdaptationSet>
        {audio_block}
      </Period>
    </MPD>"""


# ── 1. URL Classification & Canonicalization ───────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected", "kind", "is_bucket"),
    [
        (
            "https://instagram.com/stories/Alice.Doe/3456789012345/?igsh=abc&utm_source=ig",
            "https://www.instagram.com/stories/alice.doe/3456789012345",
            "story_item",
            False,
        ),
        (
            "https://m.instagram.com/stories/Bob_99/999888777",
            "https://www.instagram.com/stories/bob_99/999888777",
            "story_item",
            False,
        ),
        (
            "https://www.instagram.com/stories/Alice.Doe/?hl=en",
            "https://www.instagram.com/stories/alice.doe",
            "user_bucket",
            True,
        ),
        (
            "https://m.instagram.com/stories/highlights/17999999999/?igsh=xyz",
            "https://www.instagram.com/stories/highlights/17999999999",
            "highlight",
            False,
        ),
        (
            "https://www.instagram.com/stories/highlights/17999999999/?story_media_id=3456789_987654&igsh=xyz",
            "https://www.instagram.com/stories/highlights/17999999999?story_media_id=3456789",
            "highlight",
            False,
        ),
        (
            "https://www.instagram.com/stories/highlights/17999999999/?story_media_id=3456789&story_media_id=3456789_111",
            "https://www.instagram.com/stories/highlights/17999999999?story_media_id=3456789",
            "highlight",
            False,
        ),
    ],
)
def test_canonicalize_instagram_story_variants(raw: str, expected: str, kind: str, is_bucket: bool) -> None:
    assert is_instagram_story_url(raw) is True
    assert is_instagram_user_bucket_url(raw) is is_bucket
    target = parse_instagram_story_target(raw)
    assert target.kind == kind
    assert target.canonical_url == expected
    assert canonicalize_instagram_story_url(raw) == expected


def test_mobile_highlight_short_s_links() -> None:
    # Standard base64 with padding
    tok_std = base64.b64encode(b"highlight:17890123456").decode()
    assert (
        canonicalize_instagram_story_url(f"https://www.instagram.com/s/{tok_std}?igsh=abc")
        == "https://www.instagram.com/stories/highlights/17890123456"
    )
    # URL-safe base64 without padding + story_media_id with _<uid>
    tok_unpadded = base64.urlsafe_b64encode(b"highlight:17890123456").decode().rstrip("=")
    assert (
        canonicalize_instagram_story_url(
            f"https://m.instagram.com/s/{tok_unpadded}?story_media_id=555666777_42&utm_medium=copy"
        )
        == "https://www.instagram.com/stories/highlights/17890123456?story_media_id=555666777"
    )

    # Invalid base64 or non-highlight payloads raise InvalidUrlError
    for bad in (
        "https://www.instagram.com/s/not!valid!b64",
        "https://www.instagram.com/s/a",
        f"https://www.instagram.com/s/{base64.urlsafe_b64encode(b'reel:12345').decode()}",
        f"https://www.instagram.com/s/{base64.urlsafe_b64encode(b'highlight:notdigits').decode()}",
        "https://www.instagram.com/stories/highlights/17890/?story_media_id=abc",
        "https://www.instagram.com/stories/highlights/17890/?story_media_id=111&story_media_id=222",
        "https://evil.instagram.com/stories/alice/123",
        "https://instagram.com.evil.com/stories/alice/123",
    ):
        assert is_instagram_story_url(bad) is False
        with pytest.raises(InvalidUrlError):
            canonicalize_instagram_story_url(bad)


def test_non_story_instagram_urls_stay_on_parsehub(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = ParseService()
    for url in (
        "https://www.instagram.com/p/C8abc123/",
        "https://www.instagram.com/reel/C8reel456/",
        "https://www.instagram.com/reels/C8reel456/",
        "https://www.instagram.com/alice/",
        "https://www.instagram.com/share/BA123456/",
    ):
        assert is_instagram_story_url(url) is False

    called_parsehub: list[str] = []

    async def fake_ph_parse(url: str, *, cookie: str | None = None, proxy: str | None = None) -> Any:
        called_parsehub.append(url)
        return ImageParseResult(title="post", photo=[])

    monkeypatch.setattr(svc.parser, "parse", fake_ph_parse)
    res = asyncio.run(svc.parse("https://www.instagram.com/p/C8abc123/"))
    assert isinstance(res, ImageParseResult)
    assert called_parsehub == ["https://www.instagram.com/p/C8abc123/"]


def test_parse_service_classify_and_get_raw_url_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = ParseService()
    direct_story = "https://m.instagram.com/stories/Alice/12345/?igsh=foo"
    assert svc.classify(direct_story) is Platform.INSTAGRAM
    assert svc.classify("https://www.instagram.com/s/aGlnaGxpZ2h0OjE3ODkw") is Platform.INSTAGRAM

    # Direct Story URL does NOT hit network in get_raw_url
    async def fail_network(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("network get_raw_url should not be called for direct story URLs")

    monkeypatch.setattr(svc.parser, "get_raw_url", fail_network)
    assert asyncio.run(svc.get_raw_url(direct_story)) == "https://www.instagram.com/stories/alice/12345"

    # /share/<code> resolves via ParseHub get_raw_url and canonicalizes if target is a Story
    async def resolve_share(url: str, *, proxy: str | None = None, clean_all: bool = True) -> str:
        assert url == "https://www.instagram.com/share/BA999/"
        return "https://www.instagram.com/stories/Alice/987654/?igsh=zzz"

    monkeypatch.setattr(svc.parser, "get_raw_url", resolve_share)
    assert asyncio.run(svc.get_raw_url("https://www.instagram.com/share/BA999/")) == (
        "https://www.instagram.com/stories/alice/987654"
    )


# ── 2. Both SSR Containers & Stream Selection ─────────────────────────────────


def test_parse_user_story_reels_media_and_highlight_connection() -> None:
    user_payload = {
        "data": {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [
                    {
                        "id": "12345",
                        "user": {"username": "alice"},
                        "items": [_photo_item("1001")],
                    }
                ]
            }
        }
    }
    html_user = _make_ssr_html(user_payload)
    res_user = asyncio.run(
        parse_instagram_story(
            "https://www.instagram.com/stories/alice/1001",
            cookie=COOKIE,
            ssr_transport=_mock_transport(lambda req: httpx.Response(200, text=html_user, request=req)),
        )
    )
    assert isinstance(res_user, InstagramStoryPhotoParseResult)
    assert res_user.platform is Platform.INSTAGRAM
    assert res_user.title == "@alice"
    assert COOKIE not in repr(res_user)
    assert "ig_secret_session_987654321" not in repr(res_user)

    hl_payload = {
        "data": {
            "xdt_api__v1__feed__reels_media__connection": {
                "edges": [
                    {
                        "node": {
                            "id": "highlight:17890",
                            "title": "Summer",
                            "user": {"username": "alice"},
                            "items": [_photo_item("2001"), _photo_item("2002")],
                        }
                    }
                ]
            }
        }
    }
    html_hl = _make_ssr_html(hl_payload)
    # Targeted highlight item
    res_hl_one = asyncio.run(
        parse_instagram_story(
            "https://www.instagram.com/stories/highlights/17890?story_media_id=2002_999",
            cookie=COOKIE,
            ssr_transport=_mock_transport(lambda req: httpx.Response(200, text=html_hl, request=req)),
        )
    )
    assert isinstance(res_hl_one, InstagramStoryPhotoParseResult)
    assert res_hl_one.story_pk == "2002"
    assert res_hl_one.title == "@alice · Summer"

    # Un-targeted highlight -> MultimediaParseResult
    res_hl_all = asyncio.run(
        parse_instagram_story(
            "https://www.instagram.com/stories/highlights/17890",
            cookie=COOKIE,
            ssr_transport=_mock_transport(lambda req: httpx.Response(200, text=html_hl, request=req)),
        )
    )
    assert isinstance(res_hl_all, InstagramStoryMultimediaParseResult)
    assert len(res_hl_all.media) == 2


def test_video_stream_selection_progressive_dash_vp9_and_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services import instagram_story as ig_mod

    # 1) video_versions omits width/height -> selects primary progressive MP4 (index 0) when no better DASH
    item_no_dims = _video_item(
        "3001",
        video_versions=[
            {"url": "https://scontent.cdninstagram.com/v/prog_primary.mp4"},
            {"url": "https://scontent.cdninstagram.com/v/prog_fallback.mp4"},
        ],
    )
    plan1 = ig_mod._extract_video_plan(item_no_dims)
    assert plan1 is not None
    assert plan1.progressive is not None
    assert plan1.progressive.url == "https://scontent.cdninstagram.com/v/prog_primary.mp4"
    assert plan1.dash is None

    # 2) DASH 8-bit H.264 + AAC strictly higher res than progressive -> picks DASH
    item_dash_better = _video_item(
        "3002",
        video_versions=[{"url": "https://scontent.cdninstagram.com/v/prog_720.mp4", "width": 720, "height": 1280}],
        dash_manifest=_dash_xml(video_width=1080, video_height=1920, video_codecs="avc1.640028"),
        has_audio=True,
    )
    plan2 = ig_mod._extract_video_plan(item_dash_better)
    assert plan2 is not None
    assert plan2.dash is not None
    assert plan2.progressive is None

    # 3) DASH VP9 higher res with progressive available -> avoids VP9 transcoding, keeps progressive
    item_vp9_skip = _video_item(
        "3003",
        video_versions=[{"url": "https://scontent.cdninstagram.com/v/prog_720.mp4", "width": 720, "height": 1280}],
        dash_manifest=_dash_xml(video_width=1080, video_height=1920, video_codecs="vp09.00.31.08"),
        has_audio=True,
    )
    plan3 = ig_mod._extract_video_plan(item_vp9_skip)
    assert plan3 is not None
    assert plan3.progressive is not None
    assert plan3.dash is None

    # 4) DASH VP9 ONLY (no progressive URLs) -> uses DASH
    item_vp9_only = _video_item(
        "3004",
        video_versions=[],
        dash_manifest=_dash_xml(video_width=1080, video_height=1920, video_codecs="vp09.00.31.08"),
        has_audio=True,
    )
    plan4 = ig_mod._extract_video_plan(item_vp9_only)
    assert plan4 is not None
    assert plan4.dash is not None
    assert plan4.dash.video.is_8bit_h264 is False

    # 5) Silent video (has_audio=False) with silent 8-bit H.264 DASH > 1280p -> uses DASH
    item_silent_dash = _video_item(
        "3005",
        video_versions=[{"url": "https://scontent.cdninstagram.com/v/prog_primary.mp4"}],
        dash_manifest=_dash_xml(video_width=1080, video_height=1920, video_codecs="avc1.640028", audio_url=None),
        has_audio=False,
    )
    plan5 = ig_mod._extract_video_plan(item_silent_dash)
    assert plan5 is not None
    assert plan5.dash is not None
    assert plan5.dash.audio is None

    # 6) Non-silent video (has_audio=True) with video-only DASH -> keeps progressive
    item_missing_audio = _video_item(
        "3006",
        video_versions=[{"url": "https://scontent.cdninstagram.com/v/prog_primary.mp4"}],
        dash_manifest=_dash_xml(video_width=1080, video_height=1920, video_codecs="avc1.640028", audio_url=None),
        has_audio=True,
    )
    plan6 = ig_mod._extract_video_plan(item_missing_audio)
    assert plan6 is not None
    assert plan6.progressive is not None
    assert plan6.dash is None


# ── 3. Fail-Closed Auth vs Expired-Story Disambiguation & Probes ──────────────


def test_viewer_marker_detection_fails_closed() -> None:
    assert has_authenticated_instagram_viewer('{"viewerId":"123456"}') is True
    assert has_authenticated_instagram_viewer('{"ds_user_id":"98765"}') is True
    assert has_authenticated_instagram_viewer('{"is_logged_in":true,"viewer":{"id":"42"}}') is True
    assert has_authenticated_instagram_viewer('{"viewerId":null}') is False
    assert has_authenticated_instagram_viewer('{"viewerId":"0"}') is False
    assert has_authenticated_instagram_viewer('{"is_logged_in":true}') is False
    assert has_authenticated_instagram_viewer('{"is_logged_in":false,"viewerId":"123456"}') is False
    assert has_authenticated_instagram_viewer("<html><body>degraded shell</body></html>") is False


def test_empty_cookie_seeds_last_failed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    class EmptyCfg:
        def roll_cookie(self, _platform_id: str) -> None:
            return None

        def roll_parser_proxy(self, _platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr("services.parser.pl_cfg", EmptyCfg())
    cookie_health._last_failed_url.pop("instagram", None)

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(svc.parse("https://m.instagram.com/stories/Alice/12345/?igsh=1"))
    assert exc_info.value.cookie is None
    assert cookie_health.last_failed_url("instagram") == "https://www.instagram.com/stories/alice/12345"


@pytest.mark.parametrize("redirect_path", ["/challenge/action/123/", "/checkpoint/required/"])
def test_challenge_or_checkpoint_raises_login_required_without_probe(redirect_path: str) -> None:
    requests_seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests_seen.append(str(req.url))
        return httpx.Response(302, headers={"location": f"https://www.instagram.com{redirect_path}"}, request=req)

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/12345",
                cookie=COOKIE,
                ssr_transport=_mock_transport(handler),
            )
        )
    assert exc_info.value.cookie is not None
    assert len(requests_seen) == 1  # No probe issued!


@pytest.mark.parametrize("status_code", [407, 429, 500, 503])
def test_probe_upstream_errors_propagate_as_parse_error(status_code: int) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/stories/alice/12345":
            return httpx.Response(
                302,
                headers={"location": "https://www.instagram.com/accounts/login/?next=/stories/alice/12345/"},
                request=req,
            )
        return httpx.Response(status_code, text="upstream error", request=req)

    with pytest.raises(ParseError) as exc_info:
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/12345",
                cookie=COOKIE,
                ssr_transport=_mock_transport(handler),
            )
        )
    assert not isinstance(exc_info.value, ContentUnavailableError)
    assert str(status_code) in str(exc_info.value)


def test_probe_timeout_propagates_as_parse_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/stories/alice/12345":
            return httpx.Response(
                302,
                headers={"location": "https://www.instagram.com/accounts/login/?next_url=/stories/alice/12345/"},
                request=req,
            )
        raise httpx.ReadTimeout("probe timed out", request=req)

    with pytest.raises(ParseError):
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/12345",
                cookie=COOKIE,
                ssr_transport=_mock_transport(handler),
            )
        )


def test_expired_story_disambiguation_authenticated_404_and_profile_redirect() -> None:
    # Case A: probe returns 404 while logged in -> ContentUnavailableError
    def handler_404(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/stories/alice/12345":
            return httpx.Response(
                302,
                headers={"location": "https://www.instagram.com/accounts/login/?next=/stories/alice/12345/"},
                request=req,
            )
        assert req.url.path == "/stories/alice/"
        return httpx.Response(404, text='<html>{"viewerId":"123456"}</html>', request=req)

    with pytest.raises(ContentUnavailableError):
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/12345",
                cookie=COOKIE,
                ssr_transport=_mock_transport(handler_404),
            )
        )

    # Case B: probe redirects to /alice/ with authenticated viewer -> ContentUnavailableError
    def handler_profile(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/stories/alice/12345":
            return httpx.Response(
                302,
                headers={"location": "https://www.instagram.com/accounts/login/?next=/stories/alice/12345/"},
                request=req,
            )
        if req.url.path == "/stories/alice/":
            return httpx.Response(302, headers={"location": "https://www.instagram.com/alice/"}, request=req)
        return httpx.Response(200, text='<html>{"ds_user_id":"123456"}</html>', request=req)

    with pytest.raises(ContentUnavailableError):
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/12345",
                cookie=COOKIE,
                ssr_transport=_mock_transport(handler_profile),
            )
        )

    # Case C: probe returns 200 degraded anonymous shell -> fails closed with LoginRequiredError + SecretCookie
    def handler_degraded(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/stories/alice/12345":
            return httpx.Response(
                302,
                headers={"location": "https://www.instagram.com/accounts/login/?next=/stories/alice/12345/"},
                request=req,
            )
        return httpx.Response(200, text="<html><body>anonymous shell</body></html>", request=req)

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/12345",
                cookie=COOKIE,
                ssr_transport=_mock_transport(handler_degraded),
            )
        )
    assert exc_info.value.cookie is not None

    # Reusable validate_instagram_story_cookie succeeds on authenticated 404 (expired story, healthy cookie)
    asyncio.run(
        validate_instagram_story_cookie(
            "https://www.instagram.com/stories/alice/12345",
            cookie=COOKIE,
            transport=_mock_transport(handler_404),
        )
    )
    # Reusable probe_instagram_session returns True on authenticated HTML
    assert (
        asyncio.run(
            probe_instagram_session(
                COOKIE,
                transport=_mock_transport(lambda req: httpx.Response(200, text='{"viewerId":"42"}', request=req)),
            )
        )
        is True
    )


def test_user_bucket_and_highlight_redirects_fail_closed_without_probe() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(302, headers={"location": "https://www.instagram.com/"}, request=req)

    for url in (
        "https://www.instagram.com/stories/alice",
        "https://www.instagram.com/stories/highlights/17890",
    ):
        seen.clear()
        with pytest.raises(LoginRequiredError) as exc_info:
            asyncio.run(parse_instagram_story(url, cookie=COOKIE, ssr_transport=_mock_transport(handler)))
        assert exc_info.value.cookie is not None
        assert len(seen) == 1


# ── 4. Bare Bucket Cache Bypass ───────────────────────────────────────────────


def test_bare_user_bucket_bypasses_persistent_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    db_calls: list[str] = []

    class FakeSessionCtx:
        async def __aenter__(self) -> Any:
            db_calls.append("enter")
            raise AssertionError("DB should not be touched for bare user bucket")

        async def __aexit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr("services.cache.get_session", lambda: FakeSessionCtx())
    pc = PersistentCache(disable=False)
    bucket_url = "https://www.instagram.com/stories/alice"
    bucket_key = cache_scope_key(42, bucket_url)
    entry = CacheEntry(parse_result=CacheParseResult(title="@alice", content=""))

    assert asyncio.run(pc.get(bucket_key)) is None
    asyncio.run(pc.set(bucket_key, bucket_url, entry))
    assert db_calls == []

    # Immutable permalink IS cacheable (attempts DB access)
    item_url = "https://www.instagram.com/stories/alice/12345"
    with pytest.raises(AssertionError, match="DB should not be touched"):
        asyncio.run(pc.get(cache_scope_key(42, item_url)))


# ── 5. Coalesced story_pk Re-Extraction Under Index Drift ─────────────────────


def test_multi_item_story_pk_reextraction_under_index_drift_coalesces_to_one_ssr_fetch(tmp_path: Path) -> None:
    initial_payload = {
        "data": {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [
                    {
                        "id": "12345",
                        "user": {"username": "alice"},
                        "items": [
                            _photo_item("101", "https://scontent.cdninstagram.com/v/old_101.jpg"),
                            _photo_item("102", "https://scontent.cdninstagram.com/v/old_102.jpg"),
                            _photo_item("103", "https://scontent.cdninstagram.com/v/old_103.jpg"),
                        ],
                    }
                ]
            }
        }
    }
    # On download, items shifted indices (new 999 inserted at 0, order permuted) and CDN URLs refreshed!
    drifted_payload = {
        "data": {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [
                    {
                        "id": "12345",
                        "user": {"username": "alice"},
                        "items": [
                            _photo_item("999", "https://scontent.cdninstagram.com/v/fresh_999.jpg"),
                            _photo_item("103", "https://scontent.cdninstagram.com/v/fresh_103.jpg"),
                            _photo_item("101", "https://scontent.cdninstagram.com/v/fresh_101.jpg"),
                            _photo_item("102", "https://scontent.cdninstagram.com/v/fresh_102.jpg"),
                        ],
                    }
                ]
            }
        }
    }
    ssr_calls = 0

    def ssr_handler(req: httpx.Request) -> httpx.Response:
        nonlocal ssr_calls
        ssr_calls += 1
        body = _make_ssr_html(initial_payload if ssr_calls == 1 else drifted_payload)
        return httpx.Response(200, text=body, request=req)

    cdn_urls_fetched: list[str] = []

    def cdn_handler(req: httpx.Request) -> httpx.Response:
        cdn_urls_fetched.append(str(req.url))
        name = req.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=f"BYTES:{name}".encode(), request=req)

    res = asyncio.run(
        parse_instagram_story(
            "https://www.instagram.com/stories/alice",
            cookie=COOKIE,
            ssr_transport=_mock_transport(ssr_handler),
            cdn_transport=_mock_transport(cdn_handler),
        )
    )
    assert isinstance(res, InstagramStoryMultimediaParseResult)
    assert ssr_calls == 1

    dl = asyncio.run(res.download(tmp_path))
    assert ssr_calls == 2  # Exactly ONE coalesced SSR re-extraction fetch for all 3 items!
    assert isinstance(dl.media, list)
    assert len(dl.media) == 3
    assert [Path(f.path).read_bytes() for f in dl.media] == [
        b"BYTES:fresh_101.jpg",
        b"BYTES:fresh_102.jpg",
        b"BYTES:fresh_103.jpg",
    ]


# ── 6. Unsupported-Frame Skipping, 30-Item Cap & Error Visibility ─────────────


def test_unsupported_frames_skipped_and_30_item_cap_maps_to_413() -> None:
    mixed_payload = {
        "data": {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [
                    {
                        "id": "12345",
                        "user": {"username": "alice"},
                        "items": [
                            {"pk": "5001", "media_type": 8},  # unsupported frame
                            _photo_item("5002"),
                        ],
                    }
                ]
            }
        }
    }
    res = asyncio.run(
        parse_instagram_story(
            "https://www.instagram.com/stories/alice",
            cookie=COOKIE,
            ssr_transport=_mock_transport(
                lambda req: httpx.Response(200, text=_make_ssr_html(mixed_payload), request=req)
            ),
        )
    )
    assert isinstance(res, InstagramStoryPhotoParseResult)
    assert res.story_pk == "5002"

    # 31 items -> StoryItemLimitError (subclass of UnsupportedError) -> HTTP 413 too_many_items
    over_limit_payload = {
        "data": {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [
                    {
                        "id": "12345",
                        "user": {"username": "alice"},
                        "items": [_photo_item(str(6000 + i)) for i in range(MAX_INSTAGRAM_STORY_ITEMS + 1)],
                    }
                ]
            }
        }
    }
    with pytest.raises(StoryItemLimitError) as exc_info:
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice",
                cookie=COOKIE,
                ssr_transport=_mock_transport(
                    lambda req: httpx.Response(200, text=_make_ssr_html(over_limit_payload), request=req)
                ),
            )
        )
    assert isinstance(exc_info.value, UnsupportedError)
    status, code, msg = _map_error(exc_info.value)
    assert status == 413
    assert code == "too_many_items"
    assert "30" in msg
    # Verify localized i18n strings exist for en-us and vi-vn
    assert "30" in t_["en-us"](STORY_ITEM_LIMIT_MESSAGE)
    assert "30" in t_["vi-vn"](STORY_ITEM_LIMIT_MESSAGE)


def test_instagram_story_preserves_non_facebook_error_visibility() -> None:
    sent_texts: list[str] = []

    class FakeChat:
        id = -1001234
        type = "supergroup"

    class FakeMsg:
        id = 10
        chat = FakeChat()
        command = None
        text = "https://www.instagram.com/stories/alice/12345"
        caption = None

    class FakeSender:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def text(self, text: str, **kwargs: Any) -> Any:
            sent_texts.append(text)
            return None

    async def scenario() -> None:
        cfg_visible = SettingsConfig(hide_error=False, keep_error_log=True)
        rep = MessageStatusReporter(
            None,  # type: ignore[arg-type]
            FakeMsg(),  # type: ignore[arg-type]
            t=t_["en-us"],
            config=cfg_visible,
            is_facebook=False,
        )
        # Monkeypatch MessageSender on module-level? Use _edit_text override for clean unit check
        async def record_edit(text: str, **kwargs: Any) -> None:
            sent_texts.append(text)

        rep._edit_text = record_edit  # type: ignore[method-assign]
        await rep.report_error("Parsing", StoryItemLimitError())
        assert len(sent_texts) == 1
        assert "30" in sent_texts[0]

        sent_texts.clear()
        cfg_hidden = SettingsConfig(hide_error=True, keep_error_log=False)
        rep_hidden = MessageStatusReporter(
            None,  # type: ignore[arg-type]
            FakeMsg(),  # type: ignore[arg-type]
            t=t_["en-us"],
            config=cfg_hidden,
            is_facebook=False,
        )
        rep_hidden._edit_text = record_edit  # type: ignore[method-assign]
        await rep_hidden.report_error("Parsing", StoryItemLimitError())
        assert sent_texts == []

    asyncio.run(scenario())


# ── 7. End-to-End ShortcutJobManager Pass ─────────────────────────────────────


def test_shortcut_job_manager_e2e_instagram_share_to_story_and_413(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    share_url = "https://www.instagram.com/share/BA777/"
    canonical_story = "https://www.instagram.com/stories/alice/777001"
    over_limit_url = "https://www.instagram.com/stories/overlimit"

    story_html = _make_ssr_html(
        {
            "data": {
                "xdt_api__v1__feed__reels_media": {
                    "reels_media": [
                        {
                            "id": "777",
                            "user": {"username": "alice"},
                            "items": [_photo_item("777001", "https://scontent.cdninstagram.com/v/ig_story.jpg")],
                        }
                    ]
                }
            }
        }
    )
    over_html = _make_ssr_html(
        {
            "data": {
                "xdt_api__v1__feed__reels_media": {
                    "reels_media": [
                        {
                            "id": "888",
                            "user": {"username": "overlimit"},
                            "items": [_photo_item(str(8000 + i)) for i in range(MAX_INSTAGRAM_STORY_ITEMS + 1)],
                        }
                    ]
                }
            }
        }
    )

    def ssr_handler(req: httpx.Request) -> httpx.Response:
        if "overlimit" in str(req.url):
            return httpx.Response(200, text=over_html, request=req)
        return httpx.Response(200, text=story_html, request=req)

    def cdn_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"\xff\xd8\xff\xe0IG_STORY_JPEG", request=req)

    parsed_inputs: list[str] = []

    class IgStoryParseService:
        def extract_candidate_urls(self, text: str | None, limit: int = 10) -> list[str]:
            return ParseService().extract_candidate_urls(text, limit=limit)

        def is_facebook(self, url: str | None) -> bool:
            return False

        def get_platform(self, url: str) -> Platform:
            return Platform.INSTAGRAM

        async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
            if "share/BA777" in url:
                return canonical_story
            return canonicalize_instagram_story_url(url)

        async def parse(self, url: str) -> Any:
            parsed_inputs.append(url)
            return await parse_instagram_story(
                url,
                cookie=COOKIE,
                ssr_transport=_mock_transport(ssr_handler),
                cdn_transport=_mock_transport(cdn_handler),
            )

    class FakeNormalizer:
        def __init__(self, output_dir: Path) -> None:
            self.output_dir = Path(output_dir)
            self.output_dir.mkdir(parents=True, exist_ok=True)

        async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
            assert isinstance(media_file, ImageFile)
            raw = Path(media_file.path).read_bytes()
            out = self.output_dir / f"ig_story_{index}.jpg"
            out.write_bytes(raw)
            return NormalizedGalleryItem(
                path=out,
                kind="image",
                content_type="image/jpeg",
                filename=out.name,
                size_bytes=len(raw),
            )

    monkeypatch.setattr("services.pipeline.bs.download_dir", dl_dir)
    monkeypatch.setattr("services.pipeline.ParseService", lambda: IgStoryParseService())

    async def scenario() -> None:
        _, secret = await store.create("iphone-ig-story")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: IgStoryParseService(),  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        await manager.startup()
        try:
            app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
            async with TestClient(TestServer(app)) as client:
                # 1) /share/<code> resolves to canonical Story URL and passes it to parse()
                resp = await client.post(
                    "/api/v1/jobs?wait=15",
                    json={"text": f"Save {share_url}"},
                    headers={"Authorization": f"Bearer {secret}"},
                )
                assert resp.status == 200
                body = await resp.json()
                assert body["ok"] is True
                assert body["status"] == "ready"
                assert parsed_inputs == [canonical_story]
                file_resp = await client.get(
                    body["items"][0]["download_path"],
                    headers={"Authorization": f"Bearer {secret}"},
                )
                assert file_resp.status == 200
                assert await file_resp.read() == b"\xff\xd8\xff\xe0IG_STORY_JPEG"

                # 2) > 30 items returns HTTP 413 too_many_items
                resp_413 = await client.post(
                    "/api/v1/jobs?wait=15",
                    json={"text": over_limit_url},
                    headers={"Authorization": f"Bearer {secret}"},
                )
                assert resp_413.status == 413
                body_413 = await resp_413.json()
                assert body_413["ok"] is False
                assert body_413["error"] == "too_many_items"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_validate_instagram_story_cookie_rejects_anonymous_highlight_shell() -> None:
    # Degraded anonymous Highlight HTML containing an empty connection shell without viewer markers
    anon_html = _make_ssr_html(
        {
            "xdt_api__v1__feed__reels_media__connection": {
                "edges": [{"node": {"id": "highlight:17895", "items": []}}]
            }
        },
        viewer_id=None,
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=anon_html, request=req))
    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            validate_instagram_story_cookie(
                "https://www.instagram.com/stories/highlights/17895/",
                cookie=COOKIE,
                transport=transport,
            )
        )
    assert exc_info.value.cookie is not None


def test_select_target_reel_does_not_return_wrong_highlight_or_other_user_tray() -> None:
    wrong_hl_html = _make_ssr_html(
        {
            "xdt_api__v1__feed__reels_media__connection": {
                "edges": [{"node": {"id": "highlight:11111", "items": [_photo_item("1")]}}]
            }
        },
        viewer_id="123456789",
    )
    with pytest.raises(ContentUnavailableError):
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/highlights/99999/",
                cookie=COOKIE,
                ssr_transport=httpx.MockTransport(lambda req: httpx.Response(200, text=wrong_hl_html, request=req)),
            )
        )

    other_user_html = _make_ssr_html(
        {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [{"user": {"username": "bob"}, "items": [_photo_item("2")]}]
            }
        },
        viewer_id="123456789",
    )
    with pytest.raises(ContentUnavailableError):
        asyncio.run(
            parse_instagram_story(
                "https://www.instagram.com/stories/alice/",
                cookie=COOKIE,
                ssr_transport=httpx.MockTransport(lambda req: httpx.Response(200, text=other_user_html, request=req)),
            )
        )


def test_parse_instagram_story_does_not_record_success_before_download(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    from services.cookie_health import CookieHealth

    story_url = "https://www.instagram.com/stories/alice/101"
    html = _make_ssr_html(
        {
            "xdt_api__v1__feed__reels_media": {
                "reels_media": [{"user": {"username": "alice"}, "items": [_photo_item("101")]}]
            }
        },
        viewer_id="123456789",
    )

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> SecretStr | None:
            return SecretStr(COOKIE) if platform_id == "instagram" else None

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    async def fake_parse_ig(url: str, *, cookie: Any = None, proxy: str | None = None) -> Any:
        return await parse_instagram_story(
            url,
            cookie=cookie,
            proxy=proxy,
            ssr_transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html, request=req)),
        )

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    monkeypatch.setattr("services.parser.parse_instagram_story", fake_parse_ig)

    asyncio.run(svc.parse(story_url))
    # Success must only be recorded by ParsePipeline after download completes.
    assert health.get(COOKIE) is None

