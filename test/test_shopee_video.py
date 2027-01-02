from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from parsehub.errors import ContentUnavailableError, LoginRequiredError, ParseError, UnsupportedError
from pyrogram.enums import ChatType

from core.platform_config import PlatformsConfig
from core.platforms import SHOPEE, all_platforms
from core.shortcut_tokens import ShortcutTokenStore
from i18n import t_
from plugins.admin.render import build_add_platform, platform_name
from plugins.helpers import get_supported_platforms
from plugins.parse.reporters import MessageStatusReporter
from plugins.parse.sender import _direct_media_url, build_result_markup
from plugins.settings.models import CfgPage, SettingsViewModel
from plugins.settings.render import build_cfg_rich_message
from plugins.settings.render_legacy import build_cfg_platform_markup
from repo.settings import SettingsConfig
from services import ParseService
from services.gallery_media import NormalizedGalleryItem
from services.parser import classify_validation_error
from services.pipeline import PipelineResult
from services.settings import UserSettingsTarget
from services.shopee_video import (
    MAX_SSR_HTML_BYTES,
    ShopeeVideoParseResult,
    canonicalize_shopee_url,
    derive_variant_candidates,
    is_shopee_short_url,
    is_shopee_url,
    is_watermarked_variant,
    parse_shopee_video,
    resolve_shopee_url,
    select_best_variant,
)
from services.shortcut_jobs import ShortcutJobManager

SAMPLE_POST_ID = "pkMvKFWICgBf7-9aAAAAAA=="
SAMPLE_CANONICAL = f"https://sv.shopee.vn/share-video/{SAMPLE_POST_ID}"
SAMPLE_WM_URL = (
    "https://down-zl-vn.vod.susercontent.com/api/v4/11110124/mms/"
    "vn-11110124-6vcbz-mx53y9hw2p7ad9.16003551798197516.7617.mp4"
)
SAMPLE_CLEAN_1080 = (
    "https://down-zl-vn.vod.susercontent.com/api/v4/11110124/mms/"
    "vn-11110124-6vcbz-mx53y9hw2p7ad9.mp4"
)
SAMPLE_CLEAN_DEFAULT = (
    "https://down-zl-vn.vod.susercontent.com/api/v4/11110124/mms/"
    "vn-11110124-6vcbz-mx53y9hw2p7ad9.default.mp4"
)
SAMPLE_COVER = "https://mms.img.susercontent.com/vn-11134114-81ztc-mx548z2tbndg18"


class _TrackingStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.read_called = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.read_called = True
        yield self._payload

    async def aclose(self) -> None:
        return None


def _next_data_html(media_info: dict[str, Any]) -> str:
    payload = {"props": {"pageProps": {"mediaInfo": media_info}}, "query": {"postId": SAMPLE_POST_ID}}
    return (
        f'<html><head></head><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(payload)}</script></body></html>"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://vn.shp.ee/qu5a251b?fromSource=copy_link&smtt=0.0.9",
        "https://s.shopee.vn/abcd1234",
        "vn.shp.ee/qu5a251b",
        SAMPLE_CANONICAL,
        f"{SAMPLE_CANONICAL}?c=share_web&uls_trackid=123",
        f"https://shopee.vn/share-video/{SAMPLE_POST_ID}",
        f"https://www.shopee.vn/share-video/{SAMPLE_POST_ID}/",
    ],
)
def test_static_classification_accepts_shopee_vn_urls(url: str) -> None:
    svc = ParseService()
    assert is_shopee_url(url) is True
    assert svc.classify(url) == SHOPEE
    assert svc.classify(f"Xem video này nhé {url}!") == SHOPEE
    assert svc.extract_candidate_urls(f"caption {url}") == [url]


@pytest.mark.parametrize(
    "url",
    [
        "https://shopee.vn/product/1726973736/53972899153",
        "https://www.shopee.vn/some-item-i.123.456",
        "https://th.shp.ee/abc123",
        "https://sv.shopee.co.id/share-video/abc123==",
        "https://vn.shp.ee/",
        "https://s.shopee.vn",
        "https://127.0.0.1/share-video/abc==",
        "https://sv.shopee.vn/not-video/abc==",
        "ftp://vn.shp.ee/abc123",
    ],
)
def test_static_classification_rejects_non_video_and_non_vn_urls(url: str) -> None:
    svc = ParseService()
    assert is_shopee_url(url) is False
    assert svc.classify(url) is None


