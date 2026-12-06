from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from marwie_bot.config.resources import RESOURCE_TYPES, FeatureName, ResourceKey, ResourceType
from marwie_bot.features.configuration.schemas import AnalyticsFeatureConfig, MessageLogsConfig
from marwie_bot.features.configuration.service import (
    FeatureConfigRecord,
    FeatureConfigService,
    ResourceService,
)

logger = logging.getLogger(__name__)

SENSITIVE_RESOURCE_KEYS: frozenset[ResourceKey] = frozenset(
    {
        ResourceKey.MODERATION_LOG,
        ResourceKey.MESSAGE_LOG,
        ResourceKey.BOT_LOG,
        ResourceKey.TICKET_PANEL,
        ResourceKey.TICKET_LOGS,
        ResourceKey.TICKET_CATEGORY,
        ResourceKey.ANON_QUESTIONS,
        ResourceKey.ANON_MESSAGES_PANEL,
        ResourceKey.ANON_MESSAGES_SUBMISSIONS,
        ResourceKey.ANON_MESSAGES_AUDIT_LOG,
        ResourceKey.COMPROMISED_ACCOUNT_TRAP,
    }
)


def is_channel_eligible(
    *,
    channel_id: int,
    category_id: int | None,
    is_private_thread: bool,
    everyone_can_view: bool,
    analytics_config: AnalyticsFeatureConfig,
    ignored_log_channel_ids: frozenset[int],
    sensitive_channel_ids: frozenset[int],
    sensitive_category_ids: frozenset[int],
    parent_channel_id: int | None = None,
) -> bool:
    """Evaluate strict default-deny passive telemetry eligibility for a channel or thread."""
    if not analytics_config.passive_enabled:
        return False
    if is_private_thread:
        return False
    if not everyone_can_view:
        return False
    if category_id is not None and category_id in sensitive_category_ids:
        return False

    excluded = analytics_config.excluded_channel_ids
    for candidate_id in (channel_id, parent_channel_id):
        if candidate_id is None:
            continue
        if (
            candidate_id in sensitive_channel_ids
            or candidate_id in ignored_log_channel_ids
            or candidate_id in excluded
        ):
            return False

    if analytics_config.allowlist_mode == "explicit":
        allowed = analytics_config.allowed_channel_ids
        return channel_id in allowed or (
            parent_channel_id is not None and parent_channel_id in allowed
        )
    return analytics_config.allowlist_mode == "public_non_sensitive"


@dataclass(frozen=True, slots=True)
class GuildEligibilitySnapshot:
    """Immutable per-guild telemetry eligibility configuration snapshot."""

    analytics_feature_enabled: bool
    analytics_config: AnalyticsFeatureConfig
    ignored_log_channel_ids: frozenset[int]
    sensitive_channel_ids: frozenset[int]
    sensitive_category_ids: frozenset[int]

    @property
    def passive_active(self) -> bool:
        """Return whether passive telemetry is enabled at both feature and config levels."""
        return self.analytics_feature_enabled and self.analytics_config.passive_enabled

    def is_channel_eligible(
        self,
        *,
        channel_id: int,
        category_id: int | None,
        is_private_thread: bool,
        everyone_can_view: bool,
        parent_channel_id: int | None = None,
    ) -> bool:
        """Check whether a channel or thread is eligible under this guild snapshot."""
        if not self.analytics_feature_enabled:
            return False
        return is_channel_eligible(
            channel_id=channel_id,
            category_id=category_id,
            is_private_thread=is_private_thread,
            everyone_can_view=everyone_can_view,
            analytics_config=self.analytics_config,
            ignored_log_channel_ids=self.ignored_log_channel_ids,
            sensitive_channel_ids=self.sensitive_channel_ids,
            sensitive_category_ids=self.sensitive_category_ids,
            parent_channel_id=parent_channel_id,
        )


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    snapshot: GuildEligibilitySnapshot
    expires_at: float


