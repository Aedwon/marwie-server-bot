from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, select

from marwie_bot.db.helpers import ensure_guild
from marwie_bot.db.models import ModerationCase
from marwie_bot.db.session import Database
from marwie_bot.db.types import utc_now
from marwie_bot.features.moderation.service import ModerationCaseRecord


class SQLAlchemyModerationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _record(model: ModerationCase) -> ModerationCaseRecord:
        return ModerationCaseRecord(
            id=model.id,
            guild_id=model.guild_id,
            action=model.action,
            target_id=model.target_id,
            moderator_id=model.moderator_id,
            reason=model.reason,
            created_at=model.created_at,
            expires_at=model.expires_at,
            metadata=dict(model.metadata_json or {}),
            delivery_status=model.delivery_status,
        )

    async def create_case(
        self,
        guild_id: int,
        action: str,
        target_id: int,
        moderator_id: int,
        reason: str,
        expires_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
        delivery_status: str = "applied",
    ) -> ModerationCaseRecord:
        async with self.database.unit_of_work() as session:
            await ensure_guild(session, guild_id)
            model = ModerationCase(
                guild_id=guild_id,
                action=action,
                target_id=target_id,
                moderator_id=moderator_id,
                reason=reason,
                expires_at=expires_at,
                metadata_json=dict(metadata or {}),
                delivery_status=delivery_status,
                created_at=utc_now(),
            )
            session.add(model)
            await session.flush()
            return self._record(model)

    async def update_delivery_status(
        self,
        case_id: int,
        delivery_status: str,
        *,
        metadata_patch: dict[str, Any] | None = None,
    ) -> ModerationCaseRecord | None:
        async with self.database.unit_of_work() as session:
            model = await session.get(ModerationCase, case_id)
            if model is None:
                return None
            model.delivery_status = delivery_status
            if metadata_patch is not None:
                model.metadata_json = dict(model.metadata_json or {}) | metadata_patch
            await session.flush()
            return self._record(model)

    @staticmethod
    def _history_statement(
        guild_id: int,
        target_id: int,
        *,
        limit: int,
        offset: int = 0,
    ) -> Select[ModerationCase]:
        statement = (
            select(ModerationCase)
            .where(
                ModerationCase.guild_id == guild_id,
                ModerationCase.target_id == target_id,
                ModerationCase.delivery_status != "failed",
            )
            .order_by(ModerationCase.created_at.desc(), ModerationCase.id.desc())
            .limit(limit)
        )
        if offset > 0:
            statement = statement.offset(offset)
        return statement

    async def list_history(
        self,
        guild_id: int,
        target_id: int,
        limit: int,
    ) -> list[ModerationCaseRecord]:
        async with self.database.session() as session:
            statement = self._history_statement(guild_id, target_id, limit=limit)
            models = (await session.execute(statement)).scalars().all()
            return [self._record(model) for model in models]

    async def count_history(self, guild_id: int, target_id: int) -> int:
        async with self.database.read_session() as session:
            statement = select(func.count(ModerationCase.id)).where(
                ModerationCase.guild_id == guild_id,
                ModerationCase.target_id == target_id,
                ModerationCase.delivery_status != "failed",
            )
            return int((await session.execute(statement)).scalar_one())

    async def list_history_page(
        self,
        guild_id: int,
        target_id: int,
        *,
        limit: int,
        offset: int,
    ) -> list[ModerationCaseRecord]:
        async with self.database.read_session() as session:
            statement = self._history_statement(
                guild_id,
                target_id,
                limit=limit,
                offset=offset,
            )
            models = (await session.execute(statement)).scalars().all()
            return [self._record(model) for model in models]
