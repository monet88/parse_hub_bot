from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from parsehub import Platform
from parsehub.errors import ContentUnavailableError, LoginRequiredError, UnsupportedError
from parsehub.types import ImageFile, ImageRef

from services.facebook_photo_post import (
    FacebookPhotoPostMultimediaParseResult,
    FacebookPhotoPostPhotoParseResult,
    FacebookVideoOnlyPostError,
    is_facebook_post_url,
    parse_facebook_photo_post,
)
from services.parser import ParseService

_FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "facebook"


def _make_ssr_html(*payloads: dict[str, object]) -> str:
    scripts = "".join(
        f'<script type="application/json">{json.dumps(p)}</script>' for p in payloads
    )
    return f"<html><body>{scripts}</body></html>"


def _fixture_transport(name: str) -> httpx.MockTransport:
    html = (_FIXTURE_DIR / name).read_text(encoding="utf-8")
    return httpx.MockTransport(lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=html))


def _story_with_photos(
    *,
    permalink: str,
    photos: list[dict[str, object]],
    post_id: str | None = None,
    caption: str = "",
) -> dict[str, object]:
    story: dict[str, object] = {
        "__typename": "Story",
        "permalink_url": permalink,
        "attachments": [
            {
                "styles": {
                    "attachment": {
                        "url": permalink,
                        "all_subattachments": {
                            "count": len(photos),
                            "nodes": [{"media": media} for media in photos],
                        },
                    }
                }
            }
        ],
    }
    if post_id is not None:
        story["post_id"] = post_id
    if caption:
        story["message"] = {"text": caption}
    return story


def test_is_facebook_post_url_matches_only_feed_posts() -> None:
    assert is_facebook_post_url("https://www.facebook.com/page/posts/pfbid02AbC123") is True
    assert is_facebook_post_url("https://www.facebook.com/page/posts/123456789") is True
    assert is_facebook_post_url("https://www.facebook.com/groups/111/posts/222") is True
    assert is_facebook_post_url("https://www.facebook.com/groups/111/permalink/222") is True
    assert is_facebook_post_url("https://www.facebook.com/story.php?story_fbid=111&id=222") is True
    assert is_facebook_post_url("https://www.facebook.com/permalink.php?story_fbid=111&id=222") is True

    assert is_facebook_post_url("https://www.facebook.com/watch/?v=123") is False
    assert is_facebook_post_url("https://www.facebook.com/reel/123456") is False
    assert is_facebook_post_url("https://www.facebook.com/page/videos/123456") is False
    assert is_facebook_post_url("https://www.facebook.com/stories/123/abc=") is False
    assert is_facebook_post_url("https://www.facebook.com/share/p/1DqZXCdQmP/") is False


def test_single_photo_post_parse_and_download(tmp_path: Path) -> None:
    url = "https://www.facebook.com/page/posts/pfbid0Single123"
    photo_url = "https://scontent.fna.fbcdn.net/v/t39/single_full.jpg"
    ssr_transport = _fixture_transport("single_photo.html")
    cdn_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "image/jpeg"}, content=_FAKE_PNG)
    )
    res = asyncio.run(
        parse_facebook_photo_post(
            url,
            cookie="c_user=1; xs=tok",
            ssr_transport=ssr_transport,
            cdn_transport=cdn_transport,
        )
    )
    assert isinstance(res, FacebookPhotoPostPhotoParseResult)
    assert res.platform is Platform.FACEBOOK
    assert res.raw_url == url
    assert res.content == "Hello photo"
    assert isinstance(res.media, list) and len(res.media) == 1
    assert isinstance(res.media[0], ImageRef) and res.media[0].url == photo_url

    dl = asyncio.run(res.download(path=str(tmp_path)))
    assert isinstance(dl.media, list) and len(dl.media) == 1
    assert isinstance(dl.media[0], ImageFile)
    assert dl.media[0].path.name == "post_photo.jpg"
    assert dl.media[0].path.exists()