def test_is_shopee_short_url_and_canonicalize() -> None:
    assert is_shopee_short_url("https://vn.shp.ee/qu5a251b") is True
    assert is_shopee_short_url("https://s.shopee.vn/xyz") is True
    assert is_shopee_short_url(SAMPLE_CANONICAL) is False
    assert (
        canonicalize_shopee_url(f"https://www.shopee.vn/share-video/{SAMPLE_POST_ID}/?utm=1#frag")
        == SAMPLE_CANONICAL
    )
    with pytest.raises(UnsupportedError):
        canonicalize_shopee_url("https://shopee.vn/product/1/2")


def test_resolve_short_link_fast_path_and_cookie_scoping() -> None:
    seen_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.url.host, request.headers.get("cookie")))
        if request.url.host == "vn.shp.ee":
            return httpx.Response(
                301,
                headers={"Location": f"{SAMPLE_CANONICAL}?c=share_web&uls_trackid=999"},
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    canonical = asyncio.run(
        resolve_shopee_url(
            "https://vn.shp.ee/qu5a251b?fromSource=copy_link",
            cookie="SPC_EC=secret_cookie",
            transport=httpx.MockTransport(handler),
        )
    )
    assert canonical == SAMPLE_CANONICAL
    assert seen_headers == [("vn.shp.ee", None)]


def test_resolve_product_redirect_raises_without_reading_body() -> None:
    product_stream = _TrackingStream(b"x" * 160_000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "vn.shp.ee":
            return httpx.Response(
                301,
                headers={"Location": "https://shopee.vn/product/1726973736/53972899153"},
            )
        return httpx.Response(200, stream=product_stream, headers={"Content-Type": "text/html"})

    with pytest.raises(UnsupportedError):
        asyncio.run(
            resolve_shopee_url(
                "https://vn.shp.ee/H7VmKUUN",
                transport=httpx.MockTransport(handler),
            )
        )
    assert product_stream.read_called is False


def test_resolve_rejects_disallowed_external_redirect_and_loops() -> None:
    def external_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/share-video/abc=="})

    with pytest.raises(UnsupportedError):
        asyncio.run(
            resolve_shopee_url("https://vn.shp.ee/abc", transport=httpx.MockTransport(external_handler))
        )

    def loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://s.shopee.vn/loop"})

    with pytest.raises(ParseError):
        asyncio.run(
            resolve_shopee_url("https://vn.shp.ee/loop", transport=httpx.MockTransport(loop_handler))
        )


def test_derive_and_select_variants_prioritize_clean_over_watermarked() -> None:
    cands = derive_variant_candidates(SAMPLE_WM_URL)
    assert SAMPLE_CLEAN_1080 in cands
    assert SAMPLE_CLEAN_DEFAULT in cands
    assert SAMPLE_WM_URL in cands
    assert is_watermarked_variant(SAMPLE_WM_URL) is True
    assert is_watermarked_variant(SAMPLE_CLEAN_1080) is False
    assert is_watermarked_variant(SAMPLE_CLEAN_DEFAULT) is False

    best, backups = select_best_variant(
        [
            (SAMPLE_CLEAN_1080, True, 15_648_455),
            (SAMPLE_CLEAN_DEFAULT, True, 993_395),
            (SAMPLE_WM_URL, True, 997_222),
        ]
    )
    assert best == SAMPLE_CLEAN_1080
    assert backups == [SAMPLE_CLEAN_DEFAULT]

    # Even when clean .default is smaller than watermarked, clean must win and exclude watermarked backups.
    best_small, backups_small = select_best_variant(
        [
            (SAMPLE_CLEAN_1080, False, 0),
            (SAMPLE_CLEAN_DEFAULT, True, 993_395),
            (SAMPLE_WM_URL, True, 997_222),
        ]
    )
    assert best_small == SAMPLE_CLEAN_DEFAULT
    assert backups_small == []

    # Fallback to watermarked only when all clean variants fail.
    best_wm, backups_wm = select_best_variant(
        [
            (SAMPLE_CLEAN_1080, False, 0),
            (SAMPLE_CLEAN_DEFAULT, False, 0),
            (SAMPLE_WM_URL, True, 997_222),
        ]
    )
    assert best_wm == SAMPLE_WM_URL
    assert backups_wm == []

    with pytest.raises(ContentUnavailableError):
        select_best_variant([(SAMPLE_CLEAN_1080, False, 0)])


def test_parse_shopee_video_ssr_range_fallback_and_cookie_isolation() -> None:
    seen: list[tuple[str, str, str | None]] = []
    media_info = {
        "video": {
            "watermarkVideoUrl": SAMPLE_WM_URL,
            "caption": "Váy lụa {mẫu mới} #Sponsoredcontent",
            "watermarkCoverUrl": SAMPLE_COVER,
            "duration": 15543,
        },
        "userInfo": {"videoUserName": "review_chanthuc"},
    }
    html = _next_data_html(media_info)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.host, request.headers.get("cookie")))
        if request.url.host == "sv.shopee.vn":
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html; charset=utf-8"})
        if str(request.url) == SAMPLE_CLEAN_1080:
            if request.method == "HEAD":
                return httpx.Response(405)
            return httpx.Response(
                206,
                content=b"01",
                headers={"Content-Range": "bytes 0-1/15648455"},
            )
        if str(request.url) == SAMPLE_CLEAN_DEFAULT:
            return httpx.Response(200, headers={"Content-Length": "993395"})
        if str(request.url) == SAMPLE_WM_URL:
            return httpx.Response(200, headers={"Content-Length": "997222"})
        return httpx.Response(404)

    result = asyncio.run(
        parse_shopee_video(
            SAMPLE_CANONICAL,
            cookie="Cookie: SPC_EC=secret_value",
            transport=httpx.MockTransport(handler),
        )
    )
    assert isinstance(result, ShopeeVideoParseResult)
    assert result.platform == SHOPEE
    assert result.raw_url == SAMPLE_CANONICAL
    assert result.title == "@review_chanthuc"
    assert result.content == "Váy lụa {mẫu mới} #Sponsoredcontent"
    assert result.media is not None
    assert result.media.url == SAMPLE_CLEAN_1080
    assert result.media.backup_urls == [SAMPLE_CLEAN_DEFAULT]
    assert result.media.thumb_url == SAMPLE_COVER
    assert result.media.duration == 15
    assert result.is_watermarked is False
    assert _direct_media_url(result) == SAMPLE_CLEAN_1080
    markup = build_result_markup(result.raw_url, _direct_media_url(result))
    assert markup is not None
    assert markup.inline_keyboard[0][0].url == SAMPLE_CLEAN_1080
    assert markup.inline_keyboard[0][1].url == SAMPLE_CANONICAL

    # Cookie must ONLY be sent to Shopee page host, never CDN.
    for _method, host, cookie in seen:
        if host == "sv.shopee.vn":
            assert cookie == "SPC_EC=secret_value"
        else:
            assert cookie is None


