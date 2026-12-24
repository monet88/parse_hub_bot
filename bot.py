import asyncio
import shutil
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any, BinaryIO, overload

import pillow_heif
from pyrogram import Client, raw, types
from pyrogram.errors import RPCError
from pyrogram.types import BotCommand, BotCommandScopeChat

from core import bs
from db.engine import close_db
from db.init import init_db
from i18n import ISO639_MAP
from log import logger, setup_logging
from plugins.admin.alert import send_cookie_alert
from plugins.helpers import ADMIN_COMMANDS, COMMANDS
from services import CookieSyncEndpoint, ShortcutEndpoint, cookie_health, cookie_sync_service, parse_cache
from services.shortcut_jobs import SPOOL_DIR_NAME
from utils.fast_upload import MediaUploadPool, PathType, fast_save_file, fast_send_media_group
from utils.helpers import cancel_tracked_tasks
from utils.redaction import redact_error

pillow_heif.register_heif_opener()

setup_logging(debug=bs.debug)
if bs.debug:
    logger.enable("parsehub")


class Bot(Client):
    def __init__(self, *, cookie_sync_bind_all: bool = False, shortcut_bind_all: bool = False) -> None:
        self.cfg = bs
        self.cookie_sync_bind_all = cookie_sync_bind_all
        self.shortcut_bind_all = shortcut_bind_all
        self.cookie_sync_endpoint: CookieSyncEndpoint | None = None
        self.shortcut_endpoint: ShortcutEndpoint | None = None
        self._upload_pool = MediaUploadPool(self)

        super().__init__(
            self.cfg.bot_session_name,
            api_id=self.cfg.api_id,
            api_hash=self.cfg.api_hash,
            bot_token=self.cfg.bot_token,
            plugins={"root": "plugins"},
            proxy=self.cfg.bot_proxy,
            workdir=self.cfg.sessions_path,
            max_concurrent_transmissions=4,
        )

    @overload
    async def save_file(
        self,
        path: None,
        file_id: int | None = None,
        file_part: int = 0,
        progress: Callable[..., Any] | None = None,
        progress_args: tuple[Any, ...] = (),
    ) -> None: ...

    @overload
    async def save_file(
        self,
        path: PathType | BinaryIO,
        file_id: int,
        file_part: int = 0,
        progress: Callable[..., Any] | None = None,
        progress_args: tuple[Any, ...] = (),
    ) -> None: ...

    @overload
    async def save_file(
        self,
        path: PathType | BinaryIO,
        file_id: None = None,
        file_part: int = 0,
        progress: Callable[..., Any] | None = None,
        progress_args: tuple[Any, ...] = (),
    ) -> raw.types.InputFile | raw.types.InputFileBig: ...

    async def save_file(
        self,
        path: PathType | BinaryIO | None,
        file_id: int | None = None,
        file_part: int = 0,
        progress: Callable[..., Any] | None = None,
        progress_args: tuple[Any, ...] = (),
    ) -> raw.types.InputFile | raw.types.InputFileBig | None:
        return await fast_save_file(
            self,
            self._upload_pool,
            path,
            file_id=file_id,
            file_part=file_part,
            progress=progress,
            progress_args=progress_args,
        )

    async def send_media_group(
        self,
        chat_id: int | str,
        media: list[
            types.InputMediaPhoto
            | types.InputMediaVideo
            | types.InputMediaAudio
            | types.InputMediaDocument
        ],
        disable_notification: bool | None = None,
        message_thread_id: int | None = None,
        direct_messages_topic_id: int | None = None,
        effect_id: int | None = None,
        reply_parameters: types.ReplyParameters | None = None,
        schedule_date: datetime | timedelta | None = None,
        protect_content: bool | None = None,
        show_caption_above_media: bool | None = None,
        business_connection_id: str | None = None,
        allow_paid_broadcast: bool | None = None,
        paid_message_star_count: int | None = None,
    ) -> list[types.Message]:
        return await fast_send_media_group(
            self,
            chat_id=chat_id,
            media=media,
            disable_notification=disable_notification,
            message_thread_id=message_thread_id,
            direct_messages_topic_id=direct_messages_topic_id,
            effect_id=effect_id,
            reply_parameters=reply_parameters,
            schedule_date=schedule_date,
            protect_content=protect_content,
            show_caption_above_media=show_caption_above_media,
            business_connection_id=business_connection_id,
            allow_paid_broadcast=allow_paid_broadcast,
            paid_message_star_count=paid_message_star_count,
        )

    async def start(self, *args: Any, **kwargs: Any) -> "Bot":
        super_started = False
        try:
            logger.info("初始化数据库...")
            await init_db()
            logger.success("数据库初始化完成")

            parse_cache.start_cleanup()
            cookie_health.set_notifier(partial(send_cookie_alert, self))
            await super().start(*args, **kwargs)
            super_started = True
            await self.set_menu()
            await self.set_admin_menu()
            await self._start_cookie_sync()
            await self._start_shortcut_api()
            logger.info("Bot ready")
        except BaseException:
            try:
                await self._stop(call_super_stop=super_started, cleanup_downloads=False)
            except BaseException as exc:
                logger.error(f"Startup cleanup failed: {redact_error(exc)}")
            raise
        return self

    async def stop(self, *args: Any, **kwargs: Any) -> Client:
        return await self._stop(*args, call_super_stop=True, cleanup_downloads=True, **kwargs)

    async def _stop(
        self,
        *args: Any,
        call_super_stop: bool = True,
        cleanup_downloads: bool = True,
        **kwargs: Any,
    ) -> Client:
        from plugins.parse.handlers import cancel_background_tasks

        endpoint = getattr(self, "cookie_sync_endpoint", None)
        self.cookie_sync_endpoint = None
        shortcut_endpoint = getattr(self, "shortcut_endpoint", None)
        self.shortcut_endpoint = None
        first_error: BaseException | None = None

        def record_error(step_name: str, exc: BaseException) -> None:
            nonlocal first_error
            if first_error is None:
                first_error = exc
            elif isinstance(first_error, Exception) and not isinstance(exc, Exception):
                logger.warning(
                    f"Shutdown cleanup error superseded by {type(exc).__name__}: "
                    f"step={step_name}, prev={redact_error(first_error)}"
                )
                first_error = exc
            else:
                logger.warning(f"Shutdown secondary cleanup failure: step={step_name}, error={redact_error(exc)}")

        for ep_name, ep in (("cookie_sync_endpoint.stop", endpoint), ("shortcut_endpoint.stop", shortcut_endpoint)):
            if ep is not None:
                try:
                    await ep.stop()
                except BaseException as exc:
                    record_error(ep_name, exc)
        for name, step in (
            ("cancel_background_tasks", cancel_background_tasks),
            ("cancel_tracked_tasks", cancel_tracked_tasks),
        ):
            try:
                await step()
            except BaseException as exc:
                logger.error(f"Shutdown cleanup failed: step={name}, error={redact_error(exc)}")
                record_error(name, exc)
        upload_pool = getattr(self, "_upload_pool", None)
        if upload_pool is not None:
            try:
                await upload_pool.close()
            except BaseException as exc:
                record_error("upload_pool.close", exc)
        if call_super_stop:
            try:
                await super().stop(*args, **kwargs)
            except BaseException as exc:
                record_error("super.stop", exc)
        for name, step in (
            ("parse_cache.stop_cleanup", parse_cache.stop_cleanup),
            ("close_db", close_db),
        ):
            try:
                await step()
            except BaseException as exc:
                logger.error(f"Shutdown cleanup failed: step={name}, error={redact_error(exc)}")
                record_error(name, exc)
        if cleanup_downloads:
            try:
                shutil.rmtree(self.cfg.download_dir / SPOOL_DIR_NAME, ignore_errors=True)
                if self.cfg.download_dir.exists() and not self.cfg.debug_skip_cleanup:
                    shutil.rmtree(self.cfg.download_dir, ignore_errors=True)
            except BaseException as exc:
                record_error("cleanup_downloads", exc)
        if first_error is not None:
            raise first_error
        return self

    async def _start_cookie_sync(self) -> None:
        host = "0.0.0.0" if self.cookie_sync_bind_all else "127.0.0.1"
        endpoint = CookieSyncEndpoint(
            host=host,
            port=8787,
            service=cookie_sync_service,
        )
        await endpoint.start()
        self.cookie_sync_endpoint = endpoint

    async def _start_shortcut_api(self) -> None:
        host = "0.0.0.0" if self.shortcut_bind_all else "127.0.0.1"
        endpoint = ShortcutEndpoint(
            host=host,
            port=8788,
            bind_all=self.shortcut_bind_all,
        )
        await endpoint.start()
        self.shortcut_endpoint = endpoint

    async def set_menu(self) -> None:
        updated = False
        for iso639, bcp47 in ISO639_MAP.items():
            locale = self.cfg.language if iso639 == "" else bcp47
            expected = [(k, str(v[locale])) for k, v in COMMANDS.items()]
            try:
                current = await self.get_bot_commands(language_code=iso639)
                if [(c.command, c.description) for c in current] == expected:
                    continue
                await self.set_bot_commands(
                    [BotCommand(command=k, description=desc) for k, desc in expected],
                    language_code=iso639,
                )
                updated = True
                logger.debug(f"{iso639 or '默认'} 菜单已设置: {dict(expected)}")
            except RPCError as e:
                logger.warning(f"设置 {iso639 or '默认'} 菜单失败: {redact_error(e)}")
                continue
            await asyncio.sleep(0.5)
        if not updated:
            logger.debug("菜单无变化, 跳过设置")

    async def set_admin_menu(self) -> None:
        """管理员的命令菜单额外带上管理命令"""
        lang = self.cfg.language
        commands = [BotCommand(command=k, description=v[lang]) for k, v in {**COMMANDS, **ADMIN_COMMANDS}.items()]
        expected = [(c.command, c.description) for c in commands]
        for uid in self.cfg.admin_ids:
            scope = BotCommandScopeChat(chat_id=uid)
            try:
                current = await self.get_bot_commands(scope=scope)
                if [(c.command, c.description) for c in current] == expected:
                    continue
                await self.set_bot_commands(commands, scope=scope)
                logger.debug(f"管理员 {uid} 菜单已设置")
            except RPCError as e:
                logger.warning(f"设置管理员 {uid} 菜单失败: {redact_error(e)}")


if __name__ == "__main__":
    cookie_sync_bind_all = "--cookie-sync-bind-all" in sys.argv[1:]
    shortcut_bind_all = "--shortcut-bind-all" in sys.argv[1:]
    if cookie_sync_bind_all or shortcut_bind_all:
        sys.argv = [
            sys.argv[0],
            *(arg for arg in sys.argv[1:] if arg not in ("--cookie-sync-bind-all", "--shortcut-bind-all")),
        ]
    bot = Bot(cookie_sync_bind_all=cookie_sync_bind_all, shortcut_bind_all=shortcut_bind_all)
    bot.run()
