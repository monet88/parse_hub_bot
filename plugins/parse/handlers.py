import asyncio
import dataclasses
import re
import time
from collections.abc import Awaitable
from pathlib import Path

from parsehub.types import AniRef, LivePhotoFile, MusicFile, RichTextParseResult, VideoFile
from pyrogram import Client, enums, filters
from pyrogram.errors import (
    DocumentInvalid,
    FileIdInvalid,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    Forbidden,
    MediaEmpty,
    MediaFileInvalid,
    MediaInvalid,
    PhotoFileMissing,
    PhotoInvalid,
    VideoFileInvalid,
)
from pyrogram.types import InputRichMessage, Message

from core import bs
from core.access import is_parse_allowed
from db import get_session
from i18n import t_
from log import logger
from plugins.context import get_config_target
from plugins.filters import (
    allow_channel_auto_forward_parse_filter,
    forwarded_from_bot_filter,
    platform_filter,
    via_me_filter,
)
from plugins.helpers import build_caption, create_richtext_telegraph, format_label
from plugins.parse.context import GIF_ONLY_SKIP_DOWNLOAD_COUNT_THRESHOLD, ParseOptions, ParseRequest
from plugins.parse.reporters import MessageStatusReporter, disable_progress_on_report_forbidden
from plugins.parse.rich import build_rich_media_blocks, is_rich_media_result, rich_caption_blocks
from plugins.parse.sender import (
    MessageSender,
    _direct_media_url,
    build_gif_button,
    build_result_markup,
    send_cached,
    send_media,
    send_raw,
    send_rich_media,
    send_zip,
)
from repo.settings import ParseMode
from services import (
    CacheEntry,
    CacheParseResult,
    ParsePipeline,
    ParseService,
    SettingsService,
    UserService,
    cache_scope_key,
)
from services.cache import parse_cache, persistent_cache
from services.instagram_url import is_instagram_story_url, is_instagram_user_bucket_url
from services.media import ProcessedMedia
from services.shopee_video import is_shopee_url
from utils.helpers import is_private_chat_type, to_list, with_request_id
from utils.rate_limit import ParseRateLimitExceeded, parse_rate_limit
from utils.redaction import redact_error

logger = logger.bind(name="Parse")

_bg: set[asyncio.Task[None]] = set()
_CACHE_INVALID_ERRORS = (
    DocumentInvalid,
    FileIdInvalid,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    MediaEmpty,
    MediaFileInvalid,
    MediaInvalid,
    PhotoFileMissing,
    PhotoInvalid,
    VideoFileInvalid,
)


def _on_done(task: asyncio.Task[None]) -> None:
    _bg.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error(f"后台解析任务异常: {redact_error(exc)}")


def spawn(coro: Awaitable[None]) -> None:
    task = asyncio.ensure_future(coro)
    _bg.add(task)
    task.add_done_callback(_on_done)


