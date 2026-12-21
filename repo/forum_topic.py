from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.forum_topic import ForumTopic


class ForumTopicRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, chat_id: int, telegram_thread_id: int) -> ForumTopic:
        forum_topic = ForumTopic(chat_id=chat_id, telegram_thread_id=telegram_thread_id)
        self._session.add(forum_topic)
        await self._session.flush()
        return forum_topic

    async def get(self, chat_id: int, telegram_thread_id: int) -> ForumTopic | None:
        topic = await self._session.scalar(
            select(ForumTopic).where(
                ForumTopic.chat_id == chat_id,
                ForumTopic.telegram_thread_id == telegram_thread_id,
            )
        )
        return topic

    async def get_or_create(self, chat_id: int, telegram_thread_id: int) -> ForumTopic:
        if topic := await self.get(chat_id, telegram_thread_id):
            return topic
        try:
            async with self._session.begin_nested():
                return await self.add(chat_id, telegram_thread_id)
        except IntegrityError:
            if topic := await self.get(chat_id, telegram_thread_id):
                return topic
            raise
