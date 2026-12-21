from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from core.config import bs


def configure_sqlite_engine(target: AsyncEngine) -> None:
    """Apply SQLite pragmas and use BEGIN IMMEDIATE so WAL transactions avoid snapshot lock errors."""
    is_sqlite = target.url.get_backend_name() == "sqlite"

    @event.listens_for(target.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection: Any, connection_record: Any) -> None:
        if not is_sqlite:
            return
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()
        dbapi_connection.isolation_level = None

    if is_sqlite:

        @event.listens_for(target.sync_engine, "begin")
        def do_begin(conn: Any) -> None:
            conn.exec_driver_sql("BEGIN IMMEDIATE")


engine = create_async_engine(bs.database_url)
configure_sqlite_engine(engine)


async def close_db() -> None:
    await engine.dispose()
