import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from itertools import batched
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import parse_qsl, urlsplit

from easy_ai18n import PreLocaleSelector
from parsehub.types import (
    AniFile,
    AniRef,
    AnyMediaRef,
    AnyParseResult,
    ImageFile,
    LivePhotoFile,
    MusicFile,
    Platform,
    VideoFile,
)
from pyrogram import Client, enums
from pyrogram.errors import (
    FilePartsInvalid,
    FilePartTooBig,
    FloodWait,
    Forbidden,
    SlowmodeWait,
    WebdocumentSizeTooBig,
    WebpageCurlFailed,
    WebpageMediaEmpty,
)
from pyrogram.types import (
    InlineKeyboardButton as Ikb,
)
from pyrogram.types import (
    InlineKeyboardMarkup as Ikm,
)
from pyrogram.types import (
    InputMediaAnimation,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichBlock,
    InputRichBlockAnimation,
    InputRichBlockDocument,
    InputRichBlockPhoto,
    InputRichBlockVideo,
    InputRichMessage,
    LinkPreviewOptions,
    Message,
)

from core import bs
from log import logger
from plugins.helpers import build_caption, build_caption_by_str, format_label
from plugins.parse.cache import (
    build_cached_media_group,
    cache_media_from_message,
    cache_media_from_rich_message,
)
from plugins.parse.context import GIF_ONLY_SKIP_DOWNLOAD_COUNT_THRESHOLD
from plugins.parse.rich import (
    RICH_MEDIA_LIMIT,
    cached_rich_media_blocks,
    is_rich_media_result,
    rich_caption_blocks,
    rich_media_messages,
)
from repo.settings import SettingsConfig
from services import CacheEntry, CacheMedia, CacheMediaType, CacheParseResult, PipelineResult, StatusReporter
from services.media import ProcessedMedia, fetch_thumb, resolve_media_info
from utils.helpers import pack_dir_to_tar_gz, to_list, track_task
from utils.redaction import redact_error

logger = logger.bind(name="ParseSender")
MAX_RETRIES = 5


type ReplyMediaGroupItem = InputMediaPhoto | InputMediaVideo | InputMediaDocument
type PathType = str | os.PathLike[str]


