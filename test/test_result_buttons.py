import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from parsehub.types import ImageFile, ImageParseResult, ImageRef, Platform
from pyrogram.types import InputMediaPhoto, InputRichBlockPhoto
from yaml import safe_load

from plugins.parse.sender import (
    _direct_url_expires_at,
    build_result_markup,
    send_cached_multi,
    send_multi,
    send_raw,
    send_rich_media,
    send_zip,
)
from repo.settings import SettingsConfig
from services import CacheMedia, CacheMediaType, PipelineResult
from services.media import ProcessedMedia


def test_build_result_markup_has_download_and_source_buttons() -> None:
    raw_url = "https://www.facebook.com/reel/1026774603284106"
    direct_url = "https://scontent.example/video.mp4?token=abc"
    markup = build_result_markup(raw_url, direct_url)
    assert markup is not None
    row = markup.inline_keyboard[0]
    assert [button.text for button in row] == ["Tải chất lượng cao nhất", "URL gốc"]
    assert row[0].url == direct_url
    assert row[0].callback_data is None
    assert row[1].url == raw_url
    for invalid_direct in (None, "ftp://invalid.example/video.mp4", "https://scontent.example/" + "a" * 2100):
        fallback = build_result_markup(raw_url, invalid_direct)
        assert fallback is not None
        assert [(b.text, b.url) for b in fallback.inline_keyboard[0]] == [("URL gốc", raw_url)]

    direct_only = build_result_markup("BV1xx411c7mD", direct_url)
    assert direct_only is not None
    assert [(b.text, b.url) for b in direct_only.inline_keyboard[0]] == [("Tải chất lượng cao nhất", direct_url)]
    assert build_result_markup("BV1xx411c7mD", None) is None


def test_docker_compose_uses_local_build_and_declares_volumes() -> None:
    compose = safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yaml").read_text(encoding="utf-8"))
    bot = compose["services"]["bot"]
    assert bot["build"] == "."
    assert "z-mio" not in str(bot.get("image", ""))
    assert set(compose["volumes"]) >= {"data", "logs"}


def test_direct_url_expires_at_does_not_extend_already_expired_urls() -> None:
    past_ts = int(time.time()) - 3600
    expired = _direct_url_expires_at(f"https://scontent.example/v.mp4?oe={past_ts:x}")
    assert expired is not None
    assert expired <= time.time()

    future_ts = int(time.time()) + 3600
    valid = _direct_url_expires_at(f"https://scontent.example/v.mp4?expires={future_ts}")
    assert valid == float(future_ts)

    far_future = int(time.time()) + 30 * 24 * 3600
    clamped = _direct_url_expires_at(f"https://scontent.example/v.mp4?expires={far_future}")
    assert clamped is not None
    assert abs(clamped - (time.time() + 7 * 24 * 3600)) < 5

    fallback = _direct_url_expires_at("https://scontent.example/v.mp4")
    assert fallback is not None
    assert abs(fallback - (time.time() + 6 * 3600)) < 5


def _fake_sender() -> Any:
    return SimpleNamespace(
        config=SettingsConfig(),
        upload_photo=AsyncMock(),
        upload_document=AsyncMock(),
        upload_audio=AsyncMock(),
        media_group=AsyncMock(
            side_effect=lambda batch: [
                SimpleNamespace(photo=SimpleNamespace(file_id=f"f{i}")) for i in range(len(batch))
            ]
        ),
        text_no_preview=AsyncMock(),
        text=AsyncMock(),
        force_document=AsyncMock(return_value=SimpleNamespace()),
        document=AsyncMock(),
        animation=AsyncMock(),
        audio=AsyncMock(),
    )


def _fake_reporter() -> Any:
    return SimpleNamespace(report=AsyncMock(), report_error=AsyncMock(), dismiss=AsyncMock())


_FAKE_T: Any = lambda text: text  # noqa: E731