async def cancel_background_tasks() -> None:
    tasks = list(_bg)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@Client.on_message(
    filters.command(["jx", "jxjx", "raw", "zip"])
    | (
        (filters.text | filters.caption)
        & ~via_me_filter
        & platform_filter(True)
        & ~forwarded_from_bot_filter
        & allow_channel_auto_forward_parse_filter
    )
)
async def parse(cli: Client, msg: Message) -> None:
    if not msg.from_user or not is_parse_allowed(msg.from_user.id):
        return
    bypass_cache = False
    lang = None
    mode = ParseMode.PREVIEW

    async with get_session() as session:
        if msg.from_user:
            lang = await UserService(session).get_lang(msg.from_user.id)
        config = await SettingsService(session).get_config(get_config_target(msg))
        mode = config.default_mode

    _t = t_[lang]

    if msg.command:
        match msg.command[0]:
            case "raw":
                mode = ParseMode.RAW
            case "jx":
                mode = ParseMode.PREVIEW
            case "jxjx":
                mode = ParseMode.PREVIEW
                bypass_cache = True
            case "zip":
                mode = ParseMode.ZIP

        text = " ".join(msg.command[1:]) if msg.command[1:] else ""
        if not text and msg.reply_to_message:
            text = msg.reply_to_message.text or msg.reply_to_message.caption or ""
        if not text:
            await MessageSender(cli, msg, config).text(format_label(_t("请加上链接或回复一条消息")))
            return
    else:
        text = msg.text or msg.caption or ""

    urls = ParseService().extract_candidate_urls(text)

    if not urls:
        if not is_private_chat_type(getattr(getattr(msg, "chat", None), "type", None)) and not msg.command:
            return
        await MessageSender(cli, msg, config).text(format_label(_t("不支持的平台")))
        return

    custom_content = ""
    if len(urls) == 1 and config.custom_content and msg.text:
        raw_text = msg.text
        if msg.entities:
            raw_text = cli.parser.unparse(msg.text, msg.entities, is_html=True)  # type: ignore[assignment]
        items: list[str] = [m.group(2) for m in re.finditer(r"^(={2})(.*?)\1", raw_text, flags=re.S | re.M)]
        custom_content = items[0].strip() if items else ""

    reqs = [
        ParseRequest(
            cli=cli,
            msg=msg,
            url=url,
            mode=mode,
            config=config,
            t_=_t,
            bypass_cache=bypass_cache,
            delete_share_url_msg=False,
            custom_content=custom_content,
        )
        for url in urls
    ]
    spawn(_handle_parse_batch(reqs, msg, delete_on_success=config.auto_delete_url))


async def _delete_share_msg(msg: Message) -> None:
    chat_id = msg.chat.id if msg.chat else None
    logger.debug(f"自动删除分享链接消息: chat_id={chat_id}, msg_id: {msg.id}")
    try:
        await msg.delete()
    except Exception as e:
        logger.warning(f"删除分享链接消息失败: chat_id={chat_id}, msg_id: {msg.id}, error: {redact_error(e)}")


async def _handle_parse_batch(reqs: list[ParseRequest], msg: Message, *, delete_on_success: bool) -> None:
    shared_reporter: MessageStatusReporter | None = None
    if reqs and isinstance(reqs[0], ParseRequest):
        first = reqs[0]
        shared_reporter = MessageStatusReporter(
            first.cli,
            first.msg,
            t=first.t_,
            config=first.config,
            on_forbidden=disable_progress_on_report_forbidden,
        )
        await shared_reporter.start_ack()
        reqs = [dataclasses.replace(req, reporter=shared_reporter) for req in reqs]

    try:
        results = await asyncio.gather(*(_handle_parse_request(req) for req in reqs), return_exceptions=True)
    finally:
        if shared_reporter is not None:
            await shared_reporter.dismiss()

    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            logger.error(f"后台解析任务异常: {redact_error(result)}")
    if delete_on_success and results and all(result is True for result in results):
        await _delete_share_msg(msg)


@with_request_id
async def _handle_parse_request(req: ParseRequest) -> bool:
    try:
        r = await handle_parse(req)
    except ParseRateLimitExceeded as e:
        if e.should_notify:
            logger.warning(f"速率限制 {e.retry_after:.1f}s, chat_id={req.chat_id}, msg_id={req.msg.id}")
            text = format_label(req.t_(f"解析过于频繁, 请在 {e.retry_after:.1f}s 后重试"))
            if bs.demo_mode:
                text += req.t_(
                    "\n\n>**为保障所有用户的使用体验, 当前已启用速率限制**\n\n"
                    ">本项目为开源项目, 如有高频或批量解析需求, 建议自行部署实例, "
                    "以免触发 Telegram API 全局速率限制\n\n"
                    "**开源地址: [GitHub](https://github.com/monet88/parse_hub_bot)**"
                )
            await MessageSender(req.cli, req.msg, req.config).delete_after(e.retry_after).text_no_preview(text)
        return False
    else:
        if not r:
            return False
        if req.delete_share_url_msg:
            await _delete_share_msg(req.msg)
        return True