def test_parse_shopee_video_fallback_raw_decode_and_error_states() -> None:
    fallback_html = (
        '<html><script>window.__DATA__ = {"mediaInfo":{"video":{"watermarkVideoUrl":"'
        + SAMPLE_WM_URL
        + '","caption":"cap } with brace","duration":5000},"userInfo":{"videoUserName":"shop1"}},'
        '"userDetail":{}};</script></html>'
    )

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "sv.shopee.vn":
            return httpx.Response(200, text=fallback_html)
        if str(request.url) == SAMPLE_WM_URL:
            return httpx.Response(200, headers={"Content-Length": "997222"})
        return httpx.Response(404)

    res = asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(ok_handler)))
    assert res.title == "@shop1"
    assert res.content == "cap } with brace"
    assert res.media is not None
    assert res.media.url == SAMPLE_WM_URL
    assert res.is_watermarked is True

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_next_data_html({}))

    with pytest.raises(ContentUnavailableError):
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(empty_handler)))

    def missing_video_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_next_data_html({"video": {}}))

    with pytest.raises(UnsupportedError):
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(missing_video_handler)))

    def not_found_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="missing")

    with pytest.raises(ContentUnavailableError):
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(not_found_handler)))

    def forbidden_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="blocked")

    with pytest.raises(LoginRequiredError):
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(forbidden_handler)))

    def oversized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * (MAX_SSR_HTML_BYTES + 10))

    with pytest.raises(ParseError) as exc_info:
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(oversized_handler)))
    assert classify_validation_error(exc_info.value) == 422


def test_resolve_short_link_http_errors_preserve_classification() -> None:
    def err_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="busy")

    with pytest.raises(ParseError) as exc_503:
        asyncio.run(resolve_shopee_url("https://vn.shp.ee/busy", transport=httpx.MockTransport(err_503)))
    assert classify_validation_error(exc_503.value) == 503

    def err_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="gone")

    with pytest.raises(ContentUnavailableError):
        asyncio.run(resolve_shopee_url("https://vn.shp.ee/gone", transport=httpx.MockTransport(err_404)))