@dataclass(frozen=True, slots=True)
class MessageSender:
    cli: Client
    msg: Message
    config: SettingsConfig
    delete_after_seconds: float | None = None

    def delete_after(self, seconds: float | int | None) -> "MessageSender":
        if not seconds:
            return self
        return replace(self, delete_after_seconds=float(seconds))

    def _delete_later(self, sent: Message | Sequence[Message]) -> None:
        if self.delete_after_seconds is None:
            return

        messages = to_list(sent)

        async def fn() -> None:
            await asyncio.sleep(self.delete_after_seconds or 0)
            for message in messages:
                try:
                    await message.delete()
                except Exception as e:
                    logger.debug(
                        f"定时删除消息失败: chat_id={message.chat and message.chat.id}, "
                        f"msg_id={message.id}, error={redact_error(e)}"
                    )

        track_task(fn())

    async def _send_and_schedule_delete[T](self, send_coro_fn: Callable[[], Awaitable[T]]) -> T:
        sent = await self._send(send_coro_fn)
        if isinstance(sent, Message) or isinstance(sent, list):
            self._delete_later(sent)
        return sent

    @staticmethod
    async def _send[T](send_coro_fn: Callable[[], Awaitable[T]]) -> T:
        for attempt in range(MAX_RETRIES):
            try:
                return await send_coro_fn()
            except (FloodWait, SlowmodeWait) as e:
                if attempt < MAX_RETRIES - 1:
                    wait_seconds = e.seconds or 0.5
                    logger.warning(f"{e.ID} 重试 ({attempt + 1}/{MAX_RETRIES})，等待 {wait_seconds}s")
                    await asyncio.sleep(float(wait_seconds))
                else:
                    raise
            except Forbidden as e:
                logger.warning(f"消息发送失败, Bot 无权限: {redact_error(e)}")
                raise
            except Exception as e:
                logger.warning(f"消息发送失败: {redact_error(e)}")
                raise
            await asyncio.sleep(0.5)
        raise RuntimeError("消息发送失败")

    async def chat_action(self, action: enums.ChatAction) -> None:
        if getattr(getattr(self.msg, "chat", None), "type", None) == enums.ChatType.CHANNEL:
            return
        reply_action = getattr(self.msg, "reply_chat_action", None)
        if not callable(reply_action):
            return
        try:
            await reply_action(action)
        except Exception:
            pass

    async def typing(self) -> None:
        await self.chat_action(enums.ChatAction.TYPING)

    async def upload_document(self) -> None:
        await self.chat_action(enums.ChatAction.UPLOAD_DOCUMENT)

    async def upload_photo(self) -> None:
        await self.chat_action(enums.ChatAction.UPLOAD_PHOTO)

    async def upload_video(self) -> None:
        await self.chat_action(enums.ChatAction.UPLOAD_VIDEO)

    async def upload_audio(self) -> None:
        await self.chat_action(enums.ChatAction.UPLOAD_AUDIO)

    async def text(
        self,
        text: str,
        *,
        link_preview_options: LinkPreviewOptions | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    self.msg.reply if self.config.reply_msg else self.msg.answer,
                    text,
                    link_preview_options=link_preview_options,
                    reply_markup=reply_markup,
                )
            ),
        )

    async def text_no_preview(self, text: str, *, reply_markup: Ikm | None = None) -> Message:
        return await self.text(
            text,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=reply_markup,
        )

    async def text_with_preview_above(self, text: str, *, reply_markup: Ikm | None = None) -> Message:
        return await self.text(
            text,
            link_preview_options=LinkPreviewOptions(show_above_text=True),
            reply_markup=reply_markup,
        )

    async def document(
        self,
        document: PathType | BinaryIO,
        *,
        caption: str | None = None,
        force_document: bool | None = None,
        use_reply_policy: bool = True,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    (self.msg.reply_document if self.config.reply_msg else self.msg.answer_document)
                    if use_reply_policy
                    else self.msg.reply_document,
                    document,
                    caption=caption or "",
                    force_document=force_document,
                    reply_markup=reply_markup,
                )
            ),
        )

    def reply_to(self, msg: Message) -> "MessageSender":
        return replace(self, msg=msg)

    async def force_document(
        self,
        document: PathType | BinaryIO,
        *,
        caption: str | None = None,
        use_reply_policy: bool = True,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return await self.document(
            document,
            caption=caption,
            force_document=True,
            use_reply_policy=use_reply_policy,
            reply_markup=reply_markup,
        )

    async def photo(
        self,
        photo: PathType | BinaryIO,
        *,
        caption: str | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    self.msg.reply_photo if self.config.reply_msg else self.msg.answer_photo,
                    photo,
                    caption=caption or "",
                    reply_markup=reply_markup,
                )
            ),
        )

    async def video(
        self,
        video: PathType | BinaryIO,
        *,
        caption: str | None = None,
        video_cover: PathType | BinaryIO | None = None,
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
        supports_streaming: bool | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    self.msg.reply_video if self.config.reply_msg else self.msg.answer_video,
                    video,
                    caption=caption or "",
                    video_cover=video_cover,
                    duration=duration or 0,
                    width=width or 0,
                    height=height or 0,
                    supports_streaming=True if supports_streaming is None else supports_streaming,
                    reply_markup=reply_markup,
                )
            ),
        )

    async def streaming_video(
        self,
        video: PathType | BinaryIO,
        *,
        caption: str | None = None,
        video_cover: PathType | BinaryIO | None = None,
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return await self.video(
            video,
            caption=caption,
            video_cover=video_cover,
            duration=duration,
            width=width,
            height=height,
            supports_streaming=True,
            reply_markup=reply_markup,
        )

    async def streaming_video_with_cover_fallback(
        self,
        video: PathType | BinaryIO,
        *,
        caption: str | None = None,
        video_cover: PathType | BinaryIO | None = None,
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        try:
            return await self.streaming_video(
                video,
                caption=caption,
                video_cover=video_cover,
                duration=duration,
                width=width,
                height=height,
                reply_markup=reply_markup,
            )
        except (WebpageCurlFailed, WebpageMediaEmpty):
            logger.warning("Tg 获取封面失败, 移除封面上传")
            return await self.streaming_video(
                video,
                caption=caption,
                duration=duration,
                width=width,
                height=height,
                reply_markup=reply_markup,
            )

    async def animation(
        self,
        animation: PathType | BinaryIO,
        *,
        caption: str | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    self.msg.reply_animation if self.config.reply_msg else self.msg.answer_animation,
                    animation,
                    caption=caption or "",
                    reply_markup=reply_markup,
                )
            ),
        )

    async def audio(
        self,
        audio: PathType | BinaryIO,
        *,
        caption: str | None = None,
        duration: int | None = None,
        title: str | None = None,
        thumb: PathType | BinaryIO | None = None,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    self.msg.reply_audio if self.config.reply_msg else self.msg.answer_audio,
                    audio,
                    caption=caption or "",
                    duration=duration or 0,
                    title=title,
                    thumb=thumb,
                    reply_markup=reply_markup,
                )
            ),
        )

    async def media_group(self, media: Sequence[ReplyMediaGroupItem]) -> list[Message]:
        return await self._send_and_schedule_delete(
            partial(
                self.msg.reply_media_group if self.config.reply_msg else self.msg.answer_media_group,
                media=cast(Any, list(media)),
            )
        )

    async def rich_message(
        self,
        rich_message: InputRichMessage,
        *,
        reply_markup: Ikm | None = None,
    ) -> Message:
        return cast(
            Message,
            await self._send_and_schedule_delete(
                partial(
                    self.msg.reply_rich if self.config.reply_msg else self.msg.answer_rich,
                    rich_message=rich_message,
                    reply_markup=reply_markup,
                )
            ),
        )


