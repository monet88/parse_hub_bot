import pytest
from parsehub.types import Platform

from services import ParseService


@pytest.mark.parametrize(
    ("url", "platform"),
    [
        ("https://www.tiktok.com/@user/video/1234567890", Platform.TIKTOK),
        ("https://v.douyin.com/iAbCdEf/", Platform.DOUYIN),
        ("https://www.xiaohongshu.com/explore/abc123", Platform.XHS),
        ("https://www.instagram.com/reel/ABC123/", Platform.INSTAGRAM),
    ],
)
def test_classify_keeps_existing_platforms(url: str, platform: Platform) -> None:
    assert ParseService().classify(url) is platform


def test_classify_is_non_raising_for_unsupported_text() -> None:
    svc = ParseService()
    assert svc.classify("hello world") is None
    assert svc.classify("https://example.com/not-supported") is None
    assert svc.classify(None) is None


def test_extract_candidate_urls_from_phone_share_text() -> None:
    text = "7.92 复制打开抖音，看看【某人的作品】 https://v.douyin.com/iAbCdEf/ 复制此链接，打开Dou音搜索！"
    assert ParseService().extract_candidate_urls(text) == ["https://v.douyin.com/iAbCdEf/"]


def test_extract_candidate_urls_strips_punctuation_and_filters_emoji() -> None:
    text = (
        "看看这个 https://www.tiktok.com/@user/video/1234567890?is_from_webapp=1. 😂 "
        "还有 https://www.instagram.com/reel/ABC123/?igsh=xyz，快看！"
    )
    assert ParseService().extract_candidate_urls(text) == [
        "https://www.tiktok.com/@user/video/1234567890?is_from_webapp=1",
        "https://www.instagram.com/reel/ABC123/?igsh=xyz",
    ]


def test_extract_candidate_urls_dedupes_and_preserves_order() -> None:
    first = "https://www.xiaohongshu.com/explore/abc123?xsec_token=tok&tracking=1"
    second = "https://v.douyin.com/iAbCdEf/"
    third = "https://www.instagram.com/reel/XYZ/"
    fourth = "https://www.tiktok.com/@u/video/42"
    text = f"[{first}] {second} 😀 {first} {first}! {third} {fourth}"
    assert ParseService().extract_candidate_urls(text) == [first, second, third, fourth]


def test_extract_candidate_urls_skips_unsupported_and_caps_at_ten() -> None:
    supported = [f"https://www.tiktok.com/@u/video/{i}" for i in range(12)]
    text = "https://example.com/nope " + " ".join(supported)
    assert ParseService().extract_candidate_urls(text) == supported[:10]


def test_extract_candidate_urls_includes_schemeless_supported_links_in_order() -> None:
    text = "@Bot www.tiktok.com/@u/video/1 fb.watch/abc/ v.douyin.com/iAbCdEf/"
    assert ParseService().extract_candidate_urls(text) == [
        "www.tiktok.com/@u/video/1",
        "fb.watch/abc/",
        "v.douyin.com/iAbCdEf/",
    ]


def test_schemeless_classification_uses_text_order_and_host_boundaries() -> None:
    svc = ParseService()
    text = "@Bot www.tiktok.com/@u/video/1 fb.watch/abc/"
    assert svc.classify(text) is Platform.TIKTOK
    assert svc.looks_like_facebook(text) is False
    assert svc.classify("user@facebook.com") is None
    assert svc.looks_like_facebook("user@facebook.com") is False
    assert svc.extract_candidate_urls("user@facebook.com") == []
    assert svc.extract_candidate_urls("@Bot www.tiktok.com/@u/video/1 facebook.com.evil.com/foo") == [
        "www.tiktok.com/@u/video/1"
    ]


def test_classify_ignores_parsehub_facebook_false_positives_and_bad_prefixes() -> None:
    svc = ParseService()
    assert svc.classify("https://notfacebook.com/watch?v=123") is None
    assert svc.classify("https://example.com/facebook.com/reel/123") is None
    assert svc.looks_like_facebook("https://notfacebook.com/watch?v=123") is False
    assert svc.extract_candidate_urls("https://notfacebook.com/watch?v=123") == []
    assert svc.classify("foo_www.tiktok.com/@u/video/1") is None
    assert svc.classify("ftp://www.facebook.com/watch?v=123") is None


def test_classify_skips_false_facebook_candidate_before_valid_platform() -> None:
    svc = ParseService()
    text = "https://notfacebook.com/watch?v=123 https://www.tiktok.com/@u/video/1"
    assert svc.classify(text) is Platform.TIKTOK
    assert svc.looks_like_facebook(text) is False
    assert svc.extract_candidate_urls(text) == ["https://www.tiktok.com/@u/video/1"]


def test_bare_hostnames_are_not_supported_candidates() -> None:
    svc = ParseService()
    assert svc.classify("I saw this on facebook.com") is None
    assert svc.looks_like_facebook("I saw this on facebook.com") is False
    assert svc.extract_candidate_urls("I saw this on facebook.com") == []
    assert svc.classify("fb.watch is slow") is None
    assert svc.extract_candidate_urls("fb.watch/ is slow") == []
    assert svc.extract_candidate_urls("Nguồn: facebook.com https://www.facebook.com/reel/123") == [
        "https://www.facebook.com/reel/123"
    ]
    assert svc.extract_candidate_urls("https://www.tiktok.com/@u/video/1 facebook.com") == [
        "https://www.tiktok.com/@u/video/1"
    ]
    assert svc.classify("facebook.com https://www.tiktok.com/@u/video/1") is Platform.TIKTOK


def test_extract_candidate_urls_preserves_facebook_cft_brackets_and_markdown_wrappers() -> None:
    svc = ParseService()
    fb_cft = "https://www.facebook.com/watch/?__cft__[0]=AZXyz_123&v=1234567890"
    assert svc.extract_candidate_urls(f"xem {fb_cft} nha") == [fb_cft]
    assert svc.classify(fb_cft) is Platform.FACEBOOK

    md = f"[{fb_cft}](https://www.tiktok.com/@u/video/1)"
    assert svc.extract_candidate_urls(md) == [fb_cft, "https://www.tiktok.com/@u/video/1"]


def test_classify_and_extract_preserve_bare_bilibili_bv_id() -> None:
    svc = ParseService()
    assert svc.classify("BV1xx411c7mD") is Platform.BILIBILI
    assert svc.extract_candidate_urls("BV1xx411c7mD") == ["BV1xx411c7mD"]