def test_parse_shopee_video_cdn_transient_errors_raise_503() -> None:
    html = _next_data_html(
        {
            "video": {"watermarkVideoUrl": SAMPLE_WM_URL, "caption": "x", "duration": 1000},
            "userInfo": {"videoUserName": "u"},
        }
    )

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "sv.shopee.vn":
            return httpx.Response(200, text=html)
        raise httpx.ConnectTimeout("timed out", request=request)

    with pytest.raises(ParseError) as exc_timeout:
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(timeout_handler)))
    assert classify_validation_error(exc_timeout.value) == 503

    def status_503_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "sv.shopee.vn":
            return httpx.Response(200, text=html)
        return httpx.Response(503, text="cdn down")

    with pytest.raises(ParseError) as exc_503:
        asyncio.run(parse_shopee_video(SAMPLE_CANONICAL, transport=httpx.MockTransport(status_503_handler)))
    assert classify_validation_error(exc_503.value) == 503


def test_platform_registry_config_and_ui_include_shopee() -> None:
    assert SHOPEE in all_platforms()

    cfg = PlatformsConfig.from_data({"platforms": {"shopee": {"disable_parser_proxy": True}}})
    assert "shopee" in cfg.platforms
    assert platform_name("shopee") == "Shopee Video"

    _t = t_["en-us"]
    assert "Shopee Video" in get_supported_platforms()

    add_msg = build_add_platform(_t)
    assert "Shopee Video" in repr(add_msg)

    vm = SettingsViewModel(
        config=SettingsConfig(),
        target=UserSettingsTarget(telegram_user_id=1),
        allowed_fields=frozenset({"disabled_platforms"}),
        target_label="Test",
    )
    cfg_msg = build_cfg_rich_message(_t, vm, page=CfgPage.PLATFORM)
    assert "Shopee Video" in repr(cfg_msg)
    legacy_markup = build_cfg_platform_markup(_t, vm)
    labels = [btn.text for row in legacy_markup.inline_keyboard for btn in row]
    assert "Shopee Video" in labels


