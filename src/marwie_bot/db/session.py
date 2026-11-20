from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

_sqlite_begin_immediate: ContextVar[bool] = ContextVar("sqlite_begin_immediate", default=False)


def normalize_database_url(database_url: str) -> str:
    value = database_url.strip()
    if value.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")):
        url = make_url(value)
        if url.drivername in {"postgres", "postgresql"}:
            url = url.set(drivername="postgresql+asyncpg")

        # Neon exposes libpq-style connection strings. SQLAlchemy's asyncpg
        # dialect forwards URL query parameters as asyncpg keyword arguments,
        # where `ssl` is supported but `sslmode` / `channel_binding` are not.
        query = dict(url.query)
        sslmode = query.pop("sslmode", None)
        query.pop("channel_binding", None)
        if sslmode is not None and "ssl" not in query:
            query["ssl"] = sslmode
        url = url.set(query=query)
        return url.render_as_string(hide_password=False)

    if value.startswith("sqlite:///"):
        return "sqlite+aiosqlite:///" + value.removeprefix("sqlite:///")
    return value


def ensure_sqlite_parent(database_url: str) -> None:
    normalized = normalize_database_url(database_url)
    url = make_url(normalized)
    if not url.drivername.startswith("sqlite"):
        return
    if not url.database or url.database == ":memory:":
        return
    Path(url.database).expanduser().parent.mkdir(parents=True, exist_ok=True)


class Database:
    def __init__(self, database_url: str, *, read_only: bool = False) -> None:
        self.url = normalize_database_url(database_url)
        self.read_only = read_only
        ensure_sqlite_parent(self.url)
        self.engine = create_async_engine(self.url, pool_pre_ping=True)

        parsed_url = make_url(self.url)
        self._is_sqlite = parsed_url.get_backend_name() == "sqlite"
        if self._is_sqlite:
            is_file_backed = (
                parsed_url.database is not None
                and bool(parsed_url.database)
                and ":memory:" not in parsed_url.database
            )

            @event.listens_for(self.engine.sync_engine, "connect")
            def _configure_sqlite_connection(
                dbapi_connection: Any,
                _connection_record: object,
            ) -> None:
                dbapi_connection.isolation_level = None
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA foreign_keys=ON")
                    cursor.execute("PRAGMA busy_timeout=5000")
                    if is_file_backed and not read_only:
                        cursor.execute("PRAGMA journal_mode=WAL")
                        cursor.execute("PRAGMA synchronous=NORMAL")
                    if read_only:
                        cursor.execute("PRAGMA query_only=ON")
                finally:
                    cursor.close()

            @event.listens_for(self.engine.sync_engine, "begin")
            def _begin_sqlite_transaction(conn: Connection) -> None:
                conn.exec_driver_sql(
                    "BEGIN IMMEDIATE" if _sqlite_begin_immediate.get() else "BEGIN"
                )

        self.session_factory = async_sessionmaker(
            self.engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

    @asynccontextmanager
    async def read_session(self) -> AsyncIterator[AsyncSession]:
        """Open a read session that closes on exit."""
        async with self.session_factory() as session:
            yield session

    @asynccontextmanager
    async def unit_of_work(self, *, immediate: bool = False) -> AsyncIterator[AsyncSession]:
        """Open one explicit transaction that commits on clean exit and rolls back on error."""
        async with self.session_factory() as session, session.begin():
            if immediate and self._is_sqlite:
                token = _sqlite_begin_immediate.set(True)
                try:
                    await session.connection()
                finally:
                    _sqlite_begin_immediate.reset(token)
            yield session

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    async def close(self) -> None:
        await self.engine.dispose()
