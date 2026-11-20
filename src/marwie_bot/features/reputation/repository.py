from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, cast

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.models import QuizAnswer, ReputationEvent, ReputationTotal
from marwie_bot.db.session import Database
from marwie_bot.db.types import utc_now

_UPSERT_INSERTS: dict[str, Callable[[type[ReputationTotal]], Any]] = {
    "sqlite": sqlite_insert,
    "postgresql": postgresql_insert,
}


class SQLAlchemyReputationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @asynccontextmanager
    async def _write_session(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session
            return
        async with self.database.unit_of_work() as active_session:
            yield active_session

    @asynccontextmanager
    async def _read_session(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session
            return
        async with self.database.read_session() as active_session:
            yield active_session

    async def add_event(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        points: int,
        actor_id: int | None,
        source_ref: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        now = utc_now()
        async with self._write_session(session) as active_session:
            active_session.add(
                ReputationEvent(
                    guild_id=guild_id,
                    user_id=user_id,
                    kind=kind,
                    points=points,
                    actor_id=actor_id,
                    source_ref=source_ref,
                    created_at=now,
                )
            )
            bind = active_session.get_bind()
            dialect_name = bind.dialect.name if bind is not None else ""
            insert_fn = _UPSERT_INSERTS.get(dialect_name)
            if insert_fn is not None:
                statement = (
                    insert_fn(ReputationTotal)
                    .values(
                        guild_id=guild_id,
                        user_id=user_id,
                        total_points=points,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[ReputationTotal.guild_id, ReputationTotal.user_id],
                        set_={
                            "total_points": ReputationTotal.total_points + points,
                            "updated_at": now,
                        },
                    )
                    .returning(ReputationTotal.total_points)
                )
                result = await active_session.execute(statement)
                return int(result.scalar_one())

            total = await active_session.get(ReputationTotal, (guild_id, user_id))
            if total is None:
                total = ReputationTotal(
                    guild_id=guild_id,
                    user_id=user_id,
                    total_points=points,
                    updated_at=now,
                )
                active_session.add(total)
            else:
                total.total_points += points
                total.updated_at = now
            await active_session.flush()
            return int(total.total_points)

    async def total(self, guild_id: int, user_id: int) -> int:
        async with self.database.session() as session:
            model = await session.get(ReputationTotal, (guild_id, user_id))
            return model.total_points if model is not None else 0

    async def leaderboard(
        self,
        guild_id: int,
        limit: int | None = None,
        *,
        offset: int = 0,
    ) -> list[tuple[int, int]]:
        async with self.database.read_session() as session:
            statement = (
                select(ReputationTotal.user_id, ReputationTotal.total_points)
                .where(ReputationTotal.guild_id == guild_id)
                .order_by(ReputationTotal.total_points.desc(), ReputationTotal.user_id)
            )
            if offset > 0:
                statement = statement.offset(offset)
            if limit is not None:
                statement = statement.limit(limit)
            rows = (await session.execute(statement)).all()
            return [(int(user_id), int(points)) for user_id, points in rows]

    async def count_ranked(self, guild_id: int) -> int:
        async with self.database.read_session() as session:
            statement = (
                select(func.count())
                .select_from(ReputationTotal)
                .where(ReputationTotal.guild_id == guild_id)
            )
            return int((await session.execute(statement)).scalar_one())

    async def quiz_answer_stats(self, guild_id: int, user_id: int) -> tuple[int, int]:
        async with self.database.read_session() as session:
            statement = select(
                func.coalesce(
                    func.sum(case((QuizAnswer.is_correct.is_(True), 1), else_=0)),
                    0,
                ),
                func.count(QuizAnswer.id),
            ).where(
                QuizAnswer.guild_id == guild_id,
                QuizAnswer.user_id == user_id,
            )
            correct_count, total_count = (await session.execute(statement)).one()
            return int(cast(int, correct_count)), int(cast(int, total_count))

    async def rank(self, guild_id: int, user_id: int) -> int:
        points = await self.total(guild_id, user_id)
        async with self.database.session() as session:
            statement = (
                select(func.count())
                .select_from(ReputationTotal)
                .where(
                    ReputationTotal.guild_id == guild_id,
                    ReputationTotal.total_points > points,
                )
            )
            ahead = int((await session.execute(statement)).scalar_one())
            return ahead + 1

    async def event_counts(self, guild_id: int, user_id: int) -> dict[str, int]:
        async with self.database.session() as session:
            statement = (
                select(ReputationEvent.kind, func.count(ReputationEvent.id))
                .where(
                    ReputationEvent.guild_id == guild_id,
                    ReputationEvent.user_id == user_id,
                )
                .group_by(ReputationEvent.kind)
            )
            rows = (await session.execute(statement)).all()
            return {str(kind): int(count) for kind, count in rows}

    async def has_recent_event(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        since: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        async with self._read_session(session) as active_session:
            statement = (
                select(ReputationEvent.id)
                .where(
                    ReputationEvent.guild_id == guild_id,
                    ReputationEvent.user_id == user_id,
                    ReputationEvent.kind == kind,
                    ReputationEvent.created_at >= since,
                )
                .limit(1)
            )
            return (await active_session.execute(statement)).scalar_one_or_none() is not None