def test_multi_photo_album_orders_dedups_and_ignores_neighbor_story(tmp_path: Path) -> None:
    target_url = "https://www.facebook.com/LoanLamcloset/posts/pfbid02TargetPost"
    neighbor_url = "https://www.facebook.com/OtherPage/posts/pfbid02NeighborPost"
    u1 = "https://scontent.fna.fbcdn.net/v/t39/p1_full.jpg"
    u2 = "https://scontent.fna.fbcdn.net/v/t39/p2_full.jpg"
    u3 = "https://scontent.fna.fbcdn.net/v/t39/p3_full.jpg"
    neighbor_img = "https://scontent.fna.fbcdn.net/v/t39/neighbor.jpg"

    neighbor_story = _story_with_photos(
        permalink=neighbor_url,
        photos=[
            {
                "__typename": "Photo",
                "id": "9999",
                "is_playable": False,
                "viewer_image": {"uri": neighbor_img, "width": 2048, "height": 2048},
            }
        ],
    )
    target_story = _story_with_photos(
        permalink=target_url,
        photos=[
            {
                "__typename": "Photo",
                "id": "101",
                "is_playable": False,
                "image": {"uri": "https://scontent.fna.fbcdn.net/v/t39/p1_small.jpg", "width": 443, "height": 590},
                "viewer_image": {"uri": u1, "width": 1086, "height": 1448},
            },
            # Duplicate id should be ignored.
            {
                "__typename": "Photo",
                "id": "101",
                "is_playable": False,
                "viewer_image": {
                    "uri": "https://scontent.fna.fbcdn.net/v/t39/p1_dup.jpg",
                    "width": 1086,
                    "height": 1448,
                },
            },
            # Cropped/static URLs must be rejected while valid full image is kept.
            {
                "__typename": "Photo",
                "id": "102",
                "is_playable": False,
                "image": {"uri": "https://static.xx.fbcdn.net/rsrc.php/icon.png", "width": 100, "height": 100},
                "viewer_image": {"uri": u2, "width": 1086, "height": 1448},
            },
            {
                "__typename": "Photo",
                "id": "103",
                "is_playable": False,
                "viewer_image": {"uri": u3, "width": 1126, "height": 1041},
            },
            # Non-CDN / cropped thumbnail only must be dropped.
            {
                "__typename": "Photo",
                "id": "104",
                "is_playable": False,
                "image": {"uri": "https://evil.example/photo.jpg", "width": 1000, "height": 1000},
                "viewer_image": {
                    "uri": "https://scontent.fna.fbcdn.net/v/t39/p100x100/crop.jpg",
                    "width": 100,
                    "height": 100,
                },
            },
        ],
    )
    html = _make_ssr_html(neighbor_story, target_story)
    ssr_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=html)
    )
    cdn_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "image/jpeg"}, content=_FAKE_PNG)
    )

    res = asyncio.run(
        parse_facebook_photo_post(
            target_url,
            cookie="c_user=1; xs=tok",
            ssr_transport=ssr_transport,
            cdn_transport=cdn_transport,
        )
    )
    assert isinstance(res, FacebookPhotoPostMultimediaParseResult)
    assert isinstance(res.media, list)
    assert [m.url for m in res.media if isinstance(m, ImageRef)] == [u1, u2, u3]

    dl = asyncio.run(res.download(path=str(tmp_path)))
    assert isinstance(dl.media, list) and len(dl.media) == 3
    assert [f.path.name for f in dl.media] == ["post_00.jpg", "post_01.jpg", "post_02.jpg"]


def test_legacy_album_fixture_extracts_photos() -> None:
    url = "https://www.facebook.com/page/posts/pfbid0LegacyAlbum"
    res = asyncio.run(
        parse_facebook_photo_post(
            url,
            cookie="c_user=1; xs=tok",
            ssr_transport=_fixture_transport("legacy_album.html"),
        )
    )
    assert isinstance(res, FacebookPhotoPostMultimediaParseResult)
    assert res.content == "Legacy album"
    assert [m.url for m in res.media if isinstance(m, ImageRef)] == [
        "https://scontent.fna.fbcdn.net/v/t39/legacy_p1.jpg",
        "https://scontent.fna.fbcdn.net/v/t39/legacy_p2.jpg",
    ]


