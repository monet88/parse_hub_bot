from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.types import Message

from core import bs
from core.access import is_parse_allowed
from db import get_session
from plugins.helpers import build_help_rich_message
from services import UserService


@Client.on_message(filters.command(["start", "help"]))
async def start(cli: Client, msg: Message) -> None:
    if not msg.from_user or not is_parse_allowed(msg.from_user.id) or msg.chat is None or msg.chat.id is None:
        return

    async with get_session() as session:
        lang = await UserService(session).get_lang(msg.from_user.id)

    is_admin = msg.chat.type == ChatType.PRIVATE and msg.from_user.id in bs.admin_ids
    await cli.send_rich_message(
        chat_id=msg.chat.id,
        rich_message=build_help_rich_message(lang, is_admin=is_admin),
    )
