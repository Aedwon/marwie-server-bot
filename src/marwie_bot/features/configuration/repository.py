from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, cast

from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.config.resources import FeatureName, ResourceKey, ResourceType
from marwie_bot.db.helpers import ensure_guild
from marwie_bot.db.models import FeatureFlag, GuildResource
from marwie_bot.db.session import Database
from marwie_bot.features.configuration.service import FeatureConfigRecord, GuildResourceRecord

_CURRENT_RESOURCE_KEYS = tuple(key.value for key in ResourceKey)
_CURRENT_FEATURE_NAMES = tuple(feature.value for feature in FeatureName)


@asynccontextmanager
async def _read_session(
    database: Database, session: AsyncSession | None = None
) -> AsyncIterator[AsyncSession]:
    if session is not None:
        yield session
        return
    async with database.read_session() as active_session:
        yield active_session


@asynccontextmanager
async def _write_session(
    database: Database, session: AsyncSession | None = None
) -> AsyncIterator[AsyncSession]:
    if session is not None:
        yield session
        return
    async with database.unit_of_work() as active_session:
        yield active_session


class SQLAlchemyResourceRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _record(model: GuildResource) -> GuildResourceRecord:
        return GuildResourceRecord(
            guild_id=model.guild_id,
            key=ResourceKey(model.key),
            resource_type=ResourceType(model.resource_type),
            discord_id=model.discord_id,
            updated_by=model.updated_by,
        )

    async def get(
        self,
        guild_id: int,
        key: ResourceKey,
        *,
        session: AsyncSession | None = None,
    ) -> GuildResourceRecord | None:
        async with _read_session(self.database, session) as active_session:
            statement = (
                select(GuildResource)
                .where(
                    GuildResource.guild_id == guild_id,
                    GuildResource.key == key.value,
                )
                .execution_options(populate_existing=True)
            )
            model = (await active_session.execute(statement)).scalar_one_or_none()
            return self._record(model) if model is not None else None

    async def list_for_guild(
        self,
        guild_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> list[GuildResourceRecord]:
        async with _read_session(self.database, session) as active_session:
            statement = (
                select(GuildResource)
                .where(
                    GuildResource.guild_id == guild_id,
                    GuildResource.key.in_(_CURRENT_RESOURCE_KEYS),
                )
                .order_by(GuildResource.key)
                .execution_options(populate_existing=True)
            )
            models = (await active_session.execute(statement)).scalars().all()
            return [self._record(model) for model in models]

    async def set(
        self,
        guild_id: int,
        key: ResourceKey,
        resource_type: ResourceType,
        discord_id: int,
        updated_by: int,
        *,
        session: AsyncSession | None = None,
    ) -> GuildResourceRecord:
        async with _write_session(self.database, session) as active_session:
            statement = (
                update(GuildResource)
                .where(
                    GuildResource.guild_id == guild_id,
                    GuildResource.key == key.value,
                )
                .values(
                    resource_type=resource_type.value,
                    discord_id=discord_id,
                    updated_by=updated_by,
                )
            )
            result = await active_session.execute(statement)
            if not cast(CursorResult[Any], result).rowcount:
                await ensure_guild(active_session, guild_id)
                candidate = GuildResource(
                    guild_id=guild_id,
                    key=key.value,
                    resource_type=resource_type.value,
                    discord_id=discord_id,
                    updated_by=updated_by,
                )
                try:
                    async with active_session.begin_nested():
                        active_session.add(candidate)
                        await active_session.flush()
                except IntegrityError:
                    await active_session.execute(statement)
            await active_session.flush()
            return GuildResourceRecord(
                guild_id=guild_id,
                key=key,
                resource_type=resource_type,
                discord_id=discord_id,
                updated_by=updated_by,
            )

    async def clear(
        self,
        guild_id: int,
        key: ResourceKey,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        async with _write_session(self.database, session) as active_session:
            result = await active_session.execute(
                delete(GuildResource).where(
                    GuildResource.guild_id == guild_id,
                    GuildResource.key == key.value,
                )
            )
            await active_session.flush()
            return bool(cast(CursorResult[Any], result).rowcount)


class SQLAlchemyFeatureConfigRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self._patch_locks: dict[tuple[int, str], asyncio.Lock] = {}

    def _lock_for(self, guild_id: int, feature: FeatureName) -> asyncio.Lock:
        key = (guild_id, feature.value)
        lock = self._patch_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._patch_locks[key] = lock
        return lock

    @staticmethod
    def _record(model: FeatureFlag) -> FeatureConfigRecord:
        return FeatureConfigRecord(
            guild_id=model.guild_id,
            feature=FeatureName(model.feature),
            enabled=model.enabled,
            config=dict(model.config_json or {}),
        )

    async def get(
        self,
        guild_id: int,
        feature: FeatureName,
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord | None:
        async with _read_session(self.database, session) as active_session:
            statement = (
                select(FeatureFlag)
                .where(
                    FeatureFlag.guild_id == guild_id,
                    FeatureFlag.feature == feature.value,
                )
                .execution_options(populate_existing=True)
            )
            model = (await active_session.execute(statement)).scalar_one_or_none()
            return self._record(model) if model is not None else None

    async def list_for_guild(
        self,
        guild_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> list[FeatureConfigRecord]:
        async with _read_session(self.database, session) as active_session:
            statement = (
                select(FeatureFlag)
                .where(
                    FeatureFlag.guild_id == guild_id,
                    FeatureFlag.feature.in_(_CURRENT_FEATURE_NAMES),
                )
                .order_by(FeatureFlag.feature)
                .execution_options(populate_existing=True)
            )
            models = (await active_session.execute(statement)).scalars().all()
            return [self._record(model) for model in models]

    async def set_enabled(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord:
        async with (
            self._lock_for(guild_id, feature),
            _write_session(self.database, session) as active_session,
        ):
            statement = (
                update(FeatureFlag)
                .where(
                    FeatureFlag.guild_id == guild_id,
                    FeatureFlag.feature == feature.value,
                )
                .values(enabled=enabled)
                .returning(FeatureFlag.id, FeatureFlag.config_json)
            )
            row = (await active_session.execute(statement)).one_or_none()
            if row is None:
                await ensure_guild(active_session, guild_id)
                candidate = FeatureFlag(
                    guild_id=guild_id,
                    feature=feature.value,
                    enabled=enabled,
                    config_json={},
                )
                try:
                    async with active_session.begin_nested():
                        active_session.add(candidate)
                        await active_session.flush()
                    config: dict[str, Any] = {}
                except IntegrityError:
                    row = (await active_session.execute(statement)).one_or_none()
                    if row is None:
                        raise
                    config = dict(row.config_json or {})
            else:
                config = dict(row.config_json or {})
            await active_session.flush()
            return FeatureConfigRecord(guild_id, feature, enabled, config)

    async def set(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        config: dict[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord:
        async with (
            self._lock_for(guild_id, feature),
            _write_session(self.database, session) as active_session,
        ):
            statement = (
                update(FeatureFlag)
                .where(
                    FeatureFlag.guild_id == guild_id,
                    FeatureFlag.feature == feature.value,
                )
                .values(enabled=enabled, config_json=dict(config))
            )
            result = await active_session.execute(statement)
            if not cast(CursorResult[Any], result).rowcount:
                await ensure_guild(active_session, guild_id)
                candidate = FeatureFlag(
                    guild_id=guild_id,
                    feature=feature.value,
                    enabled=enabled,
                    config_json=dict(config),
                )
                try:
                    async with active_session.begin_nested():
                        active_session.add(candidate)
                        await active_session.flush()
                except IntegrityError:
                    await active_session.execute(statement)
            await active_session.flush()
            return FeatureConfigRecord(guild_id, feature, enabled, dict(config))

    async def patch_config(
        self,
        guild_id: int,
        feature: FeatureName,
        values: Mapping[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord:
        async with (
            self._lock_for(guild_id, feature),
            _write_session(self.database, session) as active_session,
        ):
            return await self._patch_config_in_session(
                active_session,
                guild_id,
                feature,
                values,
            )

    async def _patch_config_in_session(
        self,
        active_session: AsyncSession,
        guild_id: int,
        feature: FeatureName,
        values: Mapping[str, Any],
    ) -> FeatureConfigRecord:
        await ensure_guild(active_session, guild_id)
        bind = active_session.get_bind()
        dialect_name = bind.dialect.name if bind is not None else ""

        statement = (
            select(FeatureFlag)
            .where(
                FeatureFlag.guild_id == guild_id,
                FeatureFlag.feature == feature.value,
            )
            .execution_options(populate_existing=True)
        )
        if dialect_name == "postgresql":
            statement = statement.with_for_update()

        model = (await active_session.execute(statement)).scalar_one_or_none()
        if model is None:
            candidate = FeatureFlag(
                guild_id=guild_id,
                feature=feature.value,
                enabled=True,
                config_json=dict(values),
            )
            try:
                async with active_session.begin_nested():
                    active_session.add(candidate)
                    await active_session.flush()
                return self._record(candidate)
            except IntegrityError:
                model = (await active_session.execute(statement)).scalar_one_or_none()
                if model is None:
                    raise

        merged = dict(model.config_json or {})
        merged.update(values)
        model.config_json = merged
        await active_session.flush()
        return self._record(model)
