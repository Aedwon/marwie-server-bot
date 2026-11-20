from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Protocol

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.helpers import ensure_guild
from marwie_bot.db.models import GuildJobState
from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc, utc_now


class _UnsetType(Enum):
    UNSET = "UNSET"


_UNSET = _UnsetType.UNSET


def _normalize_job_key(job_key: str) -> str:
    normalized = job_key.strip()
    if not normalized or len(normalized) > 100:
        raise ValueError("job_key must be between 1 and 100 characters.")
    return normalized


def _normalize_optional_utc(value: datetime | None) -> datetime | None:
    return ensure_utc(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class JobStateRecord:
    """Immutable view of one persisted per-guild job checkpoint."""

    guild_id: int
    job_key: str
    last_run_at: datetime | None
    last_success_at: datetime | None
    next_run_at: datetime | None
    cursor: dict[str, Any]
    status: str
    last_error: str | None
    updated_at: datetime


class JobStateRepository(Protocol):
    """Persistence contract for per-guild background job state."""

    async def get(
        self,
        guild_id: int,
        job_key: str,
        *,
        session: AsyncSession | None = None,
    ) -> JobStateRecord | None: ...

    async def upsert(
        self,
        guild_id: int,
        job_key: str,
        *,
        last_run_at: datetime | _UnsetType | None = _UNSET,
        last_success_at: datetime | _UnsetType | None = _UNSET,
        next_run_at: datetime | _UnsetType | None = _UNSET,
        cursor: dict[str, Any] | _UnsetType | None = _UNSET,
        status: str = "ok",
        last_error: str | None = None,
        updated_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> JobStateRecord: ...


class SQLAlchemyJobStateRepository:
    """SQLAlchemy-backed repository for `guild_job_state` rows."""

    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _record(model: GuildJobState) -> JobStateRecord:
        return JobStateRecord(
            guild_id=model.guild_id,
            job_key=model.job_key,
            last_run_at=_normalize_optional_utc(model.last_run_at),
            last_success_at=_normalize_optional_utc(model.last_success_at),
            next_run_at=_normalize_optional_utc(model.next_run_at),
            cursor=dict(model.cursor_json or {}),
            status=model.status,
            last_error=model.last_error,
            updated_at=ensure_utc(model.updated_at),
        )

    async def get(
        self,
        guild_id: int,
        job_key: str,
        *,
        session: AsyncSession | None = None,
    ) -> JobStateRecord | None:
        normalized_key = _normalize_job_key(job_key)
        if session is not None:
            model = await session.get(GuildJobState, (guild_id, normalized_key))
            return self._record(model) if model is not None else None

        async with self.database.read_session() as read_session:
            model = await read_session.get(GuildJobState, (guild_id, normalized_key))
            return self._record(model) if model is not None else None

    async def upsert(
        self,
        guild_id: int,
        job_key: str,
        *,
        last_run_at: datetime | _UnsetType | None = _UNSET,
        last_success_at: datetime | _UnsetType | None = _UNSET,
        next_run_at: datetime | _UnsetType | None = _UNSET,
        cursor: dict[str, Any] | _UnsetType | None = _UNSET,
        status: str = "ok",
        last_error: str | None = None,
        updated_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> JobStateRecord:
        normalized_key = _normalize_job_key(job_key)
        effective_updated_at = ensure_utc(updated_at) if updated_at is not None else utc_now()

        if session is not None:
            return await self._upsert_in_session(
                session,
                guild_id,
                normalized_key,
                last_run_at=last_run_at,
                last_success_at=last_success_at,
                next_run_at=next_run_at,
                cursor=cursor,
                status=status,
                last_error=last_error,
                updated_at=effective_updated_at,
            )

        async with self.database.unit_of_work() as active_session:
            return await self._upsert_in_session(
                active_session,
                guild_id,
                normalized_key,
                last_run_at=last_run_at,
                last_success_at=last_success_at,
                next_run_at=next_run_at,
                cursor=cursor,
                status=status,
                last_error=last_error,
                updated_at=effective_updated_at,
            )

    async def _upsert_in_session(
        self,
        session: AsyncSession,
        guild_id: int,
        job_key: str,
        *,
        last_run_at: datetime | _UnsetType | None,
        last_success_at: datetime | _UnsetType | None,
        next_run_at: datetime | _UnsetType | None,
        cursor: dict[str, Any] | _UnsetType | None,
        status: str,
        last_error: str | None,
        updated_at: datetime,
    ) -> JobStateRecord:
        await ensure_guild(session, guild_id)
        model = await session.get(GuildJobState, (guild_id, job_key))
        if model is None:
            candidate = GuildJobState(
                guild_id=guild_id,
                job_key=job_key,
                last_run_at=(
                    None
                    if isinstance(last_run_at, _UnsetType)
                    else _normalize_optional_utc(last_run_at)
                ),
                last_success_at=(
                    None
                    if isinstance(last_success_at, _UnsetType)
                    else _normalize_optional_utc(last_success_at)
                ),
                next_run_at=(
                    None
                    if isinstance(next_run_at, _UnsetType)
                    else _normalize_optional_utc(next_run_at)
                ),
                cursor_json=(
                    {} if isinstance(cursor, _UnsetType) or cursor is None else dict(cursor)
                ),
                status=status,
                last_error=last_error,
                updated_at=updated_at,
            )
            try:
                async with session.begin_nested():
                    session.add(candidate)
                    await session.flush()
                return self._record(candidate)
            except IntegrityError:
                model = await session.get(GuildJobState, (guild_id, job_key))
                if model is None:
                    raise

        if not isinstance(last_run_at, _UnsetType):
            model.last_run_at = _normalize_optional_utc(last_run_at)
        if not isinstance(last_success_at, _UnsetType):
            model.last_success_at = _normalize_optional_utc(last_success_at)
        if not isinstance(next_run_at, _UnsetType):
            model.next_run_at = _normalize_optional_utc(next_run_at)
        if not isinstance(cursor, _UnsetType):
            model.cursor_json = {} if cursor is None else dict(cursor)
        model.status = status
        model.last_error = last_error
        model.updated_at = updated_at
        await session.flush()
        return self._record(model)