async def send_raw(
    sender: MessageSender,
    result: PipelineResult,
    reporter: StatusReporter,
    *,
    _t: PreLocaleSelector,
    custom_content: str = "",
) -> bool:
    """Raw 模式：将文件以原始文档形式上传。"""
    logger.debug("Raw 模式, 直接上传文件")
    upload_cm = (
        reporter.upload_action(enums.ChatAction.UPLOAD_DOCUMENT)
        if hasattr(reporter, "upload_action")
        else contextlib.nullcontext()
    )
    try:
        caption = build_caption(result.parse_result, config=sender.config, custom_content=custom_content)
        docs: list[InputMediaDocument] = []
        gifs = []
        livephoto_videos: dict[int, InputMediaDocument] = {}

        for processed in result.processed_list:
            file_paths = processed.output_paths or [processed.source.path]
            file_path = file_paths[0]
            doc = InputMediaDocument(media=str(file_path))
            if isinstance(processed.source, AniFile):
                gifs.append(doc)
            elif isinstance(processed.source, LivePhotoFile):
                docs.append(doc)
                livephoto_videos[len(docs) - 1] = InputMediaDocument(media=str(processed.source.video_path))
            else:
                docs.append(doc)

        async with upload_cm:
            if len(docs + gifs) == 1:
                all_docs = docs + gifs
                single_markup = build_result_markup(result.parse_result.raw_url, _direct_media_url(result.parse_result))
                sent_msg = await sender.force_document(
                    media_input(all_docs[0].media),
                    caption=caption,
                    reply_markup=single_markup,
                )
                if livephoto_videos and sent_msg:
                    await sender.reply_to(sent_msg).force_document(
                        media_input(livephoto_videos[0].media),
                        use_reply_policy=False,
                    )
            else:
                msgs: list[Message] = []
                doc_batches = list(batched(docs, 10))
                caption_attached = not caption.strip()
                for batch_idx, batch in enumerate(doc_batches):
                    batch_list = list(batch)
                    if batch_idx == len(doc_batches) - 1:
                        caption_attached = _attach_media_group_caption(
                            batch_list, caption, is_document_group=True
                        )
                    mg = await sender.media_group(batch_list)
                    msgs.extend(mg)
                if livephoto_videos:
                    for idx, media_doc in livephoto_videos.items():
                        await sender.reply_to(msgs[idx]).force_document(
                            media_input(media_doc.media),
                            use_reply_policy=False,
                        )
                if gifs:
                    await sender.text(
                        format_label(_t("GIF 下载链接")),
                        reply_markup=build_gif_button(to_list(result.parse_result.media)),
                    )
                if not caption_attached and caption.strip():
                    await sender.text_no_preview(caption)

    except Exception as e:
        logger.error(f"Raw 模式上传失败: {redact_error(e)}")
        report_fallback = getattr(reporter, "report_upload_fallback", None)
        if callable(report_fallback):
            handled = await report_fallback(
                raw_url=result.parse_result.raw_url,
                direct_url=_direct_media_url(result.parse_result),
            )
            if handled:
                return False
        await reporter.report_error(_t("上传"), e)
        return False
    else:
        await reporter.dismiss()
        return True
    finally:
        result.cleanup()