def test_parse_service_routes_shopee(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = ParseService()
    assert svc.looks_like_shopee("check https://vn.shp.ee/qu5a251b") is True
    assert svc.looks_like_shopee("https://www.tiktok.com/@u/video/1 https://vn.shp.ee/H7VmKUUN") is False

    async def fake_resolve(url: str, *, cookie: str | None = None, proxy: str | None = None) -> str:
        return SAMPLE_CANONICAL

    async def fake_parse(url: str, *, cookie: str | None = None, proxy: str | None = None) -> ShopeeVideoParseResult:
        return ShopeeVideoParseResult(url=url, title="@u", download_url=SAMPLE_CLEAN_1080)

    monkeypatch.setattr("services.parser.resolve_shopee_url", fake_resolve)
    monkeypatch.setattr("services.parser.parse_shopee_video", fake_parse)

    assert asyncio.run(svc.get_raw_url("https://vn.shp.ee/qu5a251b")) == SAMPLE_CANONICAL
    parsed = asyncio.run(svc.parse(SAMPLE_CANONICAL))
    assert parsed.platform == SHOPEE
    assert parsed.raw_url == SAMPLE_CANONICAL


def test_passive_group_silence_applies_to_shopee() -> None:
    sent: list[str] = []

    async def fake_reply(text: str, **kwargs: Any) -> Any:
        sent.append(text)
        return SimpleNamespace(text=text, delete=lambda: asyncio.sleep(0))

    group_msg = SimpleNamespace(
        chat=SimpleNamespace(type=ChatType.SUPERGROUP, id=-1001),
        command=None,
        text="xem https://vn.shp.ee/H7VmKUUN",
        caption=None,
        reply_text=fake_reply,
        reply=fake_reply,
        answer=fake_reply,
    )
    reporter_group = MessageStatusReporter(SimpleNamespace(), group_msg, t=t_["en-us"], config=SettingsConfig())  # type: ignore[arg-type]
    asyncio.run(reporter_group.report_error("Resolve", UnsupportedError("not video"), raw_url="https://vn.shp.ee/H7VmKUUN"))
    assert sent == []

    private_msg = SimpleNamespace(
        chat=SimpleNamespace(type=ChatType.PRIVATE, id=123),
        command=None,
        text="https://vn.shp.ee/H7VmKUUN",
        caption=None,
        reply_text=fake_reply,
        reply=fake_reply,
        answer=fake_reply,
    )
    reporter_private = MessageStatusReporter(SimpleNamespace(), private_msg, t=t_["en-us"], config=SettingsConfig())  # type: ignore[arg-type]
    asyncio.run(
        reporter_private.report_error("Resolve", UnsupportedError("not video"), raw_url="https://vn.shp.ee/H7VmKUUN")
    )
    assert len(sent) == 1

    cmd_msg = SimpleNamespace(
        chat=SimpleNamespace(type=ChatType.SUPERGROUP, id=-1001),
        command=["jx", "https://vn.shp.ee/H7VmKUUN"],
        text="/jx https://vn.shp.ee/H7VmKUUN",
        caption=None,
        reply_text=fake_reply,
        reply=fake_reply,
        answer=fake_reply,
    )
    reporter_cmd = MessageStatusReporter(SimpleNamespace(), cmd_msg, t=t_["en-us"], config=SettingsConfig())  # type: ignore[arg-type]
    asyncio.run(reporter_cmd.report_error("Resolve", UnsupportedError("not video"), raw_url="https://vn.shp.ee/H7VmKUUN"))
    assert len(sent) == 2


def test_shortcut_job_manager_resolves_shopee_once_and_dedupes(tmp_path: Path) -> None:
    short_url = "https://vn.shp.ee/qu5a251b?fromSource=copy_link"
    parse_calls: list[str] = []

    class _FakePS:
        def extract_candidate_urls(self, text: str | None, limit: int = 10) -> list[str]:
            return ParseService().extract_candidate_urls(text, limit=limit)

        def is_facebook(self, url: str | None) -> bool:
            return False

        def is_shopee(self, url: str | None) -> bool:
            return is_shopee_url(url)

        async def get_raw_url(self, url: str) -> str:
            return SAMPLE_CANONICAL

        async def parse(self, url: str) -> ShopeeVideoParseResult:
            parse_calls.append(url)
            return ShopeeVideoParseResult(url=url, title="@u", download_url=SAMPLE_CLEAN_1080)

    class _FakePipeline:
        def __init__(self, url: str, raw_url: str, reporter: Any, **kwargs: Any) -> None:
            self._url = url
            self._raw_url = raw_url
            self._parse_result = kwargs.get("parse_result")

        def __enter__(self) -> _FakePipeline:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def cleanup(self) -> None:
            return None

        async def run(self) -> PipelineResult:
            src_path = tmp_path / "raw.mp4"
            src_path.write_bytes(b"mp4bytes")
            return PipelineResult(
                parse_result=self._parse_result,
                processed_list=[SimpleNamespace(source=SimpleNamespace(path=src_path))],  # type: ignore[list-item]
                output_dir=tmp_path,
            )

    class _FakeNormalizer:
        def __init__(self, output_dir: Path) -> None:
            self._out = output_dir
            self._out.mkdir(parents=True, exist_ok=True)

        async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
            dest = self._out / f"item_{index:03d}.mp4"
            dest.write_bytes(b"normalized")
            return NormalizedGalleryItem(
                path=dest,
                kind="video",
                content_type="video/mp4",
                filename=dest.name,
                size_bytes=10,
            )

    async def _run() -> None:
        store = ShortcutTokenStore()
        await store.create("test", file=tmp_path / "tokens.yaml")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: _FakePS(),  # type: ignore[arg-type,return-value]
            pipeline_factory=_FakePipeline,  # type: ignore[arg-type]
            normalizer_factory=_FakeNormalizer,  # type: ignore[arg-type]
            download_dir=tmp_path / "dl",
        )
        await manager.startup()
        try:
            from services.shortcut_jobs import _SpoolJob

            j1 = _SpoolJob(
                job_id="j1",
                canonical_url=short_url,
                pipeline_url=short_url,
                created_at=1.0,
                expires_at=9999999999.0,
                alias_urls={short_url},
            )
            manager._jobs["j1"] = j1
            await manager._run_job(j1, _FakePS())  # type: ignore[arg-type]
            assert j1.status == "ready"
            assert j1.canonical_url == SAMPLE_CANONICAL
            assert j1.pipeline_url == SAMPLE_CANONICAL
            assert parse_calls == [SAMPLE_CANONICAL]

            j2 = _SpoolJob(
                job_id="j2",
                canonical_url=SAMPLE_CANONICAL,
                pipeline_url=SAMPLE_CANONICAL,
                created_at=2.0,
                expires_at=9999999999.0,
                alias_urls={SAMPLE_CANONICAL},
            )
            manager._jobs["j2"] = j2
            await manager._run_job(j2, _FakePS())  # type: ignore[arg-type]
            assert j2.deduped_to is j1
            assert parse_calls == [SAMPLE_CANONICAL]
        finally:
            await manager.shutdown()

    asyncio.run(_run())