def test_send_multi_and_cached_multi_use_clean_album_contract() -> None:
    raw_url = "https://www.facebook.com/page/posts/pfbid0Album123"
    markup = build_result_markup(raw_url, None)
    assert markup is not None

    # Caption <= 1024 attaches directly onto the album with no follow-up text bubble.
    sender = _fake_sender()
    photos: list[Any] = [InputMediaPhoto(media="p1.jpg"), InputMediaPhoto(media="p2.jpg")]
    refs = [ImageRef(url="https://cdn.example/1.jpg"), ImageRef(url="https://cdn.example/2.jpg")]
    asyncio.run(send_multi(sender, photos, [], "Album caption", refs, _t=_FAKE_T, reply_markup=markup))
    assert photos[0].caption == "Album caption"
    sender.media_group.assert_awaited_once()
    sender.text_no_preview.assert_not_awaited()

    # Empty caption sends a plain album with no orphan URL gốc bubble.
    empty_sender = _fake_sender()
    empty_photos: list[Any] = [InputMediaPhoto(media="p1.jpg"), InputMediaPhoto(media="p2.jpg")]
    asyncio.run(send_multi(empty_sender, empty_photos, [], "", refs, _t=_FAKE_T, reply_markup=markup))
    assert empty_photos[0].caption == ""
    empty_sender.media_group.assert_awaited_once()
    empty_sender.text_no_preview.assert_not_awaited()

    # Caption > 1024 falls back to a separate follow-up text message.
    long_caption = "A" * 1025
    long_sender = _fake_sender()
    long_photos: list[Any] = [InputMediaPhoto(media="p1.jpg"), InputMediaPhoto(media="p2.jpg")]
    asyncio.run(send_multi(long_sender, long_photos, [], long_caption, refs, _t=_FAKE_T, reply_markup=markup))
    assert long_photos[0].caption == ""
    long_sender.media_group.assert_awaited_once()
    long_sender.text_no_preview.assert_awaited_once_with(long_caption)

    # Emoji-heavy caption > 1024 UTF-16 code units (513 emojis = 1026 UTF-16 units) also falls back.
    emoji_caption = "😀" * 513
    emoji_sender = _fake_sender()
    emoji_photos: list[Any] = [InputMediaPhoto(media="p1.jpg"), InputMediaPhoto(media="p2.jpg")]
    asyncio.run(send_multi(emoji_sender, emoji_photos, [], emoji_caption, refs, _t=_FAKE_T, reply_markup=markup))
    assert emoji_photos[0].caption == ""
    emoji_sender.media_group.assert_awaited_once()
    emoji_sender.text_no_preview.assert_awaited_once_with(emoji_caption)

    # Cached multi-media follows the exact same clean-album contract.
    cached_media = [
        CacheMedia(type=CacheMediaType.PHOTO, file_id="f1"),
        CacheMedia(type=CacheMediaType.PHOTO, file_id="f2"),
    ]
    cached_sender = _fake_sender()
    asyncio.run(send_cached_multi(cached_sender, cached_media, "Cached album", video_cover=False, reply_markup=markup))
    cached_sender.media_group.assert_awaited_once()
    assert cached_sender.media_group.await_args.args[0][0].caption == "Cached album"
    cached_sender.text_no_preview.assert_not_awaited()

    cached_empty = _fake_sender()
    asyncio.run(send_cached_multi(cached_empty, cached_media, "", video_cover=False, reply_markup=markup))
    cached_empty.media_group.assert_awaited_once()
    assert cached_empty.media_group.await_args.args[0][0].caption == ""
    cached_empty.text_no_preview.assert_not_awaited()

    cached_long = _fake_sender()
    asyncio.run(send_cached_multi(cached_long, cached_media, long_caption, video_cover=False, reply_markup=markup))
    cached_long.media_group.assert_awaited_once()
    assert cached_long.media_group.await_args.args[0][0].caption == ""
    cached_long.text_no_preview.assert_awaited_once_with(long_caption)


