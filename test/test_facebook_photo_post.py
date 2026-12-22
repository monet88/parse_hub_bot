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
    is_facebook_post_url,
    parse_facebook_photo_post,
)
from services.parser import ParseService

_FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _make_ssr_html(*payloads: dict[str, object]) -> str:
    scripts = "".join(
        f'<script type="application/json">{json.dumps(p)}</script>' for p in payloads
    )
    return f"<html><body>{scripts}</body></html>"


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
    html = _make_ssr_html(
        {
            "__typename": "Story",
            "permalink_url": url,
            "message": {"text": "Hello photo"},
            "attachments": [
                {
                    "styles": {
                        "attachment": {
                            "url": url,
                            "media": {
                                "__typename": "Photo",
                                "id": "9001",
                                "is_playable": False,
                                "image": {
                                    "uri": "https://scontent.fna.fbcdn.net/v/t39/thumb.jpg",
                                    "width": 400,
                                    "height": 500,
                                },
                                "viewer_image": {"uri": photo_url, "width": 1080, "height": 1350},
                            },
                        }
                    }
                }
            ],
        }
    )
    ssr_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=html)
    )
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


def test_mixed_photo_and_video_post_raises_unsupported() -> None:
    url = "https://www.facebook.com/page/posts/pfbid02Mixed123"
    html = _make_ssr_html(
        _story_with_photos(
            permalink=url,
            photos=[
                {
                    "__typename": "Photo",
                    "id": "1",
                    "is_playable": False,
                    "viewer_image": {
                        "uri": "https://scontent.fna.fbcdn.net/v/t39/a.jpg",
                        "width": 1000,
                        "height": 1000,
                    },
                },
                {
                    "__typename": "Video",
                    "id": "2",
                    "is_playable": True,
                },
            ],
        )
    )
    ssr_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text=html)
    )
    with pytest.raises(UnsupportedError):
        asyncio.run(parse_facebook_photo_post(url, cookie="c_user=1; xs=tok", ssr_transport=ssr_transport))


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


def test_parser_share_p_falls_back_to_photo_post_on_no_video_formats() -> None:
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
            "services.parser.parse_facebook_video",
            new=AsyncMock(side_effect=UnsupportedError("ERROR: [facebook] pfbid02: No video formats found!")),
        ),
        patch("services.parser.parse_facebook_photo_post", new=AsyncMock(return_value=fake_photo_res)) as mock_photo,
        patch("services.parser.pl_cfg", fake_cfg),
    ):
        result = asyncio.run(ps._parse_facebook(share_url))
    assert result is fake_photo_res
    mock_photo.assert_awaited_once()
