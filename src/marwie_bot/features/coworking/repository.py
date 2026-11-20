from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult

from marwie_bot.db.models import PomodoroSession
from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc
from marwie_bot.features.coworking.service import PomodoroRecord


class SQLAlchemyPomodoroRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _record(model: PomodoroSession) -> PomodoroRecord:
        return PomodoroRecord(
            model.id,
            model.guild_id,
            model.user_id,
            model.channel_id,
            ensure_utc(model.ends_at),
            model.status,
            model.completed_at,
            model.delivery_status,
        )

    async def active(self, guild_id: int, user_id: int) -> PomodoroRecord | None:
        async with self.database.read_session() as session:
            statement = (
                select(PomodoroSession)
                .where(
                    PomodoroSession.guild_id == guild_id,
                    PomodoroSession.user_id == user_id,
                    PomodoroSession.status == "active",
                )
                .order_by(PomodoroSession.id.desc())
                .limit(1)
            )
            model = (await session.execute(statement)).scalar_one_or_none()
            return self._record(model) if model is not None else None

    async def create(
        self, guild_id: int, user_id: int, channel_id: int, ends_at: datetime
    ) -> PomodoroRecord:
        async with self.database.unit_of_work() as session:
            model = PomodoroSession(
                guild_id=guild_id,
                user_id=user_id,
                channel_id=channel_id,
                ends_at=ensure_utc(ends_at),
                status="active",
            )
            session.add(model)
            await session.flush()
            return self._record(model)

    async def stop(
        self,
        session_id: int,
        status: str,
        *,
        completed_at: datetime | None = None,
        delivery_status: str | None = None,
    ) -> PomodoroRecord | None:
        async with self.database.unit_of_work() as session:
            model = await session.get(PomodoroSession, session_id)
            if model is None:
                return None
            model.status = status
            model.completed_at = ensure_utc(completed_at) if completed_at is not None else None
            model.delivery_status = delivery_status
            await session.flush()
            return self._record(model)

    async def claim_due(self, session_id: int, *, completed_at: datetime) -> bool:
        async with self.database.unit_of_work() as session:
            result = await session.execute(
                update(PomodoroSession)
                .where(PomodoroSession.id == session_id, PomodoroSession.status == "active")
                .values(
                    status="completed",
                    completed_at=ensure_utc(completed_at),
                    delivery_status="pending",
                )
            )
            return cast(CursorResult[tuple[()]], result).rowcount == 1

    async def list_retryable_completions(self, session_ids: Sequence[int]) -> list[PomodoroRecord]:
        if not session_ids:
            return []
        async with self.database.read_session() as session:
            models = await session.scalars(
                select(PomodoroSession).where(
                    PomodoroSession.id.in_(session_ids),
                    PomodoroSession.status == "completed",
                    PomodoroSession.delivery_status == "failed",
                )
            )
            return [self._record(model) for model in models]

    async def claim_failed_retry(self, session_id: int) -> bool:
        async with self.database.unit_of_work() as session:
            result = await session.execute(
                update(PomodoroSession)
                .where(
                    PomodoroSession.id == session_id,
                    PomodoroSession.status == "completed",
                    PomodoroSession.delivery_status == "failed",
                )
                .values(delivery_status="pending")
            )
            return cast(CursorResult[tuple[()]], result).rowcount == 1

    async def set_delivery_status(self, session_id: int, delivery_status: str) -> None:
        async with self.database.unit_of_work() as session:
            await session.execute(
                update(PomodoroSession)
                .where(PomodoroSession.id == session_id)
                .values(delivery_status=delivery_status)
            )

    async def due(self, now: datetime) -> list[PomodoroRecord]:
        async with self.database.read_session() as session:
            models = (
                (
                    await session.execute(
                        select(PomodoroSession).where(
                            PomodoroSession.status == "active",
                            PomodoroSession.ends_at <= ensure_utc(now),
                        )
                    )
                )
                .scalars()
                .all()
            )
            return [self._record(model) for model in models]

    async def next_active_end(self) -> datetime | None:
        async with self.database.read_session() as session:
            statement = (
                select(PomodoroSession.ends_at)
                .where(PomodoroSession.status == "active")
                .order_by(PomodoroSession.ends_at)
                .limit(1)
            )
            ends_at = (await session.execute(statement)).scalar_one_or_none()
            return ensure_utc(ends_at) if ends_at is not None else None
