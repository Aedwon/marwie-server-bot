from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from marwie_bot.config.resources import RESOURCE_TYPES, FeatureName, ResourceKey, ResourceType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class GuildResourceRecord:
    guild_id: int
    key: ResourceKey
    resource_type: ResourceType
    discord_id: int
    updated_by: int


@dataclass(frozen=True, slots=True)
class FeatureConfigRecord:
    guild_id: int
    feature: FeatureName
    enabled: bool
    config: dict[str, Any]


class ResourceRepository(Protocol):
    async def get(self, guild_id: int, key: ResourceKey) -> GuildResourceRecord | None: ...

    async def list_for_guild(
        self, guild_id: int, *, session: AsyncSession | None = None
    ) -> list[GuildResourceRecord]: ...

    async def set(
        self,
        guild_id: int,
        key: ResourceKey,
        resource_type: ResourceType,
        discord_id: int,
        updated_by: int,
        *,
        session: AsyncSession | None = None,
    ) -> GuildResourceRecord: ...

    async def clear(
        self, guild_id: int, key: ResourceKey, *, session: AsyncSession | None = None
    ) -> bool: ...


class FeatureConfigRepository(Protocol):
    async def get(
        self,
        guild_id: int,
        feature: FeatureName,
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord | None: ...

    async def list_for_guild(
        self,
        guild_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> list[FeatureConfigRecord]: ...

    async def set_enabled(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord: ...

    async def set(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        config: dict[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord: ...

    async def patch_config(
        self,
        guild_id: int,
        feature: FeatureName,
        values: Mapping[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord: ...


class ResourceService:
    def __init__(
        self,
        repository: ResourceRepository,
        *,
        ticket_lock: Callable[[int], asyncio.Lock] | None = None,
    ) -> None:
        self.repository = repository
        self._ticket_lock = ticket_lock

    def _guard(
        self, guild_id: int, key: ResourceKey, session: AsyncSession | None
    ) -> asyncio.Lock | nullcontext[None]:
        if (
            self._ticket_lock is not None
            and session is None
            and (key.value.startswith("ticket_") or key is ResourceKey.MESSAGE_LOG)
        ):
            return self._ticket_lock(guild_id)
        return nullcontext()

    async def get(self, guild_id: int, key: ResourceKey) -> GuildResourceRecord | None:
        return await self.repository.get(guild_id, key)

    async def list_for_guild(
        self, guild_id: int, *, session: AsyncSession | None = None
    ) -> list[GuildResourceRecord]:
        if session is not None:
            return await self.repository.list_for_guild(guild_id, session=session)
        return await self.repository.list_for_guild(guild_id)

    async def set_resource(
        self,
        guild_id: int,
        key: ResourceKey,
        resource_type: ResourceType,
        discord_id: int,
        updated_by: int,
        *,
        session: AsyncSession | None = None,
    ) -> GuildResourceRecord:
        if key is ResourceKey.TICKET_SUPPORT_ROLE and discord_id == guild_id:
            raise ValueError("The ticket support role cannot be @everyone.")
        expected = RESOURCE_TYPES[key]
        if expected != resource_type:
            raise ValueError(f"{key.value} expects a {expected.value} resource")
        async with self._guard(guild_id, key, session):
            return await self.repository.set(
                guild_id=guild_id,
                key=key,
                resource_type=resource_type,
                discord_id=discord_id,
                updated_by=updated_by,
                session=session,
            )

    async def set_channel(
        self,
        guild_id: int,
        key: ResourceKey,
        channel_id: int,
        updated_by: int,
    ) -> GuildResourceRecord:
        return await self.set_resource(guild_id, key, ResourceType.CHANNEL, channel_id, updated_by)

    async def clear(
        self, guild_id: int, key: ResourceKey, *, session: AsyncSession | None = None
    ) -> bool:
        async with self._guard(guild_id, key, session):
            return await self.repository.clear(guild_id, key, session=session)


class FeatureConfigService:
    def __init__(
        self,
        repository: FeatureConfigRepository,
        *,
        ticket_lock: Callable[[int], asyncio.Lock] | None = None,
    ) -> None:
        self.repository = repository
        self._ticket_lock = ticket_lock
        self._load_tasks: dict[int, asyncio.Task[list[FeatureConfigRecord]]] = {}

    def _guard(
        self, guild_id: int, feature: FeatureName, session: AsyncSession | None
    ) -> asyncio.Lock | nullcontext[None]:
        if self._ticket_lock is not None and session is None and feature is FeatureName.TICKETS:
            return self._ticket_lock(guild_id)
        return nullcontext()

    async def _persisted_for_guild(self, guild_id: int) -> list[FeatureConfigRecord]:
        task = self._load_tasks.get(guild_id)
        if task is None:
            task = asyncio.create_task(self.repository.list_for_guild(guild_id))
            self._load_tasks[guild_id] = task
        try:
            return await task
        finally:
            if self._load_tasks.get(guild_id) is task:
                self._load_tasks.pop(guild_id, None)

    async def get(
        self,
        guild_id: int,
        feature: FeatureName,
        *,
        default_enabled: bool = True,
        session: AsyncSession | None = None,
        fresh: bool = False,
    ) -> FeatureConfigRecord:
        if session is not None or fresh:
            record = await self.repository.get(guild_id, feature, session=session)
            if record is not None:
                return record
            return FeatureConfigRecord(guild_id, feature, default_enabled, {})
        for record in await self._persisted_for_guild(guild_id):
            if record.feature is feature:
                return record
        return FeatureConfigRecord(guild_id, feature, default_enabled, {})

    async def list_for_guild(
        self,
        guild_id: int,
        *,
        session: AsyncSession | None = None,
        fresh: bool = False,
    ) -> list[FeatureConfigRecord]:
        if session is not None or fresh:
            rows = await self.repository.list_for_guild(guild_id, session=session)
        else:
            rows = await self._persisted_for_guild(guild_id)
        persisted = {record.feature: record for record in rows}
        return [
            persisted.get(feature, FeatureConfigRecord(guild_id, feature, True, {}))
            for feature in FeatureName
        ]

    async def is_enabled(
        self,
        guild_id: int,
        feature: FeatureName,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        return (await self.get(guild_id, feature, session=session)).enabled

    async def set_enabled(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord:
        async with self._guard(guild_id, feature, session):
            record = await self.repository.set_enabled(guild_id, feature, enabled, session=session)
            self._load_tasks.pop(guild_id, None)
            return record

    async def update_config(
        self,
        guild_id: int,
        feature: FeatureName,
        values: Mapping[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> FeatureConfigRecord:
        async with self._guard(guild_id, feature, session):
            record = await self.repository.patch_config(guild_id, feature, values, session=session)
            self._load_tasks.pop(guild_id, None)
            return record