async def send_zip(
    sender: MessageSender,
    result: PipelineResult,
    reporter: StatusReporter,
    *,
    _t: PreLocaleSelector,
    custom_content: str = "",
) -> bool:
    logger.debug("Zip 模式, 开始打包")
    await reporter.report(_t("打 包 中..."))
    pack_path: Path | None = None
    try:
        caption = build_caption(result.parse_result, config=sender.config, custom_content=custom_content)
        if result.output_dir is None:
            raise ValueError("缺少打包目录")
        pack_path = result.output_dir.with_suffix(".tar.gz")
        pack_path = await asyncio.to_thread(pack_dir_to_tar_gz, result.output_dir)
    except Exception as e:
        if pack_path is not None:
            pack_path.unlink(missing_ok=True)
        logger.error(f"打包失败: {redact_error(e)}")
        await reporter.report_error(_t("打包"), Exception("..."))
        return False
    finally:
        result.cleanup()

    upload_cm = (
        reporter.upload_action(enums.ChatAction.UPLOAD_DOCUMENT)
        if hasattr(reporter, "upload_action")
        else contextlib.nullcontext()
    )
    try:
        async with upload_cm:
            await sender.document(
                str(pack_path),
                caption=caption,
                reply_markup=build_result_markup(result.parse_result.raw_url, None),
            )
    except Exception as e:
        logger.error(f"上传失败: {redact_error(e)}")
        await reporter.report_error(_t("上传"), e)
        return False
    else:
        await reporter.dismiss()
        return True
    finally:
        if not bs.debug_skip_cleanup:
            logger.debug("清理压缩包")
            pack_path.unlink(missing_ok=True)


async def send_media(
    sender: MessageSender,
    parse_result: AnyParseResult,
    processed_list: list[ProcessedMedia],
    caption: str,
    *,
    _t: PreLocaleSelector,
) -> CacheEntry | None:
    """构建、发送媒体，并返回缓存条目。"""
    media_refs = to_list(parse_result.media)
    direct_url = _direct_media_url(parse_result)
    reply_markup = build_result_markup(parse_result.raw_url, direct_url)

    if len(processed_list) == 1 and isinstance(processed_list[0].source, MusicFile):
        media_list = await send_music(
            sender,
            media_refs[0],
            processed_list[0],
            caption,
            title=parse_result.title,
            reply_markup=reply_markup,
        )
    else:
        photos_videos, animations = await asyncio.to_thread(
            build_input_media, media_refs, processed_list, video_cover=sender.config.video_cover
        )
        all_count = len(photos_videos) + len(animations)
        logger.debug(f"媒体分类完成: animations={len(animations)}, photos_videos={len(photos_videos)}")

        if all_count == 1:
            logger.debug("单媒体模式发送")
            media_list = await send_single(sender, photos_videos, animations, caption, reply_markup=reply_markup)
        else:
            logger.debug(f"多媒体模式发送: total={all_count}")
            media_list = await send_multi(
                sender,
                photos_videos,
                animations,
                caption,
                media_refs,
                _t=_t,
                reply_markup=build_result_markup(parse_result.raw_url, None),
            )

    if media_list is None:
        return None
    return CacheEntry(
        parse_result=CacheParseResult(title=parse_result.title, content=parse_result.content),
        media=media_list,
        rich_media=is_rich_media_result(parse_result),
        direct_url=direct_url,
        direct_url_expires_at=_direct_url_expires_at(direct_url),
    )