def _get_parse_user_id(req: ParseRequest) -> int | None:
    return req.chat_id


@parse_rate_limit(_get_parse_user_id)
async def handle_parse(req: ParseRequest) -> bool:
    from_user = getattr(req.msg, "from_user", None)
    if from_user is None or not is_parse_allowed(from_user.id):
        return False
    options = ParseOptions.from_mode(req.mode, bypass_cache=req.bypass_cache)
    logger.info(f"收到解析请求: url={req.url}, chat_id={req.chat_id}, msg_id={req.msg.id}, mode={req.mode}")
    if req.bypass_cache:
        logger.debug("bypass_cache=True 绕过缓存")

    svc = ParseService()
    owns_reporter = req.reporter is None
    if req.reporter is not None:
        reporter = req.reporter.derive(is_facebook=svc.is_facebook(req.url) or is_shopee_url(req.url), raw_url=req.url)
    else:
        reporter = MessageStatusReporter(
            req.cli,
            req.msg,
            t=req.t_,
            config=req.config,
            on_forbidden=disable_progress_on_report_forbidden,
            is_facebook=svc.is_facebook(req.url) or is_shopee_url(req.url),
            raw_url=req.url,
        )
        await reporter.start_ack()

    sender = MessageSender(req.cli, req.msg, req.config)
    try:
        t_start = time.perf_counter()
        try:
            raw_url = await svc.get_raw_url(req.url)
        except Exception as e:
            await reporter.report_error(req.t_("获取原始链接"), e, raw_url=req.url)
            return False
        resolve_s = time.perf_counter() - t_start
        reporter.set_raw_url(raw_url)
        if svc.is_facebook(raw_url) or is_shopee_url(raw_url):
            reporter.set_is_facebook(True)
        parse_input = (
            raw_url
            if (svc.is_facebook(raw_url) or is_instagram_story_url(raw_url) or is_shopee_url(raw_url))
            else req.url
        )
        scope_key = cache_scope_key(from_user.id, raw_url)
        return await _execute_parse(
            req,
            options=options,
            reporter=reporter,
            sender=sender,
            raw_url=raw_url,
            parse_input=parse_input,
            scope_key=scope_key,
            resolve_s=resolve_s,
        )
    finally:
        if owns_reporter:
            await reporter.dismiss()


async def _try_send_cached(
    sender: MessageSender,
    req: ParseRequest,
    raw_url: str,
    scope_key: str,
    reporter: MessageStatusReporter,
) -> bool | None:
    """Return True on cache hit sent, False on permission failure, None on miss/evicted broken cache."""
    if not (cached := await persistent_cache.get(scope_key)):
        return None
    logger.debug("file_id 缓存命中, 直接发送")
    await reporter.dismiss()
    try:
        await send_cached(sender, cached, raw_url, custom_content=req.custom_content, _t=req.t_)
    except Forbidden as e:
        logger.error(f"从缓存发送失败, Bot 无权限: {redact_error(e)}")
        return False
    except _CACHE_INVALID_ERRORS as e:
        logger.warning(f"从缓存发送失败, 清除失效缓存并重新解析: {redact_error(e)}")
        await persistent_cache.remove(scope_key)
        return None
    except Exception as e:
        logger.error(f"从缓存发送失败: {redact_error(e)}")
        return False
    return True


def _choose_upload_action(processed_list: list[ProcessedMedia]) -> enums.ChatAction:
    if len(processed_list) == 1 and isinstance(processed_list[0].source, MusicFile):
        return enums.ChatAction.UPLOAD_AUDIO
    if any(isinstance(item.source, (VideoFile, LivePhotoFile)) for item in processed_list):
        return enums.ChatAction.UPLOAD_VIDEO
    return enums.ChatAction.UPLOAD_PHOTO


