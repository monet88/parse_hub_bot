from sqlalchemy.ext.asyncio import AsyncSession

from db.models.forum_topic import ForumTopic
from repo.forum_topic import ForumTopicRepo
from services.chat import ChatService


class ForumTopicService:
    def __init__(self, session: AsyncSession) -> None:
        self.chat = ChatService(session)
        self.forum_topic = ForumTopicRepo(session)

    async def get(self, telegram_chat_id: int, telegram_thread_id: int) -> ForumTopic | None:
        if not (chat := await self.chat.get(telegram_chat_id)):
            return None
        return await self.forum_topic.get(chat.id, telegram_thread_id)

    async def ensure(self, telegram_chat_id: int, telegram_thread_id: int) -> ForumTopic:
        chat = await self.chat.ensure_group(telegram_chat_id)
        return await self.forum_topic.get_or_create(chat.id, telegram_thread_id)
