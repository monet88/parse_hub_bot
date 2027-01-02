import copy

from easy_ai18n import PreLocaleSelector
from parsehub import AnyParseResult
from parsehub.types import RichTextParseResult
from pyrogram import Client, enums, raw
from pyrogram.parser.utils import add_surrogates, remove_surrogates
from pyrogram.types import (
    InlineQueryResult,
    InlineQueryResultArticle,
    InputRichBlock,
    InputRichMessageContent,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
)

from core.access import is_parse_allowed
from db import get_session
from i18n import t_
from log import logger
from plugins.helpers import build_caption, build_caption_by_str, format_label
from plugins.parse.inline import (
    build_cached_inline_results,
    build_inline_results,
)
from plugins.parse.rich import (
    RICH_MEDIA_LIMIT,
    build_rich_media_blocks,
    cached_rich_media_blocks,
    rich_caption_blocks,
    rich_media_messages,
)
from repo.settings import SettingsConfig
from services import ParseService, SettingsService, UserService, cache_scope_key
from services.cache import CacheEntry, parse_cache, persistent_cache
from services.instagram_url import is_instagram_story_url, is_instagram_user_bucket_url
from services.pipeline import ParsePipeline, PipelineResult, StatusReporter
from services.shopee_video import is_shopee_url
from utils.helpers import to_list, with_request_id
from utils.redaction import redact_error

logger = logger.bind(name="GuestParse")


class _GuestReporter(StatusReporter):
    """guest 没有可编辑的状态消息, 只记日志"""

    async def report(self, text: str) -> None:
        logger.debug(text)

    async def report_error(self, stage: str, error: Exception) -> None:
        logger.warning(f"guest 流水线[{stage}]失败: {redact_error(error)}")

    async def dismiss(self) -> None:
        pass


def _looks_like_shopee(svc: ParseService, text: str | None) -> bool:
    fn = getattr(svc, "looks_like_shopee", None)
    return bool(fn(text)) if callable(fn) else False


@Client.on_guest_message()
@with_request_id
async def call_guest_parse(cli: Client, message: Message) -> None:
    """游客模式解析: bot 不在群时被 @ 召唤, 用 setBotGuestChatResult 直接回一条消息

    注意: query_id 单次有效, 媒体先上传再提交结果; 提交后不可重试。
    不做 platform_filter: 回复别人链接消息时只 @bot 的用法里, 链接在被回复消息里。
    """
    sender = message.from_user
    if sender is None or not is_parse_allowed(sender.id):
        return
    if not message.guest_query_id:
        return
    from_user = sender.id
    async with get_session() as session:
        lang = await UserService(session).get_lang(from_user)
        config = await SettingsService(session).get_config_by_user(from_user)
        _t = t_[lang]

    responder = _GuestResponder(cli, message.guest_query_id)
    svc = ParseService()
    query = _resolve_query(cli, message)
    if query is not None:
        message_is_facebook = svc.looks_like_facebook(query) or _looks_like_shopee(svc, query)
    else:
        own_text = _message_text(message)
        reply_text = _message_text(getattr(message, "reply_to_message", None))
        message_is_facebook = (
            svc.looks_like_facebook(own_text)
            or svc.looks_like_facebook(reply_text)
            or _looks_like_shopee(svc, own_text)
            or _looks_like_shopee(svc, reply_text)
        )
    logger.info(f"收到游客解析请求: query={query}, from_user={from_user}")
    if query is None:
        if message_is_facebook:
            return
        if _mentions_me(cli, message):
            text = (
                _t("不支持的平台")
                if _has_link(message) or _has_link(message.reply_to_message)
                else _t("请加上链接或回复一条消息")
            )
            await responder.answer(_text_result(text))
        else:
            logger.debug("guest 查询无有效链接且未 @")
        return

    try:
        await _guest_parse(cli, responder, query, lang, config, _t, from_user)
    except Exception as e:
        logger.error(f"guest 解析失败: {redact_error(e)}")
        if message_is_facebook:
            return
        if not responder.answered and not config.hide_error:
            await responder.answer(_error_result(_t, e))


class _GuestResponder:
    """query_id 单次有效(失败也消耗): 整个请求只允许一次 SetBotGuestChatResult"""

    def __init__(self, cli: Client, guest_query_id: str) -> None:
        self._cli = cli
        self._query_id = guest_query_id
        self.answered = False

    async def answer(
        self,
        result: InlineQueryResult,
        *,
        fallback: InlineQueryResult | None = None,
    ) -> None:
        if self.answered:
            logger.warning("guest: 已回复过, 忽略重复回复")
            return
        self.answered = True
        try:
            written = await result.write(self._cli)
        except Exception as e:
            if fallback is None:
                logger.warning(f"guest 结果构建失败({type(e).__name__}): {redact_error(e)}")
                return
            logger.warning(f"guest 上传失败, 退回文本({type(e).__name__}): {redact_error(e)}")
            try:
                written = await fallback.write(self._cli)
            except Exception as e2:
                logger.warning(f"guest 文本兜底构建失败({type(e2).__name__}): {redact_error(e2)}")
                return
        try:
            r = await self._cli.invoke(
                raw.functions.messages.SetBotGuestChatResult(query_id=int(self._query_id), result=written)
            )
            logger.debug(f"guest 回复成功: {r}")
        except Exception as e:
            logger.warning(f"guest 回复失败({type(e).__name__}): {redact_error(e)}")


def _mentions_me(cli: Client, message: Message) -> bool:
    username = cli.me.username if cli.me else None
    if not username:
        return False
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    s = add_surrogates(text)
    return any(
        e.type == enums.MessageEntityType.MENTION
        and remove_surrogates(s[e.offset : e.offset + e.length]).lower() == f"@{username}".lower()
        for e in entities
    )