async def _execute_parse(
    req: ParseRequest,
    *,
    options: ParseOptions,
    reporter: MessageStatusReporter,
    sender: MessageSender,
    raw_url: str,
    parse_input: str,
    scope_key: str,
    resolve_s: float = 0.0,
    allow_waiter_retry: bool = True,
) -> bool:
    allow_persistent_cache = not is_instagram_user_bucket_url(raw_url)
    if allow_persistent_cache and options.use_caching and not req.bypass_cache:
        cached_status = await _try_send_cached(sender, req, raw_url, scope_key, reporter)
        if cached_status is not None:
            return cached_status

    cached_parse_result = None if req.bypass_cache else await parse_cache.get(scope_key)
    with ParsePipeline(
        parse_input,
        raw_url,
        reporter,
        parse_result=cached_parse_result,
        singleflight=options.singleflight,
        inflight_key=scope_key,
        skip_media_processing=options.skip_media_processing,
        gif_only_skip_download_count_threshold=options.gif_only_skip_download_count_threshold,
        save_metadata=options.save_metadata,
        t=req.t_,
    ) as pipeline:
        if (result := await pipeline.run()) is None:
            if pipeline.waited:
                logger.debug("Singleflight 等待完成, 重新检查缓存")
                if allow_persistent_cache and options.use_caching and not req.bypass_cache:
                    cached_status = await _try_send_cached(sender, req, raw_url, scope_key, reporter)
                    if cached_status is not None:
                        return cached_status
                if allow_waiter_retry:
                    return await _execute_parse(
                        req,
                        options=options,
                        reporter=reporter,
                        sender=sender,
                        raw_url=raw_url,
                        parse_input=parse_input,
                        scope_key=scope_key,
                        resolve_s=resolve_s,
                        allow_waiter_retry=False,
                    )
            else:
                logger.debug("Pipeline 返回 None, 跳过后续处理")
            return False

        parse_result = result.parse_result
        await parse_cache.set(scope_key, parse_result)

        if isinstance(parse_result, RichTextParseResult):
            # 富文本发送
            if req.config.rich_mode:
                await reporter.dismiss()
                await sender.typing()
                caption = build_caption(parse_result, config=req.config, custom_content=req.custom_content, rich=True)
                if req.chat_id:
                    await sender.rich_message(
                        rich_message=InputRichMessage(markdown=caption),
                    )
                    if allow_persistent_cache:
                        await persistent_cache.set(
                            scope_key,
                            raw_url,
                            CacheEntry(
                                parse_result=CacheParseResult(
                                    title=parse_result.title, content=parse_result.markdown_content
                                ),
                                rich=True,
                            ),
                        )
                    await reporter.dismiss()
                    return True

            # Telegraph 发送
            logger.debug(f"富文本类型, 创建 Telegraph 页面: title={parse_result.title}")
            try:
                ph_url = await create_richtext_telegraph(req.cli, parse_result)
            except Exception as e:
                logger.error(redact_error(e))
                await reporter.report_error(req.t_("创建 Telegraph 页面"), e, raw_url=raw_url)
                return False
            await reporter.dismiss()
            await sender.typing()
            logger.debug(f"Telegraph 页面创建完成: {ph_url}")
            caption = build_caption(
                parse_result,
                ph_url,
                config=req.config,
                custom_content=req.custom_content,
            )
            await sender.text_with_preview_above(caption)
            if allow_persistent_cache:
                await persistent_cache.set(
                    scope_key,
                    raw_url,
                    CacheEntry(
                        parse_result=CacheParseResult(title=parse_result.title, content=parse_result.content),
                        telegraph_url=ph_url,
                    ),
                )
            await reporter.dismiss()
            return True

        caption = build_caption(
            parse_result,
            config=req.config,
            custom_content=req.custom_content,
        )
        gif_only = all(isinstance(i, AniRef) for i in to_list(parse_result.media))
        if (
            req.mode == ParseMode.PREVIEW
            and gif_only
            and len(to_list(parse_result.media)) > GIF_ONLY_SKIP_DOWNLOAD_COUNT_THRESHOLD
        ):
            await reporter.dismiss()
            await sender.typing()
            await sender.text_no_preview(caption, reply_markup=build_gif_button(to_list(parse_result.media)))
            return True

        if not result.processed_list:
            logger.debug("无媒体文件, 仅发送文本")
            await reporter.dismiss()
            await sender.typing()
            await sender.text_no_preview(caption)
            cache_entry = CacheEntry(
                parse_result=CacheParseResult(title=parse_result.title, content=parse_result.content)
            )
            if allow_persistent_cache:
                await persistent_cache.set(scope_key, raw_url, cache_entry)
            return True

        if req.mode == ParseMode.RAW:
            return await send_raw(sender, result, reporter, _t=req.t_, custom_content=req.custom_content)
        if req.mode == ParseMode.ZIP:
            return await send_zip(sender, result, reporter, _t=req.t_, custom_content=req.custom_content)

        if req.config.rich_media_mode and is_rich_media_result(parse_result):
            skip_gifs = (
                sum(isinstance(m, AniRef) for m in to_list(parse_result.media)) > GIF_ONLY_SKIP_DOWNLOAD_COUNT_THRESHOLD
            )
            try:
                blocks = await build_rich_media_blocks(result, video_cover=req.config.video_cover, skip_gifs=skip_gifs)
                caption_blocks = rich_caption_blocks(
                    parse_result.title,
                    parse_result.content,
                    raw_url,
                    req.config,
                    custom_content=req.custom_content,
                )
                async with reporter.upload_action(enums.ChatAction.UPLOAD_PHOTO):
                    media_list = await send_rich_media(
                        sender,
                        blocks,
                        caption_blocks,
                        slideshow=req.config.rich_slideshow,
                        _t=req.t_,
                        reply_markup=build_result_markup(raw_url, None),
                    )
            except Exception as e:
                logger.warning(f"富文本媒体发送失败, 退回常规媒体发送: {redact_error(e)}")
            else:
                if skip_gifs:
                    await sender.text(
                        format_label(req.t_("GIF 过多跳过上传, 请自行下载")),
                        reply_markup=build_gif_button(to_list(parse_result.media)),
                    )
                elif media_list is not None and allow_persistent_cache:
                    await persistent_cache.set(
                        scope_key,
                        raw_url,
                        CacheEntry(
                            parse_result=CacheParseResult(title=parse_result.title, content=parse_result.content),
                            media=media_list,
                            rich_media=True,
                        ),
                    )
                await reporter.dismiss()
                return True

        logger.debug(f"开始上传媒体: media_count={len(result.processed_list)}")
        total_bytes = 0
        for item in result.processed_list:
            for fp in item.output_paths or [item.source.path]:
                try:
                    total_bytes += Path(fp).stat().st_size
                except OSError:
                    pass
        t_upload = time.perf_counter()
        upload_action = _choose_upload_action(result.processed_list)
        try:
            async with reporter.upload_action(upload_action):
                media_cache_entry = await send_media(sender, parse_result, result.processed_list, caption, _t=req.t_)
            upload_s = time.perf_counter() - t_upload
            if media_cache_entry and allow_persistent_cache:
                await persistent_cache.set(scope_key, raw_url, media_cache_entry)
            total_s = resolve_s + result.parse_s + result.download_s + result.process_s + upload_s
            logger.info(
                f"解析完成: platform={getattr(parse_result.platform, 'id', '?')}, "
                f"size={total_bytes / (1024 * 1024):.2f}MiB, "
                f"resolve={resolve_s:.2f}s, parse={result.parse_s:.2f}s, "
                f"download={result.download_s:.2f}s, process={result.process_s:.2f}s, "
                f"upload={upload_s:.2f}s, total={total_s:.2f}s"
            )
            return True
        except Exception as e:
            logger.error(f"上传失败, 以上为错误信息: {redact_error(e)}")
            direct_url = _direct_media_url(parse_result)
            if not await reporter.report_upload_fallback(raw_url=raw_url, direct_url=direct_url):
                await reporter.report_error(req.t_("上传"), e, raw_url=raw_url)
            return False
