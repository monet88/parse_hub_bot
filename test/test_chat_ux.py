from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from parsehub.errors import InvalidUrlError
from parsehub.types import Platform, VideoFile, VideoParseResult, VideoRef
from pyrogram.enums import ChatAction, ChatType
from pyrogram.errors import FilePartTooBig

import plugins.parse.handlers as parse_handlers
import plugins.parse.reporters as reporters_mod
from i18n import t_
from plugins.parse.context import ParseRequest
from repo.settings import ParseMode, SettingsConfig
from services import CacheEntry, CacheMedia, CacheMediaType, CacheParseResult
from services.media import ProcessedMedia


class _SentMsg:
    def __init__(self, msg_id: int, text: str, *, reply_markup: Any = None) -> None:
        self.id = msg_id
        self.text = text
        self.reply_markup = reply_markup
        self.chat = SimpleNamespace(id=100)
        self.deleted = False
        self.edits: list[tuple[str, Any]] = []

    async def edit_text(self, text: str, **kwargs: Any) -> None:
        self.text = text
        self.edits.append((text, kwargs.get("reply_markup")))

    async def delete(self) -> None:
        self.deleted = True


class _FakeUserMsg:
    def __init__(self, *, chat_type: ChatType = ChatType.PRIVATE, text: str = "https://vt.tiktok.com/abc/") -> None:
        self.id = 1
        self.chat = SimpleNamespace(id=100, type=chat_type)
        self.from_user = SimpleNamespace(id=10)
        self.command: list[str] | None = None
        self.text = text
        self.caption: str | None = None
        self.deleted = False
        self.actions: list[ChatAction] = []
        self.sent_texts: list[_SentMsg] = []
        self.sent_videos: list[dict[str, Any]] = []
        self.sent_documents: list[dict[str, Any]] = []
        self._next_id = 10

    async def delete(self) -> None:
        self.deleted = True

    async def reply_chat_action(self, action: ChatAction) -> None:
        self.actions.append(action)

    async def answer(self, text: str, **kwargs: Any) -> _SentMsg:
        self._next_id += 1
        m = _SentMsg(self._next_id, text, reply_markup=kwargs.get("reply_markup"))
        self.sent_texts.append(m)
        return m

    async def reply_video(self, video: Any, **kwargs: Any) -> Any:
        return await self.answer_video(video, **kwargs)

    async def answer_video(self, video: Any, **kwargs: Any) -> Any:
        self.sent_videos.append({"video": video, **kwargs})
        return SimpleNamespace(video=SimpleNamespace(file_id="vid-fid"), document=None)

    async def reply_document(self, document: Any, **kwargs: Any) -> Any:
        return await self.answer_document(document, **kwargs)

    async def answer_document(self, document: Any, **kwargs: Any) -> Any:
        self.sent_documents.append({"document": document, **kwargs})
        return SimpleNamespace(document=SimpleNamespace(file_id="doc-fid"))


def _setup_common(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ack_delay: float = 0.03,
    chat_action_interval: float = 0.025,
) -> None:
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr(reporters_mod, "STATUS_ACK_DELAY_SECONDS", ack_delay)
    monkeypatch.setattr(reporters_mod, "CHAT_ACTION_REFRESH_SECONDS", chat_action_interval)


def _make_req(
    msg: _FakeUserMsg, url: str = "https://vt.tiktok.com/abc/", *, config: SettingsConfig | None = None
) -> ParseRequest:
    return ParseRequest(
        cli=None,  # type: ignore[arg-type]
        msg=msg,  # type: ignore[arg-type]
        url=url,
        mode=ParseMode.PREVIEW,
        config=config or SettingsConfig(),
        t_=t_["vi-vn"],
        delete_share_url_msg=False,
    )


def test_fast_cache_hit_emits_typing_and_zero_status_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_common(monkeypatch, ack_delay=0.15)

    class FakeCache:
        async def get(self, key: str) -> CacheEntry:
            return CacheEntry(
                parse_result=CacheParseResult(title="t", content="c"),
                media=[CacheMedia(type=CacheMediaType.VIDEO, file_id="cached-vid")],
            )

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class FakeSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            return url

    monkeypatch.setattr(parse_handlers, "persistent_cache", FakeCache())
    monkeypatch.setattr(parse_handlers, "ParseService", FakeSvc)

    msg = _FakeUserMsg()
    req = _make_req(msg)

    async def scenario() -> None:
        await parse_handlers._handle_parse_batch([req], msg, delete_on_success=True)  # type: ignore[arg-type]
        await asyncio.sleep(0.2)

    asyncio.run(scenario())
    assert msg.actions[0] == ChatAction.TYPING
    assert msg.sent_texts == []
    assert len(msg.sent_videos) == 1
    assert msg.sent_videos[0]["video"] == "cached-vid"
    assert msg.deleted is True