def test_layout_specific_album_containers_extract_dedupe_and_download(tmp_path: Path) -> None:
    url = "https://www.facebook.com/page/posts/pfbid02FrameAlbum"
    urls = [f"https://scontent.fna.fbcdn.net/v/t39/frame_p{i}.jpg" for i in range(1, 5)]
    ssr_transport = _fixture_transport("frame_layout_album.html")
    cdn_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "image/jpeg"}, content=_FAKE_PNG)
    )

    res = asyncio.run(
        parse_facebook_photo_post(
            url,
            cookie="c_user=1; xs=tok",
            ssr_transport=ssr_transport,
            cdn_transport=cdn_transport,
        )
    )
    assert isinstance(res, FacebookPhotoPostMultimediaParseResult)
    assert res.content == "Frame layout album"
    assert [m.url for m in res.media if isinstance(m, ImageRef)] == urls

    dl = asyncio.run(res.download(path=str(tmp_path)))
    assert [f.path.name for f in dl.media if isinstance(f, ImageFile)] == [
        "post_00.jpg",
        "post_01.jpg",
        "post_02.jpg",
        "post_03.jpg",
    ]


def test_mixed_photo_and_video_post_raises_unsupported() -> None:
    url = "https://www.facebook.com/page/posts/pfbid02Mixed123"
    with pytest.raises(UnsupportedError) as exc_info:
        asyncio.run(
            parse_facebook_photo_post(
                url,
                cookie="c_user=1; xs=tok",
                ssr_transport=_fixture_transport("mixed_post.html"),
            )
        )
    assert not isinstance(exc_info.value, FacebookVideoOnlyPostError)


def test_video_only_post_raises_video_only_signal() -> None:
    url = "https://www.facebook.com/page/posts/pfbid02VideoOnly123"
    with pytest.raises(FacebookVideoOnlyPostError) as exc_info:
        asyncio.run(
            parse_facebook_photo_post(
                url,
                cookie="c_user=1; xs=tok",
                ssr_transport=_fixture_transport("video_only_post.html"),
            )
        )
    assert exc_info.value.video_url == "https://www.facebook.com/watch/?v=8001"


def test_video_only_story_wrapper_extracts_reel_url_and_keeps_multi_video_ambiguous() -> None:
    story_url = "https://www.facebook.com/story.php?id=61597191621820&story_fbid=122107014855573054"
    reel_story: dict[str, object] = {
        "__typename": "Story",
        "post_id": "122107014855573054",
        "permalink_url": "https://www.facebook.com/reel/2003201313994224/",
        "attachments": [
            {
                "media": {"__typename": "Video", "id": "2003201313994224"},
                "styles": {
                    "attachment": {
                        "url": "https://www.facebook.com/reel/2003201313994224/",
                        "media": {
                            "__typename": "Video",
                            "id": "2003201313994224",
                            "url": "https://www.facebook.com/reel/2003201313994224/",
                            "permalink_url": "https://www.facebook.com/reel/2003201313994224/",
                        },
                    }
                },
            }
        ],
    }
    reel_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=_make_ssr_html(reel_story))
    )
    with pytest.raises(FacebookVideoOnlyPostError) as reel_exc:
        asyncio.run(parse_facebook_photo_post(story_url, cookie="c_user=1; xs=tok", ssr_transport=reel_transport))
    assert reel_exc.value.video_url == "https://www.facebook.com/reel/2003201313994224"

    multi_video_story: dict[str, object] = {
        "__typename": "Story",
        "post_id": "122107014855573054",
        "permalink_url": story_url,
        "attachments": [
            {
                "styles": {
                    "attachment": {
                        "all_subattachments": {
                            "nodes": [
                                {"media": {"__typename": "Video", "id": "101", "is_playable": True}},
                                {"media": {"__typename": "Video", "id": "102", "is_playable": True}},
                            ]
                        }
                    }
                }
            }
        ],
    }
    multi_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=_make_ssr_html(multi_video_story))
    )
    with pytest.raises(FacebookVideoOnlyPostError) as multi_exc:
        asyncio.run(parse_facebook_photo_post(story_url, cookie="c_user=1; xs=tok", ssr_transport=multi_transport))
    assert multi_exc.value.video_url is None


def test_story_redirect_to_reel_raises_video_only_with_reel_url() -> None:
    story_url = "https://www.facebook.com/story.php?id=61580091831881&story_fbid=122152906953003061"
    reel_url = "https://www.facebook.com/reel/1720493526383579/"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/story.php":
            return httpx.Response(302, headers={"location": reel_url})
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body>reel</body></html>")

    with pytest.raises(FacebookVideoOnlyPostError) as exc_info:
        asyncio.run(
            parse_facebook_photo_post(
                story_url,
                cookie="c_user=1; xs=tok",
                ssr_transport=httpx.MockTransport(handler),
            )
        )
    assert exc_info.value.video_url == "https://www.facebook.com/reel/1720493526383579"