async def send_cached(
    sender: MessageSender,
    entry: CacheEntry,
    url: str,
    *,
    custom_content: str = "",
    _t: PreLocaleSelector | None = None,
) -> None:
    """从 file_id 缓存直接发送，跳过解析/下载/转码。"""
    logger.debug(f"缓存发送: media={entry.media}")
    direct_url = None
    if entry.direct_url and entry.direct_url_expires_at and time.time() < entry.direct_url_expires_at:
        direct_url = entry.direct_url
    reply_markup = build_result_markup(url, direct_url)
    caption = build_caption_by_str(
        entry.parse_result.title,
        entry.parse_result.content,
        url,
        entry.telegraph_url,
        hide_source=sender.config.hide_source,
        custom_content=custom_content,
        hide_title=sender.config.hide_title,
        hide_desc=sender.config.hide_desc,
        rich=entry.rich,
    )

    if entry.rich:
        await sender.rich_message(rich_message=InputRichMessage(markdown=caption))
        return

    if entry.telegraph_url:
        await sender.text_with_preview_above(caption)
        return

    if not entry.media:
        await sender.text_no_preview(caption)
        return

    source_markup = build_result_markup(url, None)
    if sender.config.rich_media_mode and entry.rich_media:
        try:
            caption_blocks = rich_caption_blocks(
                entry.parse_result.title,
                entry.parse_result.content,
                url,
                sender.config,
                custom_content=custom_content,
            )
            await send_rich_media(
                sender,
                cached_rich_media_blocks(entry.media),
                caption_blocks,
                slideshow=sender.config.rich_slideshow,
                _t=_t,
                reply_markup=source_markup,
            )
            return
        except Exception as e:
            logger.warning(f"富文本缓存发送失败, 退回常规发送: {redact_error(e)}")

    if len(entry.media) == 1:
        await send_cached_single(
            sender, entry.media[0], caption, video_cover=sender.config.video_cover, reply_markup=reply_markup
        )
    else:
        await send_cached_multi(
            sender,
            entry.media,
            caption,
            video_cover=sender.config.video_cover,
            reply_markup=source_markup,
        )


async def send_rich_media(
    sender: MessageSender,
    blocks: list[InputRichBlock],
    caption_blocks: list[InputRichBlock],
    *,
    slideshow: bool,
    _t: PreLocaleSelector | None = None,
    reply_markup: Ikm | None = None,
) -> list[CacheMedia] | None:
    """图文/多媒体以富文本消息发送: 所有媒体进幻灯片/拼图(超出上限自动分条, 文档块除外),
    文档独立块和 caption 块附在最后一条。返回缓存媒体, 与返回块数不符时返回 None。"""
    # 文档块无法进幻灯片/拼图, 拆为独立块
    standalone = [b for b in blocks if isinstance(b, InputRichBlockDocument)]
    slideshow_blocks = [b for b in blocks if not isinstance(b, InputRichBlockDocument)]

    messages = list(rich_media_messages(blocks, caption_blocks, slideshow=slideshow, limit=RICH_MEDIA_LIMIT, _t=_t))
    media_list: list[CacheMedia] = []
    for idx, message in enumerate(messages):
        await sender.upload_photo()
        sent = await sender.rich_message(
            message,
            reply_markup=reply_markup if idx == len(messages) - 1 else None,
        )
        if sent:
            media_list.extend(cache_media_from_rich_message(sent))

    # 幻灯片/拼图里的视频会被 Tg 以 animation 块返回, 块类型不可信, 按顺序与输入块配对取输入类型
    media_inputs = slideshow_blocks + standalone
    if len(media_list) != len(media_inputs):
        logger.warning(f"富文本媒体数量不符: sent={len(media_inputs)}, got={len(media_list)}, 不写缓存")
        return None
    type_map: dict[type, CacheMediaType] = {
        InputRichBlockPhoto: CacheMediaType.PHOTO,
        InputRichBlockVideo: CacheMediaType.VIDEO,
        InputRichBlockAnimation: CacheMediaType.ANIMATION,
        InputRichBlockDocument: CacheMediaType.DOCUMENT,
    }
    return [
        CacheMedia(
            type=type_map.get(type(block), cm.type),
            file_id=cm.file_id,
            cover_file_id=cm.cover_file_id,
        )
        for block, cm in zip(media_inputs, media_list, strict=True)
    ]


def media_input(media: PathType | BinaryIO | None) -> PathType | BinaryIO:
    return cast(PathType | BinaryIO, media)