class ListenerEligibilityCache:
    """Read-only short-TTL per-guild eligibility cache for passive Discord listeners."""

    def __init__(
        self,
        resources: ResourceService,
        features: FeatureConfigService,
        *,
        ttl_seconds: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        protected_channels: Callable[[int], Awaitable[frozenset[int]]] | None = None,
    ) -> None:
        self._resources = resources
        self._protected_channels = protected_channels
        self._features = features
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._clock = clock
        self._cache: dict[int, _CacheEntry] = {}
        self._generations: dict[int, int] = {}
        self._global_generation = 0

    def get_cached(self, guild_id: int) -> GuildEligibilitySnapshot | None:
        """Return a warm unexpired snapshot for ``guild_id``, or ``None``."""
        entry = self._cache.get(guild_id)
        if entry is None:
            return None
        if self._clock() >= entry.expires_at:
            self._cache.pop(guild_id, None)
            return None
        return entry.snapshot

    async def get_or_load(self, guild_id: int) -> GuildEligibilitySnapshot:
        """Return a warm cached snapshot or load and cache a fresh guild snapshot."""
        for _ in range(3):
            cached = self.get_cached(guild_id)
            if cached is not None:
                return cached

            start_global_gen = self._global_generation
            start_guild_gen = self._generations.get(guild_id, 0)
            snapshot = await self._load_snapshot(guild_id)
            if (
                self._global_generation == start_global_gen
                and self._generations.get(guild_id, 0) == start_guild_gen
            ):
                self._cache[guild_id] = _CacheEntry(
                    snapshot=snapshot,
                    expires_at=self._clock() + self._ttl_seconds,
                )
                return snapshot

        # Sustained invalidation leaves no trustworthy snapshot. Fail closed.
        return GuildEligibilitySnapshot(
            analytics_feature_enabled=False,
            analytics_config=AnalyticsFeatureConfig(passive_enabled=False),
            ignored_log_channel_ids=frozenset(),
            sensitive_channel_ids=frozenset(),
            sensitive_category_ids=frozenset(),
        )

    async def _load_feature_records(self, guild_id: int) -> dict[FeatureName, FeatureConfigRecord]:
        list_features = getattr(self._features, "list_for_guild", None)
        if list_features is None:
            analytics, message_logs = await asyncio.gather(
                self._features.get(guild_id, FeatureName.ANALYTICS),
                self._features.get(guild_id, FeatureName.MESSAGE_LOGS),
            )
            return {FeatureName.ANALYTICS: analytics, FeatureName.MESSAGE_LOGS: message_logs}

        parameters = inspect.signature(list_features).parameters
        if "fresh" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        ):
            rows = await list_features(guild_id, fresh=True)
        else:
            rows = await list_features(guild_id)
        return {record.feature: record for record in rows}

    async def _load_snapshot(self, guild_id: int) -> GuildEligibilitySnapshot:
        records, features = await asyncio.gather(
            self._resources.list_for_guild(guild_id),
            self._load_feature_records(guild_id),
        )
        analytics_record = features.get(FeatureName.ANALYTICS)
        message_logs_record = features.get(FeatureName.MESSAGE_LOGS)

        sensitive_channels: set[int] = set()
        if self._protected_channels is not None:
            sensitive_channels.update(await self._protected_channels(guild_id))
        sensitive_categories: set[int] = set()
        for record in records:
            if record.key not in SENSITIVE_RESOURCE_KEYS:
                continue
            if RESOURCE_TYPES[record.key] == ResourceType.CATEGORY:
                sensitive_categories.add(record.discord_id)
            else:
                sensitive_channels.add(record.discord_id)

        try:
            analytics_config = AnalyticsFeatureConfig.from_config(
                analytics_record.config if analytics_record is not None else {}
            )
            message_logs_config = MessageLogsConfig.from_config(
                message_logs_record.config if message_logs_record is not None else {}
            )
        except ValueError as exc:
            logger.warning(
                "Invalid telemetry eligibility configuration for guild %s; failing closed: %s",
                guild_id,
                exc,
            )
            analytics_config = AnalyticsFeatureConfig(passive_enabled=False)
            ignored_log_channel_ids: frozenset[int] = frozenset()
        else:
            ignored_log_channel_ids = frozenset(message_logs_config.ignored_channel_ids)

        return GuildEligibilitySnapshot(
            analytics_feature_enabled=analytics_record is None or analytics_record.enabled,
            analytics_config=analytics_config,
            ignored_log_channel_ids=ignored_log_channel_ids,
            sensitive_channel_ids=frozenset(sensitive_channels),
            sensitive_category_ids=frozenset(sensitive_categories),
        )

    async def is_eligible(
        self,
        guild_id: int,
        *,
        channel_id: int,
        category_id: int | None,
        is_private_thread: bool,
        everyone_can_view: bool,
        parent_channel_id: int | None = None,
    ) -> bool:
        """Evaluate channel or thread eligibility using the guild's cached snapshot."""
        snapshot = await self.get_or_load(guild_id)
        return snapshot.is_channel_eligible(
            channel_id=channel_id,
            category_id=category_id,
            is_private_thread=is_private_thread,
            everyone_can_view=everyone_can_view,
            parent_channel_id=parent_channel_id,
        )

    def invalidate(self, guild_id: int) -> None:
        """Evict the cached snapshot for ``guild_id`` and reject in-flight loads."""
        self._cache.pop(guild_id, None)
        self._generations[guild_id] = self._generations.get(guild_id, 0) + 1

    def invalidate_all(self) -> None:
        """Evict all cached guild snapshots and reject all in-flight loads."""
        self._cache.clear()
        self._global_generation += 1
