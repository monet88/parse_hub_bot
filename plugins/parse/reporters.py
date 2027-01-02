import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from easy_ai18n import PreLocaleSelector
from pyrogram import Client
from pyrogram.enums import ChatAction, ChatType
from pyrogram.errors import FloodWait, Forbidden, RPCError, SlowmodeWait
from pyrogram.types import LinkPreviewOptions, Message

from db import get_session
from log import logger
from plugins.context import get_config_target
from plugins.helpers import format_label
from plugins.parse.sender import MessageSender, _valid_button_url, build_result_markup
from repo.settings import SettingsConfig
from services import ParseService, SettingsService, StatusReporter
from services.instagram_story import StoryItemLimitError
from utils.helpers import is_private_chat_type, track_task
from utils.redaction import redact_error

logger = logger.bind(name="ParseReporter")

STATUS_ACK_DELAY_SECONDS = 0.4
CHAT_ACTION_REFRESH_SECONDS = 4.0


def _is_channel_chat(msg: Message) -> bool:
    return getattr(getattr(msg, "chat", None), "type", None) == ChatType.CHANNEL


async def _safe_delete_message(msg: Message) -> None:
    try:
        await msg.delete()
    except (FloodWait, SlowmodeWait, TimeoutError):
        pass
    except RPCError as e:
        logger.debug(f"删除状态消息失败: {redact_error(e)}")


@dataclass
class _SharedStatusState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    msg: Message | None = None
    ack_task: asyncio.Task[None] | None = None
    ack_cancelled: bool = False
    upload_active_count: int = 0


async def disable_progress_on_report_forbidden(msg: Message, config: SettingsConfig) -> None:
    """状态消息无权限时自动关闭解析进度。"""
    config.noprogress = True
    target = get_config_target(msg, include_member=False)
    async with get_session() as session:
        await SettingsService(session).patch_config(target=target, noprogress=True)
    logger.warning(f"已自动关闭解析进度: {target}")