def build_input_media(
    media_refs: Sequence[AnyMediaRef], processed_list: list[ProcessedMedia], *, video_cover: bool
) -> tuple[list[InputMediaPhoto | InputMediaVideo], list[InputMediaAnimation]]:
    """根据处理结果和媒体引用构建 Telegram InputMedia 列表。"""
    photos_videos: list[InputMediaPhoto | InputMediaVideo] = []
    animations: list[InputMediaAnimation] = []

    for media_ref, processed in zip(media_refs, processed_list, strict=False):
        file_paths = processed.output_paths or [processed.source.path]
        for file_path in file_paths:
            file_path_str = str(file_path)
            width, height, duration = resolve_media_info(processed, file_path_str)

            match processed.source:
                case ImageFile():
                    photos_videos.append(InputMediaPhoto(media=file_path_str))
                case AniFile():
                    animations.append(InputMediaAnimation(media=file_path_str))
                case VideoFile():
                    photos_videos.append(
                        InputMediaVideo(
                            media=file_path_str,
                            video_cover=media_ref.thumb_url if video_cover else None,
                            duration=duration,
                            width=width,
                            height=height,
                            supports_streaming=True,
                        )
                    )
                case LivePhotoFile():
                    vid_w, vid_h, vid_dur = resolve_media_info(processed, processed.source.video_path)
                    photos_videos.append(
                        InputMediaVideo(
                            media=processed.source.video_path,
                            video_cover=file_path_str if video_cover else None,
                            duration=vid_dur,
                            width=vid_w,
                            height=vid_h,
                            supports_streaming=True,
                        )
                    )

    return photos_videos, animations


MEDIA_GROUP_CAPTION_LIMIT = 1024

_SIZE_LIMIT_ERROR_MARKERS = (
    "bigger than",
    "too large",
    "too big",
    "entity_too_large",
    "file_part_too_big",
    "file_parts_invalid",
    "file size exceeds",
)


def is_upload_size_limit_error(exc: BaseException) -> bool:
    if isinstance(exc, (FilePartTooBig, FilePartsInvalid, WebdocumentSizeTooBig)):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _SIZE_LIMIT_ERROR_MARKERS)


def _attach_media_group_caption(
    batch: Sequence[Any],
    caption: str,
    *,
    is_document_group: bool = False,
) -> bool:
    if not caption.strip():
        return True
    if not batch or len(caption.encode("utf-16-le")) // 2 > MEDIA_GROUP_CAPTION_LIMIT:
        return False
    target = batch[-1] if is_document_group else batch[0]
    target.caption = caption
    return True


async def send_single(
    sender: MessageSender,
    photos_videos: list[InputMediaPhoto | InputMediaVideo],
    animations: list[InputMediaAnimation],
    caption: str,
    *,
    reply_markup: Ikm | None = None,
) -> list[CacheMedia] | None:
    """发送单个媒体，返回 CacheMedia 列表。上传失败时降级为 document。"""
    media_list: list[CacheMedia] = []
    all_media = animations + photos_videos

    try:
        sent: Message | None = None
        if animations:
            sent = await sender.animation(media_input(animations[0].media), caption=caption, reply_markup=reply_markup)
        else:
            single = photos_videos[0]
            match single:
                case InputMediaPhoto():
                    sent = await sender.photo(media_input(single.media), caption=caption, reply_markup=reply_markup)
                case InputMediaVideo():
                    sent = await sender.streaming_video_with_cover_fallback(
                        media_input(single.media),
                        caption=caption,
                        video_cover=single.video_cover,
                        duration=single.duration,
                        width=single.width,
                        height=single.height,
                        reply_markup=reply_markup,
                    )

        if sent and (cm := cache_media_from_message(sent)):
            media_list.append(cm)
    except Exception as e:
        if is_upload_size_limit_error(e):
            raise
        logger.warning(f"上传失败 {redact_error(e)}, 使用兼容模式上传")
        await sender.upload_document()
        await sender.force_document(media_input(all_media[0].media), caption=caption, reply_markup=reply_markup)
        return None

    return media_list