def test_slow_resolve_shows_single_plain_status_and_refreshes_upload_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_common(monkeypatch, ack_delay=0.02, chat_action_interval=0.025)

    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"mp4")

    class EmptyCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class SlowSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            await asyncio.sleep(0.06)
            return url

    class FakePipeline:
        waited = False

        def __init__(self, url: str, raw_url: str, reporter: Any, **kwargs: Any) -> None:
            self._reporter = reporter

        def __enter__(self) -> FakePipeline:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> Any:
            await self._reporter.report("解 析 中...")
            await self._reporter.report("下 载 中... | 50%")
            await self._reporter.report("处 理 中...")
            pr = VideoParseResult(
                title="t",
                video=VideoRef(url="https://cdn.example/v.mp4"),
            )
            pr.platform = Platform.TIKTOK
            pr.raw_url = "https://vt.tiktok.com/abc/"
            vf = VideoFile(path=video_file, width=1080, height=1920, duration=5)
            return SimpleNamespace(
                parse_result=pr,
                processed_list=[ProcessedMedia(source=vf, output_paths=[video_file])],
                output_dir=None,
                parse_s=0.1,
                download_s=0.1,
                process_s=0.0,
            )

    msg = _FakeUserMsg()
    status_deleted_before_upload = False

    orig_answer_video = msg.answer_video

    async def slow_upload(video: Any, **kwargs: Any) -> Any:
        nonlocal status_deleted_before_upload
        status_deleted_before_upload = len(msg.sent_texts) == 1 and msg.sent_texts[0].deleted is True
        await asyncio.sleep(0.08)
        return await orig_answer_video(video, **kwargs)

    msg.answer_video = slow_upload  # type: ignore[method-assign]

    monkeypatch.setattr(parse_handlers, "persistent_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "parse_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "ParseService", SlowSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)

    async def scenario() -> None:
        await parse_handlers._handle_parse_batch([_make_req(msg)], msg, delete_on_success=True)  # type: ignore[arg-type]
        count_after = len(msg.actions)
        await asyncio.sleep(0.06)
        assert len(msg.actions) == count_after

    asyncio.run(scenario())

    assert len(msg.sent_texts) == 1
    status = msg.sent_texts[0]
    assert status.text == "Đang xử lý..."
    assert "▎" not in status.text and "<b>" not in status.text
    assert status.edits == []
    assert status_deleted_before_upload is True
    assert msg.actions[0] == ChatAction.TYPING
    upload_actions = [a for a in msg.actions if a == ChatAction.UPLOAD_VIDEO]
    assert len(upload_actions) >= 2
    assert msg.deleted is True


def test_batch_shares_one_status_and_preserves_error_on_partial_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_common(monkeypatch, ack_delay=0.01, chat_action_interval=0.05)

    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"mp4")

    class EmptyCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class MixedSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            await asyncio.sleep(0.04)
            if "bad" in url:
                raise InvalidUrlError("bad link")
            return url

    class FakePipeline:
        waited = False

        def __init__(self, url: str, raw_url: str, reporter: Any, **kwargs: Any) -> None:
            self._reporter = reporter

        def __enter__(self) -> FakePipeline:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> Any:
            await self._reporter.report("解 析 中...")
            pr = VideoParseResult(title="t", video=VideoRef(url="https://cdn.example/v.mp4"))
            pr.platform = Platform.TIKTOK
            pr.raw_url = "https://vt.tiktok.com/good/"
            vf = VideoFile(path=video_file, width=1080, height=1920, duration=5)
            return SimpleNamespace(
                parse_result=pr,
                processed_list=[ProcessedMedia(source=vf, output_paths=[video_file])],
                output_dir=None,
                parse_s=0.1,
                download_s=0.1,
                process_s=0.0,
            )

    monkeypatch.setattr(parse_handlers, "persistent_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "parse_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "ParseService", MixedSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)

    msg = _FakeUserMsg()
    cfg = SettingsConfig(keep_error_log=True)
    reqs = [
        _make_req(msg, "https://vt.tiktok.com/good/", config=cfg),
        _make_req(msg, "https://vt.tiktok.com/bad/", config=cfg),
    ]
    asyncio.run(parse_handlers._handle_parse_batch(reqs, msg, delete_on_success=True))  # type: ignore[arg-type]

    processing_msgs = [m for m in msg.sent_texts if m.text == "Đang xử lý..."]
    error_msgs = [m for m in msg.sent_texts if "bad link" in m.text]
    assert len(processing_msgs) <= 1
    assert len(error_msgs) == 1
    assert error_msgs[0].deleted is False
    assert [(b.text, b.url) for b in error_msgs[0].reply_markup.inline_keyboard[0]] == [
        ("URL gốc", "https://vt.tiktok.com/bad/")
    ]
    assert msg.deleted is False