class MessageStatusReporter(StatusReporter):
    """基于 Telegram Message 的状态报告器"""

    def __init__(
        self,
        cli: Client,
        user_msg: Message,
        *,
        t: PreLocaleSelector,
        config: SettingsConfig,
        on_forbidden: Callable[[Message, SettingsConfig], Awaitable[None]] | None = None,
        is_facebook: bool | None = None,
        raw_url: str | None = None,
        ack_delay: float | None = None,
        chat_action_interval: float | None = None,
        _state: _SharedStatusState | None = None,
    ):
        self._cli = cli
        self._user_msg = user_msg
        self._t = t
        self._config = config
        self._on_forbidden = on_forbidden
        self._is_facebook = is_facebook
        self._raw_url = raw_url
        self._ack_delay = STATUS_ACK_DELAY_SECONDS if ack_delay is None else ack_delay
        self._chat_action_interval = (
            CHAT_ACTION_REFRESH_SECONDS if chat_action_interval is None else chat_action_interval
        )
        self._state = _state or _SharedStatusState()

    @property
    def _msg(self) -> Message | None:
        return self._state.msg

    @_msg.setter
    def _msg(self, value: Message | None) -> None:
        self._state.msg = value

    def derive(
        self,
        *,
        is_facebook: bool | None = None,
        raw_url: str | None = None,
    ) -> "MessageStatusReporter":
        """Create a child reporter sharing the same status message and ack timer."""
        return MessageStatusReporter(
            self._cli,
            self._user_msg,
            t=self._t,
            config=self._config,
            on_forbidden=self._on_forbidden,
            is_facebook=self._is_facebook if is_facebook is None else is_facebook,
            raw_url=self._raw_url if raw_url is None else raw_url,
            ack_delay=self._ack_delay,
            chat_action_interval=self._chat_action_interval,
            _state=self._state,
        )

    def set_raw_url(self, raw_url: str | None) -> None:
        self._raw_url = raw_url

    def set_is_facebook(self, is_facebook: bool) -> None:
        self._is_facebook = is_facebook

    def _is_passive_group_facebook(self) -> bool:
        msg = self._user_msg
        chat_type = getattr(getattr(msg, "chat", None), "type", None)
        if is_private_chat_type(chat_type) or getattr(msg, "command", None):
            return False
        if self._is_facebook is not None:
            return self._is_facebook
        text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
        svc = ParseService()
        return svc.looks_like_facebook(text) or svc.looks_like_shopee(text)

    async def _send_chat_action(self, action: ChatAction) -> None:
        if _is_channel_chat(self._user_msg):
            return
        reply_action = getattr(self._user_msg, "reply_chat_action", None)
        if not callable(reply_action):
            return
        try:
            await reply_action(action)
        except Exception:
            pass

    def _cancel_ack_locked(self) -> None:
        self._state.ack_cancelled = True
        task = self._state.ack_task
        self._state.ack_task = None
        if task is not None and not task.done():
            task.cancel()

    async def start_ack(self) -> None:
        await self._send_chat_action(ChatAction.TYPING)
        if self._config.noprogress:
            return
        async with self._state.lock:
            if self._state.msg is None and self._state.upload_active_count == 0 and self._state.ack_task is None:
                self._state.ack_cancelled = False
                self._state.ack_task = asyncio.create_task(self._delayed_processing())

    async def _delayed_processing(self) -> None:
        try:
            await asyncio.sleep(self._ack_delay)
            async with self._state.lock:
                self._state.ack_task = None
                if (
                    self._state.ack_cancelled
                    or self._state.msg is not None
                    or self._state.upload_active_count > 0
                    or self._config.noprogress
                ):
                    return
                await self._post_processing_locked()
        except asyncio.CancelledError:
            return

    async def _post_processing_locked(self) -> None:
        await self._edit_text(self._t("处 理 中..."))

    async def report(self, text: str) -> None:
        if self._config.noprogress:
            return
        async with self._state.lock:
            self._cancel_ack_locked()
            if self._state.msg is not None or self._state.upload_active_count > 0:
                return
            await self._post_processing_locked()

    @contextlib.asynccontextmanager
    async def upload_action(self, action: ChatAction) -> AsyncIterator[None]:
        async with self._state.lock:
            self._state.upload_active_count += 1
            self._cancel_ack_locked()
            msg = self._state.msg
            self._state.msg = None
        if msg is not None:
            await _safe_delete_message(msg)

        keepalive_task: asyncio.Task[None] | None = None
        if not _is_channel_chat(self._user_msg):
            await self._send_chat_action(action)

            async def _keepalive() -> None:
                try:
                    while True:
                        await asyncio.sleep(self._chat_action_interval)
                        await self._send_chat_action(action)
                except asyncio.CancelledError:
                    return

            keepalive_task = asyncio.create_task(_keepalive())

        try:
            yield
        finally:
            if keepalive_task is not None:
                keepalive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keepalive_task
            async with self._state.lock:
                self._state.upload_active_count = max(0, self._state.upload_active_count - 1)

    async def report_upload_fallback(
        self,
        *,
        raw_url: str | None = None,
        direct_url: str | None = None,
    ) -> bool:
        if not _valid_button_url(direct_url):
            return False
        if self._is_passive_group_facebook() or self._config.hide_error:
            await self.dismiss()
            return True

        source = raw_url or self._raw_url or ""
        markup = build_result_markup(source, direct_url)
        text = self._t("无法通过 Telegram 发送媒体，请点击下方按钮直接下载")
        async with self._state.lock:
            self._cancel_ack_locked()
            await self._edit_text(
                text,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=markup,
            )
            self._state.msg = None
        return True

    async def report_error(self, stage: str, error: Exception, *, raw_url: str | None = None) -> None:
        if self._is_passive_group_facebook() or self._config.hide_error:
            await self.dismiss()
            return

        t = format_label(self._t(f"{stage}错误:"))
        err_text = (
            self._t("Instagram Story 数量超过上限 (最多 30 项)，请发送单条 Story 链接")
            if isinstance(error, StoryItemLimitError)
            else redact_error(error)
        )
        text = f"{t} \n```\n{err_text}```"
        source = raw_url or self._raw_url
        markup = build_result_markup(source, None) if source else None
        edit_kwargs: dict[str, Any] = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
        if markup is not None:
            edit_kwargs["reply_markup"] = markup

        async with self._state.lock:
            self._cancel_ack_locked()
            await self._edit_text(text, **edit_kwargs)
            err_msg = self._state.msg
            self._state.msg = None

        if self._config.keep_error_log or err_msg is None:
            return

        async def fn() -> None:
            await asyncio.sleep(15)
            await _safe_delete_message(err_msg)

        track_task(fn())

    async def dismiss(self) -> None:
        async with self._state.lock:
            self._cancel_ack_locked()
            msg = self._state.msg
            self._state.msg = None
        if msg is not None:
            await _safe_delete_message(msg)

    async def _edit_text(self, text: str, **kwargs: Any) -> None:
        try:
            if self._state.msg is None:
                self._state.msg = await MessageSender(self._cli, self._user_msg, self._config).text(text, **kwargs)
            else:
                if self._state.msg.text != text:
                    await self._state.msg.edit_text(text, **kwargs)
        except (FloodWait, SlowmodeWait, TimeoutError):
            pass
        except Forbidden as e:
            logger.warning(f"状态消息发送失败, Bot 无权限: {redact_error(e)}")
            if self._on_forbidden:
                await self._on_forbidden(self._user_msg, self._config)


class InlineStatusReporter(StatusReporter):
    """基于 inline_message_id 的状态报告器"""

    def __init__(
        self,
        cli: Client,
        inline_message_id: str,
        caption: str = "",
        *,
        t: PreLocaleSelector,
        user_config: SettingsConfig,
    ):
        self._cli = cli
        self._mid = inline_message_id
        self._caption = caption
        self._last_text: str | None = None
        self._t = t
        self._user_config = user_config

    async def report(self, text: str) -> None:
        text = format_label(text)
        full = f"{self._caption}\n{text}" if self._caption else text
        if full == self._last_text:
            return
        self._last_text = full
        await self._edit_inline_text(inline_message_id=self._mid, text=full)

    async def report_error(self, stage: str, error: Exception) -> None:
        if self._user_config.hide_error:
            return

        t = format_label(self._t(f"{stage}错误:"))
        err_text = (
            self._t("Instagram Story 数量超过上限 (最多 30 项)，请发送单条 Story 链接")
            if isinstance(error, StoryItemLimitError)
            else redact_error(error)
        )
        text = f"{t} \n```\n{err_text}```"
        await self._edit_inline_text(
            inline_message_id=self._mid, text=text, link_preview_options=LinkPreviewOptions(is_disabled=True)
        )

        if self._user_config.keep_error_log:
            return

        async def fn() -> None:
            await asyncio.sleep(15)
            await self._edit_inline_text(
                inline_message_id=self._mid,
                text=self._caption,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

        track_task(fn())

    async def _edit_inline_text(self, **kwargs: Any) -> None:
        try:
            await self._cli.edit_inline_text(**kwargs)
        except (FloodWait, SlowmodeWait, TimeoutError):
            pass
        except Forbidden as e:
            logger.warning(f"消息发送失败, Bot 无权限: {redact_error(e)}")

    async def dismiss(self) -> None:
        pass