async def send_music(
    sender: MessageSender,
    media_ref: AnyMediaRef,
    processed: ProcessedMedia,
    caption: str,
    *,
    title: str,
    reply_markup: Ikm | None = None,
) -> list[CacheMedia] | None:
    """发送音乐文件, 返回 CacheMedia 列表。上传失败时降级为 document。"""
    file_path = (processed.output_paths or [processed.source.path])[0]
    thumb = (
        await fetch_thumb(media_ref.thumb_url, Path(file_path).with_name("_thumb_audio.jpg"))
        if media_ref.thumb_url
        else None
    )

    try:
        sent = await sender.audio(
            file_path,
            caption=caption,
            duration=getattr(processed.source, "duration", 0),
            title=title or None,
            thumb=thumb,
            reply_markup=reply_markup,
        )
    except Exception as e:
        if is_upload_size_limit_error(e):
            raise
        logger.warning(f"上传失败 {redact_error(e)}, 使用兼容模式上传")
        await sender.upload_document()
        await sender.force_document(file_path, caption=caption, reply_markup=reply_markup)
        return None

    if sent and (cm := cache_media_from_message(sent)):
        return [cm]
    return []


def _direct_media_url(parse_result: AnyParseResult) -> str | None:
    direct = getattr(parse_result, "direct_url", None)
    if isinstance(direct, str) and direct:
        return direct
    if getattr(parse_result, "platform", None) is Platform.FACEBOOK:
        return None
    for ref in to_list(parse_result.media):
        url = getattr(ref, "url", None)
        if isinstance(url, str) and url:
            return url
    return None


def _direct_url_expires_at(url: str | None) -> float | None:
    if not url:
        return None
    now = time.time()
    try:
        query = dict(parse_qsl(urlsplit(url).query))
        value = query.get("oe") or query.get("expires") or query.get("expire")
        if value:
            timestamp = int(value, 16) if "oe" in query and value == query.get("oe") else int(value)
            if timestamp <= now:
                return float(timestamp)
            return min(float(timestamp), now + 7 * 24 * 3600)
    except (TypeError, ValueError):
        pass
    return now + 6 * 3600


def _valid_button_url(url: str | None) -> bool:
    if not url or len(url) > 2048 or any(ch.isspace() for ch in url):
        return False
    return url.startswith(("http://", "https://"))


def build_result_markup(raw_url: str, direct_url: str | None) -> Ikm | None:
    buttons: list[Ikb] = []
    if direct_url and _valid_button_url(direct_url):
        buttons.append(Ikb("Tải chất lượng cao nhất", url=direct_url))
    if _valid_button_url(raw_url):
        buttons.append(Ikb("URL gốc", url=raw_url))
    return Ikm([buttons]) if buttons else None


def build_gif_button(media_refs: Sequence[AnyMediaRef | None]) -> Ikm:
    buttons = []
    n = 5
    for i, v in enumerate(media_refs):
        if isinstance(v, AniRef):
            buttons.append(Ikb(f"{i + 1}", url=v.url))
    ikbs = [list(i) for i in batched(buttons, n)]
    return Ikm(ikbs)


async def send_multi(
    sender: MessageSender,
    photos_videos: list[InputMediaPhoto | InputMediaVideo],
    animations: list[InputMediaAnimation],
    caption: str,
    media_refs: Sequence[AnyMediaRef],
    *,
    _t: PreLocaleSelector,
    reply_markup: Ikm | None = None,
) -> list[CacheMedia] | None:
    """发送多个媒体（动图逐条、图片视频分批），返回 CacheMedia 列表。"""
    media_list: list[CacheMedia] = []
    not_cache = False
    if len([i for i in media_refs if isinstance(i, AniRef)]) > GIF_ONLY_SKIP_DOWNLOAD_COUNT_THRESHOLD:
        not_cache = True
        await sender.text(
            format_label(_t("GIF 过多跳过上传, 请自行下载")),
            reply_markup=build_gif_button(media_refs),
        )
    else:
        for ani_idx, ani in enumerate(animations):
            is_last = ani_idx == len(animations) - 1 and not photos_videos
            caption_ = caption if is_last else ""
            markup_ = reply_markup if is_last else None
            try:
                sent = await sender.animation(media_input(ani.media), caption=caption_, reply_markup=markup_)
            except Exception as e:
                logger.warning(f"上传失败 {redact_error(e)}, 使用兼容模式上传")
                not_cache = True
                await sender.upload_document()
                await sender.force_document(media_input(ani.media), caption=caption_, reply_markup=markup_)
            else:
                if sent and sent.document:
                    media_list.append(CacheMedia(type=CacheMediaType.DOCUMENT, file_id=sent.document.file_id))
                elif sent and sent.animation:
                    media_list.append(CacheMedia(type=CacheMediaType.ANIMATION, file_id=sent.animation.file_id))

    pv_batches = list(batched(photos_videos, 10))
    sent_count = 0
    caption_attached = not caption.strip()
    try:
        for batch_idx, batch in enumerate(pv_batches):
            batch_list = list(batch)
            if batch_idx == len(pv_batches) - 1:
                caption_attached = _attach_media_group_caption(batch_list, caption, is_document_group=False)

            sent_msgs = await sender.media_group(batch_list)
            sent_count += len(batch)
            for m in sent_msgs:
                if cm := cache_media_from_message(m):
                    media_list.append(cm)
    except Exception as e:
        logger.warning(f"上传失败 {redact_error(e)}, 使用兼容模式上传")
        not_cache = True
        remaining = photos_videos[sent_count:]
        input_documents: list[InputMediaDocument] = [
            InputMediaDocument(media=media_input(item.media)) for item in remaining
        ]
        doc_batches = list(batched(input_documents, 10))
        for doc_idx, document_batch in enumerate(doc_batches):
            doc_list = list(document_batch)
            if doc_idx == len(doc_batches) - 1:
                caption_attached = _attach_media_group_caption(doc_list, caption, is_document_group=True)

            await sender.upload_document()
            await sender.media_group(doc_list)

    if pv_batches and not caption_attached and caption.strip():
        await sender.text_no_preview(caption)

    return None if not_cache else media_list