def test_login_redirect_and_missing_post_raise_expected_errors() -> None:
    url = "https://www.facebook.com/page/posts/pfbid02Auth123"
    login_transport = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={"location": "https://www.facebook.com/login.php"})
    )
    with pytest.raises(LoginRequiredError):
        asyncio.run(parse_facebook_photo_post(url, cookie="c_user=1; xs=tok", ssr_transport=login_transport))

    meta_login = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<meta http-equiv="refresh" content="0;url=/login.php">',
        )
    )
    with pytest.raises(LoginRequiredError):
        asyncio.run(parse_facebook_photo_post(url, cookie="c_user=1; xs=tok", ssr_transport=meta_login))

    empty_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=_make_ssr_html({"other": 1}))
    )
    with pytest.raises(ContentUnavailableError):
        asyncio.run(parse_facebook_photo_post(url, cookie="c_user=1; xs=tok", ssr_transport=empty_transport))


def test_parser_prefers_photo_post_over_unrelated_ytdlp_video() -> None:
    share_url = "https://www.facebook.com/share/p/1DqZXCdQmP/"
    canonical = "https://www.facebook.com/LoanLamcloset/posts/pfbid02Nv7ZS4ZguweisMYsGH6td87gLcb3wj3ZNfy4iYjVm7KUGyXvvGRMJCYiXHMYaeRal"
    fake_photo_res = FacebookPhotoPostPhotoParseResult(
        url=canonical,
        item=type(
            "FakeItem",
            (),
            {
                "media_id": "1",
                "photo": type(
                    "FakePhoto",
                    (),
                    {"url": "https://scontent.fna.fbcdn.net/v/t39/a.jpg", "width": 1000, "height": 1000, "tier": 4},
                )(),
            },
        )(),
    )
    from types import SimpleNamespace

    ps = ParseService()
    fake_cfg = SimpleNamespace(roll_cookie=lambda _p: None, roll_parser_proxy=lambda _p: None)
    with (
        patch("services.parser.resolve_facebook_url", new=AsyncMock(return_value=canonical)),
        patch(
            "services.parser.parse_facebook_photo_post",
            new=AsyncMock(return_value=fake_photo_res),
        ) as mock_photo,
        patch(
            "services.parser.parse_facebook_video",
            new=AsyncMock(side_effect=AssertionError("photo posts must not fall through to yt-dlp")),
        ) as mock_video,
        patch("services.parser.pl_cfg", fake_cfg),
    ):
        result = asyncio.run(ps._parse_facebook(share_url))
    assert result is fake_photo_res
    mock_photo.assert_awaited_once()
    mock_video.assert_not_awaited()


def test_parser_uses_video_adapter_for_video_only_post() -> None:
    from types import SimpleNamespace

    share_url = "https://www.facebook.com/share/r/1CUCRZ2SL2/"
    canonical = "https://www.facebook.com/story.php?id=61597191621820&story_fbid=122107014855573054"
    reel_url = "https://www.facebook.com/reel/2003201313994224"
    fake_video_res = SimpleNamespace()
    ps = ParseService()
    fake_cfg = SimpleNamespace(roll_cookie=lambda _p: None, roll_parser_proxy=lambda _p: None)
    with (
        patch("services.parser.resolve_facebook_url", new=AsyncMock(return_value=canonical)),
        patch(
            "services.parser.parse_facebook_photo_post",
            new=AsyncMock(side_effect=FacebookVideoOnlyPostError("Facebook 帖子仅包含视频", video_url=reel_url)),
        ) as mock_photo,
        patch("services.parser.parse_facebook_video", new=AsyncMock(return_value=fake_video_res)) as mock_video,
        patch("services.parser.pl_cfg", fake_cfg),
    ):
        result = asyncio.run(ps._parse_facebook(share_url))
    assert result is fake_video_res
    assert result.platform is Platform.FACEBOOK
    assert result.raw_url == canonical
    mock_photo.assert_awaited_once()
    mock_video.assert_awaited_once_with(reel_url, cookie=None, proxy=None)