def test_noprogress_and_channel_chat_actions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _setup_common(monkeypatch, ack_delay=0.01, chat_action_interval=0.03)

    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"mp4")

    class EmptyCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class FastSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            await asyncio.sleep(0.03)
            return url

    class FakePipeline:
        waited = False

        def __init__(self, url: str, raw_url: str, reporter: Any, **kwargs: Any) -> None:
            self._reporter = reporter

        def __enter__(self) -> FakePipeline:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> Any:
            await self._reporter.report("解 析 中...")
            pr = VideoParseResult(title="t", video=VideoRef(url="https://cdn.example/v.mp4"))
            pr.platform = Platform.TIKTOK
            pr.raw_url = "https://vt.tiktok.com/abc/"
            vf = VideoFile(path=video_file, width=1080, height=1920, duration=5)
            return SimpleNamespace(
                parse_result=pr,
                processed_list=[ProcessedMedia(source=vf, output_paths=[video_file])],
                output_dir=None,
                parse_s=0.1,
                download_s=0.1,
                process_s=0.0,
            )

    monkeypatch.setattr(parse_handlers, "persistent_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "parse_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "ParseService", FastSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)

    # noprogress=True in private chat: 0 status messages, ChatActions still emitted.
    priv_msg = _FakeUserMsg(chat_type=ChatType.PRIVATE)
    asyncio.run(
        parse_handlers._handle_parse_batch(
            [_make_req(priv_msg, config=SettingsConfig(noprogress=True))],
            priv_msg,  # type: ignore[arg-type]
            delete_on_success=True,
        )
    )
    assert priv_msg.sent_texts == []
    assert ChatAction.TYPING in priv_msg.actions
    assert ChatAction.UPLOAD_VIDEO in priv_msg.actions

    # Channel: 0 ChatActions emitted.
    chan_msg = _FakeUserMsg(chat_type=ChatType.CHANNEL)
    asyncio.run(
        parse_handlers._handle_parse_batch(
            [_make_req(chan_msg)],
            chan_msg,  # type: ignore[arg-type]
            delete_on_success=False,
        )
    )
    assert chan_msg.actions == []