async def send_cached_single(
    sender: MessageSender,
    m: CacheMedia,
    caption: str,
    *,
    video_cover: bool,
    reply_markup: Ikm | None = None,
) -> None:
    """从缓存发送单个媒体。"""
    match m.type:
        case CacheMediaType.PHOTO:
            await sender.upload_photo()
            await sender.photo(m.file_id, caption=caption, reply_markup=reply_markup)
        case CacheMediaType.VIDEO:
            await sender.upload_video()
            await sender.streaming_video(
                m.file_id,
                caption=caption,
                video_cover=m.cover_file_id if video_cover else None,
                reply_markup=reply_markup,
            )
        case CacheMediaType.ANIMATION:
            await sender.upload_photo()
            await sender.animation(m.file_id, caption=caption, reply_markup=reply_markup)
        case CacheMediaType.AUDIO:
            await sender.upload_audio()
            await sender.audio(m.file_id, caption=caption, reply_markup=reply_markup)
        case CacheMediaType.DOCUMENT:
            await sender.upload_document()
            await sender.force_document(m.file_id, caption=caption, reply_markup=reply_markup)


async def send_cached_multi(
    sender: MessageSender,
    media: list[CacheMedia],
    caption: str,
    *,
    video_cover: bool,
    reply_markup: Ikm | None = None,
) -> None:
    """从缓存发送多个媒体。"""
    animations = [m for m in media if m.type == CacheMediaType.ANIMATION]
    audios = [m for m in media if m.type == CacheMediaType.AUDIO]
    others = [m for m in media if m.type not in (CacheMediaType.ANIMATION, CacheMediaType.AUDIO)]

    for ani_idx, ani in enumerate(animations):
        await sender.upload_photo()
        is_last = ani_idx == len(animations) - 1 and not audios and not others
        await sender.animation(
            ani.file_id,
            caption=caption if is_last else "",
            reply_markup=reply_markup if is_last else None,
        )

    for audio_idx, aud in enumerate(audios):
        await sender.upload_audio()
        is_last = audio_idx == len(audios) - 1 and not others
        await sender.audio(
            aud.file_id,
            caption=caption if is_last else "",
            reply_markup=reply_markup if is_last else None,
        )

    media_group = build_cached_media_group(others, video_cover=video_cover)
    batches = list(batched(media_group, 10))
    caption_attached = not caption.strip()
    for batch_idx, batch in enumerate(batches):
        batch_list = list(batch)
        if batch_idx == len(batches) - 1:
            is_doc_group = all(isinstance(item, InputMediaDocument) for item in batch_list)
            caption_attached = _attach_media_group_caption(
                batch_list, caption, is_document_group=is_doc_group
            )

        await sender.upload_photo()
        await sender.media_group(batch_list)
    if batches and not caption_attached and caption.strip():
        await sender.text_no_preview(caption)
