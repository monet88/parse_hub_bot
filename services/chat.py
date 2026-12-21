from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Chat, ChatType
from repo.chat import ChatRepo


class ChatService:
    def __init__(self, session: AsyncSession) -> None:
        self.chat = ChatRepo(session)

    async def add(self, telegram_chat_id: int, chat_type: ChatType) -> Chat:
        return await self.chat.add(telegram_chat_id, chat_type=chat_type)

    async def get(self, telegram_chat_id: int) -> Chat | None:
        return await self.chat.get_by_tg_chat_id(telegram_chat_id)

    async def ensure(self, telegram_chat_id: int, chat_type: ChatType) -> Chat:
        return await self.chat.get_or_create(telegram_chat_id, chat_type=chat_type)

    async def ensure_group(self, telegram_chat_id: int) -> Chat:
        return await self.ensure(telegram_chat_id, chat_type=ChatType.GROUP)

    async def ensure_channel(self, telegram_chat_id: int) -> Chat:
        return await self.ensure(telegram_chat_id, chat_type=ChatType.CHANNEL)