def test_send_raw_and_send_zip_attach_source_button(tmp_path: Path) -> None:
    raw_url = "https://www.facebook.com/page/posts/pfbid0Raw123"
    p1 = tmp_path / "p1.jpg"
    p2 = tmp_path / "p2.jpg"
    p1.write_bytes(b"img1")
    p2.write_bytes(b"img2")

    # Single raw photo attaches markup directly to the document message.
    single_pr = ImageParseResult(title="Single", photo=[ImageRef(url="https://cdn.example/1.jpg")])
    single_pr.platform = Platform.FACEBOOK
    single_pr.raw_url = raw_url
    single_result = PipelineResult(
        parse_result=single_pr,
        processed_list=[ProcessedMedia(source=ImageFile(path=p1, width=100, height=100))],
        output_dir=None,
    )
    single_sender = _fake_sender()
    assert asyncio.run(send_raw(single_sender, single_result, _fake_reporter(), _t=_FAKE_T)) is True
    single_kwargs = single_sender.force_document.await_args.kwargs
    assert [(b.text, b.url) for b in single_kwargs["reply_markup"].inline_keyboard[0]] == [("URL gốc", raw_url)]

    # Multi raw photos with default hidden caption send a plain media_group with no orphan bubble.
    multi_pr = ImageParseResult(
        title="Album",
        photo=[ImageRef(url="https://cdn.example/1.jpg"), ImageRef(url="https://cdn.example/2.jpg")],
    )
    multi_pr.platform = Platform.FACEBOOK
    multi_pr.raw_url = raw_url
    multi_result = PipelineResult(
        parse_result=multi_pr,
        processed_list=[
            ProcessedMedia(source=ImageFile(path=p1, width=100, height=100)),
            ProcessedMedia(source=ImageFile(path=p2, width=100, height=100)),
        ],
        output_dir=None,
    )
    multi_sender = _fake_sender()
    assert asyncio.run(send_raw(multi_sender, multi_result, _fake_reporter(), _t=_FAKE_T)) is True
    multi_sender.media_group.assert_awaited_once()
    multi_sender.text_no_preview.assert_not_awaited()

    # Multi raw photos with <=1024 caption attach it to the last document item.
    cap_sender = _fake_sender()
    cap_sender.config = SettingsConfig(hide_title=False)
    assert asyncio.run(send_raw(cap_sender, multi_result, _fake_reporter(), _t=_FAKE_T)) is True
    cap_sender.media_group.assert_awaited_once()
    sent_docs = cap_sender.media_group.await_args.args[0]
    assert sent_docs[-1].caption == "**Album**"
    cap_sender.text_no_preview.assert_not_awaited()

    # Multi raw photos with >1024 custom caption fall back to text_no_preview.
    long_custom = "B" * 1025
    long_raw_sender = _fake_sender()
    ok = asyncio.run(
        send_raw(long_raw_sender, multi_result, _fake_reporter(), _t=_FAKE_T, custom_content=long_custom)
    )
    assert ok is True
    long_raw_sender.media_group.assert_awaited_once()
    assert long_raw_sender.media_group.await_args.args[0][-1].caption == ""
    long_raw_sender.text_no_preview.assert_awaited_once_with(f"\n\n{long_custom}")

    # Zip archive attaches markup directly to the document message.
    zip_dir = tmp_path / "pack"
    zip_dir.mkdir()
    (zip_dir / "p1.jpg").write_bytes(b"img1")
    zip_result = PipelineResult(
        parse_result=single_pr,
        processed_list=[ProcessedMedia(source=ImageFile(path=zip_dir / "p1.jpg", width=100, height=100))],
        output_dir=zip_dir,
    )
    zip_sender = _fake_sender()
    assert asyncio.run(send_zip(zip_sender, zip_result, _fake_reporter(), _t=_FAKE_T)) is True
    zip_kwargs = zip_sender.document.await_args.kwargs
    assert [(b.text, b.url) for b in zip_kwargs["reply_markup"].inline_keyboard[0]] == [("URL gốc", raw_url)]


def test_send_rich_media_attaches_source_button_to_last_message() -> None:
    raw_url = "https://www.facebook.com/page/posts/pfbid0Rich123"
    markup = build_result_markup(raw_url, None)
    assert markup is not None

    sender = _fake_sender()
    sender.rich_message = AsyncMock(return_value=SimpleNamespace(rich_message=None))
    blocks: list[Any] = [
        InputRichBlockPhoto(photo=InputMediaPhoto(media="p1.jpg")),
        InputRichBlockPhoto(photo=InputMediaPhoto(media="p2.jpg")),
    ]
    asyncio.run(send_rich_media(sender, blocks, [], slideshow=True, reply_markup=markup))
    sender.rich_message.assert_awaited_once()
    assert sender.rich_message.await_args.kwargs["reply_markup"] is markup