def test_upload_failure_skips_force_document_on_size_limit_and_keeps_direct_url_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_common(monkeypatch, ack_delay=0.01, chat_action_interval=0.05)

    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"mp4")
    direct_url = "https://cdn.example/hq.mp4"
    raw_url = "https://vt.tiktok.com/abc/"

    class EmptyCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class FastSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            return url

    class FakePipeline:
        waited = False

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> FakePipeline:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> Any:
            pr = VideoParseResult(title="t", video=VideoRef(url=direct_url))
            pr.platform = Platform.TIKTOK
            pr.raw_url = raw_url
            vf = VideoFile(path=video_file, width=1080, height=1920, duration=5)
            return SimpleNamespace(
                parse_result=pr,
                processed_list=[ProcessedMedia(source=vf, output_paths=[video_file])],
                output_dir=None,
                parse_s=0.1,
                download_s=0.1,
                process_s=0.0,
            )

    scheduled_tasks: list[Any] = []

    def _record_task(coro: Any) -> None:
        coro.close()
        scheduled_tasks.append(coro)

    monkeypatch.setattr(reporters_mod, "track_task", _record_task)
    monkeypatch.setattr(parse_handlers, "persistent_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "parse_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "ParseService", FastSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)

    # 1. Size-limit error -> skips force_document, posts persistent friendly fallback with 2 buttons.
    msg_size = _FakeUserMsg()

    async def fail_too_big(*args: Any, **kwargs: Any) -> Any:
        raise FilePartTooBig()

    msg_size.answer_video = fail_too_big  # type: ignore[method-assign]
    ok = asyncio.run(parse_handlers.handle_parse(_make_req(msg_size, raw_url)))
    assert ok is False
    assert msg_size.sent_documents == []
    assert len(msg_size.sent_texts) == 1
    fb_msg = msg_size.sent_texts[0]
    assert "bấm nút bên dưới" in fb_msg.text
    assert [(b.text, b.url) for b in fb_msg.reply_markup.inline_keyboard[0]] == [
        ("Tải chất lượng cao nhất", direct_url),
        ("URL gốc", raw_url),
    ]
    assert scheduled_tasks == []

    # 2. Kurigram ValueError("Can't upload files bigger than 2000 MiB") also skips force_document.
    msg_val_size = _FakeUserMsg()

    async def fail_kurigram_size(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("Can't upload files bigger than 2000 MiB")

    msg_val_size.answer_video = fail_kurigram_size  # type: ignore[method-assign]
    ok_val = asyncio.run(parse_handlers.handle_parse(_make_req(msg_val_size, raw_url)))
    assert ok_val is False
    assert msg_val_size.sent_documents == []
    assert len(msg_val_size.sent_texts) == 1
    assert "bấm nút bên dưới" in msg_val_size.sent_texts[0].text
    assert scheduled_tasks == []

    # 3. Codec/media error -> retries force_document and succeeds.
    msg_codec = _FakeUserMsg()

    async def fail_codec(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("VIDEO_CONTENT_TYPE_INVALID")

    msg_codec.answer_video = fail_codec  # type: ignore[method-assign]
    ok_codec = asyncio.run(parse_handlers.handle_parse(_make_req(msg_codec, raw_url)))
    assert ok_codec is True
    assert len(msg_codec.sent_documents) == 1
    assert msg_codec.sent_documents[0]["force_document"] is True

    # 4. Upload failure without direct_url -> normal report_error with URL gốc + 15s auto-delete task.
    class NoDirectPipeline(FakePipeline):
        async def run(self) -> Any:
            pr = VideoParseResult(title="t", video=VideoRef(url=""))
            pr.platform = Platform.FACEBOOK
            pr.raw_url = raw_url
            vf = VideoFile(path=video_file, width=1080, height=1920, duration=5)
            return SimpleNamespace(
                parse_result=pr,
                processed_list=[ProcessedMedia(source=vf, output_paths=[video_file])],
                output_dir=None,
                parse_s=0.1,
                download_s=0.1,
                process_s=0.0,
            )

    monkeypatch.setattr(parse_handlers, "ParsePipeline", NoDirectPipeline)
    msg_no_direct = _FakeUserMsg()
    msg_no_direct.answer_video = fail_too_big  # type: ignore[method-assign]
    ok_no_direct = asyncio.run(parse_handlers.handle_parse(_make_req(msg_no_direct, raw_url)))
    assert ok_no_direct is False
    assert len(msg_no_direct.sent_texts) == 1
    err_msg = msg_no_direct.sent_texts[0]
    assert [(b.text, b.url) for b in err_msg.reply_markup.inline_keyboard[0]] == [("URL gốc", raw_url)]
    assert len(scheduled_tasks) == 1


def test_passive_group_facebook_error_dismisses_status_silently(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_common(monkeypatch, ack_delay=0.01, chat_action_interval=0.03)

    class EmptyCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class SlowFailFbSvc:
        def is_facebook(self, url: str | None) -> bool:
            return True

        def looks_like_facebook(self, text: str | None) -> bool:
            return True

        async def get_raw_url(self, url: str) -> str:
            await asyncio.sleep(0.04)
            raise InvalidUrlError("fb expired")

    monkeypatch.setattr(parse_handlers, "persistent_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "parse_cache", EmptyCache())
    monkeypatch.setattr(parse_handlers, "ParseService", SlowFailFbSvc)

    fb_url = "https://www.facebook.com/share/r/1FarKVskEd/"
    group_msg = _FakeUserMsg(chat_type=ChatType.SUPERGROUP, text=fb_url)
    asyncio.run(
        parse_handlers._handle_parse_batch(
            [_make_req(group_msg, fb_url)],
            group_msg,  # type: ignore[arg-type]
            delete_on_success=True,
        )
    )
    assert len(group_msg.sent_texts) == 1
    assert group_msg.sent_texts[0].text == "Đang xử lý..."
    assert group_msg.sent_texts[0].deleted is True
    assert group_msg.deleted is False