def _has_link(message: Message | None) -> bool:
    if message is None:
        return False
    entities = message.entities or message.caption_entities or []
    return any(e.type in (enums.MessageEntityType.URL, enums.MessageEntityType.TEXT_LINK) for e in entities)


def _message_text(message: Message | None) -> str:
    return (message.text or message.caption or "") if message else ""


def _resolve_query(cli: Client, message: Message) -> str | None:
    query = message.text or message.caption or ""
    if ParseService().classify(query) is not None:
        return query
    if _mentions_me(cli, message):
        reply = message.reply_to_message
        query = (reply.text or reply.caption or "") if reply else ""
        if ParseService().classify(query) is not None:
            return query
    return None


def _first_result(results: list[InlineQueryResult], config: SettingsConfig) -> InlineQueryResult | None:
    """跳过原始链接占位, 取第一个媒体/文本结果"""
    if config.enable_inline_raw_url and results:
        results = results[1:]
    return results[0] if results else None


async def _guest_parse(
    cli: Client,
    responder: _GuestResponder,
    query: str,
    lang: str,
    config: SettingsConfig,
    _t: PreLocaleSelector,
    user_id: int,
) -> None:
    svc = ParseService()
    raw_url = await svc.get_raw_url(query)
    parse_input = (
        raw_url if (svc.is_facebook(raw_url) or is_instagram_story_url(raw_url) or is_shopee_url(raw_url)) else query
    )
    scope_key = cache_scope_key(user_id, raw_url)

    if not is_instagram_user_bucket_url(raw_url) and (cached := await persistent_cache.get(scope_key)):
        logger.debug("guest: 缓存命中")
        if cached.media:
            caption = build_caption_by_str(
                cached.parse_result.title,
                cached.parse_result.content,
                raw_url,
                cached.telegraph_url,
                hide_source=config.hide_source,
                hide_title=config.hide_title,
                hide_desc=config.hide_desc,
            )
            await responder.answer(
                _cached_rich_result(cached, raw_url, config, _t),
                fallback=_text_result(caption),
            )
        else:
            result = _first_result(build_cached_inline_results(cached, raw_url, lang, config), config)
            if result is None:
                logger.warning(f"guest: 无可回复结果, query={query}")
            else:
                await responder.answer(result)
        return

    parse_result = await parse_cache.get(scope_key)
    if parse_result is None:
        parse_result = await svc.parse(parse_input)
        await parse_cache.set(scope_key, parse_result)

    if isinstance(parse_result, RichTextParseResult) or not to_list(parse_result.media):
        result = _first_result(await build_inline_results(parse_result, cli, lang, config), config)
        if result is None:
            logger.warning(f"guest: 无可回复结果, query={query}")
        else:
            await responder.answer(result)
        return

    fallback = _text_result(build_caption(parse_result, config=config))
    with ParsePipeline(
        parse_input,
        raw_url,
        _GuestReporter(),
        parse_result=_limit_media(parse_result),
        singleflight=False,
        t=_t,
    ) as pipeline:
        pr = await pipeline.run()
        if pr is not None and pr.processed_list:
            await responder.answer(await _to_guest_rich(pr, config, _t), fallback=fallback)
        else:
            await responder.answer(fallback)


def _limit_media(parse_result: AnyParseResult) -> AnyParseResult:
    media = to_list(parse_result.media)
    if len(media) <= RICH_MEDIA_LIMIT:
        return parse_result
    limited = copy.copy(parse_result)
    limited.media = media[:RICH_MEDIA_LIMIT]
    return limited


def _guest_article(
    media_blocks: list[InputRichBlock],
    title: str | None,
    content: str | None,
    raw_url: str,
    config: SettingsConfig,
    _t: PreLocaleSelector | None = None,
) -> InlineQueryResultArticle:
    message = rich_media_messages(
        media_blocks[:RICH_MEDIA_LIMIT],
        rich_caption_blocks(title, content, raw_url, config),
        slideshow=config.rich_slideshow,
        limit=RICH_MEDIA_LIMIT,
        _t=_t,
    )[0]
    return InlineQueryResultArticle(
        title=title or "-",
        description=content,
        input_message_content=InputRichMessageContent(message),
    )


async def _to_guest_rich(
    pr: PipelineResult, config: SettingsConfig, _t: PreLocaleSelector | None = None
) -> InlineQueryResultArticle:
    """下载完成 → 本地文件富文本消息: 媒体块在上(幻灯片), caption 块在下"""
    return _guest_article(
        await build_rich_media_blocks(pr, video_cover=config.video_cover),
        pr.parse_result.title,
        pr.parse_result.content,
        pr.parse_result.raw_url,
        config,
        _t,
    )


def _cached_rich_result(
    entry: CacheEntry, raw_url: str, config: SettingsConfig, _t: PreLocaleSelector | None = None
) -> InlineQueryResultArticle:
    return _guest_article(
        cached_rich_media_blocks(entry.media or []),
        entry.parse_result.title,
        entry.parse_result.content,
        raw_url,
        config,
        _t,
    )


def _text_result(caption: str) -> InlineQueryResult:
    """下载失败/无链接时的保底: 纯文本消息"""
    return InlineQueryResultArticle(
        title="-",
        input_message_content=InputTextMessageContent(
            caption,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        ),
    )


def _error_result(_t: PreLocaleSelector, error: Exception) -> InlineQueryResult:
    stage = _t("解析")
    t = format_label(_t(f"{stage}错误:"))
    text = _t(f"{t} \n```\n{redact_error(error)}```")
    return _text_result(text)
