from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.config.resources import RESOURCE_TYPES, FeatureName, ResourceKey, ResourceType
from marwie_bot.db.base import Base
from marwie_bot.db.migrations import PROJECT_ROOT, upgrade_database
from marwie_bot.db.registry import load_all_models
from marwie_bot.db.session import Database, normalize_database_url
from marwie_bot.features.analytics.telemetry_collector import (
    PASSIVE_METRIC_FAMILIES,
    TELEMETRY_HEARTBEAT_JOB_KEY,
    TelemetryCollector,
)
from marwie_bot.features.analytics.telemetry_filter import (
    SENSITIVE_RESOURCE_KEYS,
    GuildEligibilitySnapshot,
    ListenerEligibilityCache,
    is_channel_eligible,
)
from marwie_bot.features.analytics.telemetry_models import (
    GuildActivityDaily,
    GuildActivityHourly,
    TelemetryCoverage,
)
from marwie_bot.features.analytics.telemetry_repository import (
    CoverageWindowRow,
    HourlyActivityDelta,
    SQLAlchemyTelemetryRepository,
    summarize_coverage,
    truncate_to_utc_day,
    truncate_to_utc_hour,
)
from marwie_bot.features.configuration.schemas import AnalyticsFeatureConfig
from marwie_bot.features.configuration.service import (
    FeatureConfigRecord,
    FeatureConfigService,
    GuildResourceRecord,
    ResourceService,
)

_TELEMETRY_TABLES: dict[str, set[str]] = {
    "guild_activity_hourly": {
        "guild_id",
        "bucket_start",
        "human_messages",
        "voice_member_minutes",
        "updated_at",
    },
    "guild_activity_daily": {
        "guild_id",
        "bucket_day",
        "human_messages",
        "voice_member_minutes",
        "hours_covered",
        "updated_at",
    },
    "telemetry_coverage": {
        "id",
        "guild_id",
        "metric_family",
        "window_start",
        "window_end",
        "status",
        "dropped_events",
        "detail",
    },
}

_FORBIDDEN_PRIVACY_AND_UNRENDERED_COLUMNS: frozenset[str] = frozenset(
    {
        "user_id",
        "author_id",
        "content",
        "message_id",
        "channel_id",
        "peak_voice_members",
        "member_count_sample",
    }
)


async def _run_alembic(database_url: str, action: str, revision: str) -> None:
    normalized = normalize_database_url(database_url)
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["explicit_database_url"] = normalized
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", normalized.replace("%", "%%"))
    if action == "upgrade":
        await asyncio.to_thread(command.upgrade, config, revision)
    elif action == "downgrade":
        await asyncio.to_thread(command.downgrade, config, revision)
    else:
        raise ValueError(f"Unsupported alembic action: {action}")


def _sqlite_tables(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
        ).fetchall()
    return {str(row[0]) for row in rows}


def _sqlite_table_columns(db_path: Path, table_name: str) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return {str(row[1]) for row in rows}


def _sqlite_table_indexes(db_path: Path, table_name: str) -> dict[str, list[str]]:
    with sqlite3.connect(db_path) as conn:
        index_rows = conn.execute(f'PRAGMA index_list("{table_name}")').fetchall()
        indexes: dict[str, list[str]] = {}
        for row in index_rows:
            index_name = str(row[1])
            col_rows = conn.execute(f'PRAGMA index_info("{index_name}")').fetchall()
            indexes[index_name] = [
                str(col[2]) for col in sorted(col_rows, key=lambda item: item[0])
            ]
    return indexes


async def test_passive_telemetry_fresh_migration_to_head(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry_fresh.db"
    await upgrade_database(f"sqlite:///{db_path}")

    with sqlite3.connect(db_path) as conn:
        version_rows = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    assert len(version_rows) == 1
    assert version_rows[0][0] >= "20261119_0010"

    db_tables = _sqlite_tables(db_path)
    for table_name, expected_columns in _TELEMETRY_TABLES.items():
        assert table_name in db_tables
        assert _sqlite_table_columns(db_path, table_name) == expected_columns

    coverage_indexes = _sqlite_table_indexes(db_path, "telemetry_coverage")
    assert coverage_indexes.get("ix_telemetry_coverage_guild_family_start") == [
        "guild_id",
        "metric_family",
        "window_start",
    ]


async def test_passive_telemetry_upgrade_downgrade_reupgrade_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry_roundtrip.db"
    db_url = f"sqlite:///{db_path}"

    await _run_alembic(db_url, "upgrade", "20261119_0009")
    tables_0009 = _sqlite_tables(db_path)
    assert set(_TELEMETRY_TABLES).isdisjoint(tables_0009)

    await _run_alembic(db_url, "upgrade", "20261119_0010")
    tables_0010 = _sqlite_tables(db_path)
    for table_name, expected_columns in _TELEMETRY_TABLES.items():
        assert table_name in tables_0010
        assert _sqlite_table_columns(db_path, table_name) == expected_columns
    assert "ix_telemetry_coverage_guild_family_start" in _sqlite_table_indexes(
        db_path, "telemetry_coverage"
    )

    await _run_alembic(db_url, "downgrade", "20261119_0009")
    tables_after_downgrade = _sqlite_tables(db_path)
    assert set(_TELEMETRY_TABLES).isdisjoint(tables_after_downgrade)

    await _run_alembic(db_url, "upgrade", "20261119_0010")
    tables_reupgraded = _sqlite_tables(db_path)
    for table_name, expected_columns in _TELEMETRY_TABLES.items():
        assert table_name in tables_reupgraded
        assert _sqlite_table_columns(db_path, table_name) == expected_columns
    assert "ix_telemetry_coverage_guild_family_start" in _sqlite_table_indexes(
        db_path, "telemetry_coverage"
    )


async def test_passive_telemetry_privacy_schema_has_no_pii_or_unrendered_columns(
    tmp_path: Path,
) -> None:
    load_all_models()
    orm_models = (GuildActivityHourly, GuildActivityDaily, TelemetryCoverage)
    for model in orm_models:
        table_name = model.__tablename__
        assert table_name in Base.metadata.tables
        orm_columns = {col.name for col in Base.metadata.tables[table_name].columns}
        assert orm_columns == _TELEMETRY_TABLES[table_name]
        assert orm_columns.isdisjoint(_FORBIDDEN_PRIVACY_AND_UNRENDERED_COLUMNS)

    db_path = tmp_path / "telemetry_privacy.db"
    await upgrade_database(f"sqlite:///{db_path}")
    for table_name, expected_columns in _TELEMETRY_TABLES.items():
        db_columns = _sqlite_table_columns(db_path, table_name)
        assert db_columns == expected_columns
        assert db_columns.isdisjoint(_FORBIDDEN_PRIVACY_AND_UNRENDERED_COLUMNS)


class _FakeResourceRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[int, ResourceKey], GuildResourceRecord] = {}
        self.list_calls: list[int] = []
        self.load_started: asyncio.Event | None = None
        self.load_release: asyncio.Event | None = None

    async def get(self, guild_id: int, key: ResourceKey) -> GuildResourceRecord | None:
        return self.items.get((guild_id, key))

    async def list_for_guild(
        self, guild_id: int, *, session: AsyncSession | None = None
    ) -> list[GuildResourceRecord]:
        self.list_calls.append(guild_id)
        if self.load_started is not None:
            self.load_started.set()
        if self.load_release is not None:
            await self.load_release.wait()
        return [record for (gid, _), record in self.items.items() if gid == guild_id]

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
        record = GuildResourceRecord(
            guild_id=guild_id,
            key=key,
            resource_type=resource_type,
            discord_id=discord_id,
            updated_by=updated_by,
        )
        self.items[(guild_id, key)] = record
        return record

    async def clear(
        self, guild_id: int, key: ResourceKey, *, session: AsyncSession | None = None
    ) -> bool:
        return self.items.pop((guild_id, key), None) is not None


class _FakeFeatureConfigRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[int, FeatureName], FeatureConfigRecord] = {}
        self.list_calls: list[int] = []

    async def get(
        self,
        guild_id: int,
        feature: FeatureName,
        *,
        session: Any = None,
    ) -> FeatureConfigRecord | None:
        del session
        return self.items.get((guild_id, feature))

    async def list_for_guild(
        self,
        guild_id: int,
        *,
        session: Any = None,
    ) -> list[FeatureConfigRecord]:
        del session
        self.list_calls.append(guild_id)
        return [record for (gid, _), record in self.items.items() if gid == guild_id]

    async def set_enabled(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        *,
        session: Any = None,
    ) -> FeatureConfigRecord:
        del session
        existing = self.items.get((guild_id, feature))
        config = dict(existing.config) if existing else {}
        record = FeatureConfigRecord(guild_id, feature, enabled, config)
        self.items[(guild_id, feature)] = record
        return record

    async def set(
        self,
        guild_id: int,
        feature: FeatureName,
        enabled: bool,
        config: dict[str, Any],
        *,
        session: Any = None,
    ) -> FeatureConfigRecord:
        del session
        record = FeatureConfigRecord(guild_id, feature, enabled, dict(config))
        self.items[(guild_id, feature)] = record
        return record

    async def patch_config(
        self,
        guild_id: int,
        feature: FeatureName,
        values: Mapping[str, Any],
        *,
        session: Any = None,
    ) -> FeatureConfigRecord:
        del session
        existing = self.items.get((guild_id, feature))
        enabled = existing.enabled if existing else True
        config = dict(existing.config) if existing else {}
        config.update(values)
        record = FeatureConfigRecord(guild_id, feature, enabled, config)
        self.items[(guild_id, feature)] = record
        return record


_SENSITIVE_CHANNEL_KEYS = tuple(
    key
    for key in (
        ResourceKey.MODERATION_LOG,
        ResourceKey.MESSAGE_LOG,
        ResourceKey.BOT_LOG,
        ResourceKey.TICKET_PANEL,
        ResourceKey.TICKET_LOGS,
        ResourceKey.ANON_QUESTIONS,
        ResourceKey.ANON_MESSAGES_PANEL,
        ResourceKey.ANON_MESSAGES_SUBMISSIONS,
        ResourceKey.ANON_MESSAGES_AUDIT_LOG,
        ResourceKey.COMPROMISED_ACCOUNT_TRAP,
    )
)


def test_filter_sensitive_resource_keys_complete() -> None:
    expected = frozenset(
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
    assert expected == SENSITIVE_RESOURCE_KEYS


@pytest.mark.parametrize("mode", ["explicit", "public_non_sensitive"])
def test_filter_passive_disabled_always_denies(mode: str) -> None:
    config = AnalyticsFeatureConfig(
        passive_enabled=False,
        allowlist_mode=mode,  # type: ignore[arg-type]
        allowed_channel_ids=(100,),
    )
    assert not is_channel_eligible(
        channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )


@pytest.mark.parametrize("mode", ["explicit", "public_non_sensitive"])
def test_filter_private_thread_always_denied_even_with_public_allowlisted_parent(
    mode: str,
) -> None:
    config = AnalyticsFeatureConfig(
        passive_enabled=True,
        allowlist_mode=mode,  # type: ignore[arg-type]
        allowed_channel_ids=(100, 200),
    )
    assert not is_channel_eligible(
        channel_id=200,
        parent_channel_id=100,
        category_id=None,
        is_private_thread=True,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )


@pytest.mark.parametrize("sensitive_key", _SENSITIVE_CHANNEL_KEYS)
async def test_filter_every_sensitive_channel_resource_always_denied_even_if_allowlisted(
    sensitive_key: ResourceKey,
) -> None:
    resource_repo = _FakeResourceRepository()
    feature_repo = _FakeFeatureConfigRepository()
    guild_id = 42
    sensitive_channel_id = 9001
    await resource_repo.set(
        guild_id,
        sensitive_key,
        RESOURCE_TYPES[sensitive_key],
        sensitive_channel_id,
        updated_by=1,
    )
    await feature_repo.set(
        guild_id,
        FeatureName.ANALYTICS,
        True,
        {
            "passive_enabled": True,
            "allowlist_mode": "explicit",
            "allowed_channel_ids": [sensitive_channel_id],
        },
    )
    cache = ListenerEligibilityCache(
        ResourceService(resource_repo),
        FeatureConfigService(feature_repo),
    )
    assert not await cache.is_eligible(
        guild_id,
        channel_id=sensitive_channel_id,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )


async def test_filter_ticket_category_channel_always_denied_even_if_allowlisted() -> None:
    resource_repo = _FakeResourceRepository()
    feature_repo = _FakeFeatureConfigRepository()
    guild_id = 42
    ticket_category_id = 777
    channel_id = 888
    await resource_repo.set(
        guild_id,
        ResourceKey.TICKET_CATEGORY,
        ResourceType.CATEGORY,
        ticket_category_id,
        updated_by=1,
    )
    await feature_repo.set(
        guild_id,
        FeatureName.ANALYTICS,
        True,
        {
            "passive_enabled": True,
            "allowlist_mode": "explicit",
            "allowed_channel_ids": [channel_id],
        },
    )
    cache = ListenerEligibilityCache(
        ResourceService(resource_repo),
        FeatureConfigService(feature_repo),
    )
    assert not await cache.is_eligible(
        guild_id,
        channel_id=channel_id,
        category_id=ticket_category_id,
        is_private_thread=False,
        everyone_can_view=True,
    )


@pytest.mark.parametrize("mode", ["explicit", "public_non_sensitive"])
def test_filter_ignored_and_excluded_channels_always_denied(mode: str) -> None:
    config = AnalyticsFeatureConfig(
        passive_enabled=True,
        allowlist_mode=mode,  # type: ignore[arg-type]
        allowed_channel_ids=(101, 102, 103),
        excluded_channel_ids=(102,),
    )
    assert not is_channel_eligible(
        channel_id=101,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset({101}),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )
    assert not is_channel_eligible(
        channel_id=102,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )
    assert is_channel_eligible(
        channel_id=103,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset({101}),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )


def test_filter_thread_parent_exclusions_and_allowlist_inheritance() -> None:
    config = AnalyticsFeatureConfig(
        passive_enabled=True,
        allowlist_mode="explicit",
        allowed_channel_ids=(100, 301, 302, 303),
        excluded_channel_ids=(202,),
    )
    # Public thread under an allowlisted public parent is eligible.
    assert is_channel_eligible(
        channel_id=999,
        parent_channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset({201}),
        sensitive_channel_ids=frozenset({200}),
        sensitive_category_ids=frozenset(),
    )
    # Thread whose parent is sensitive, ignored, or excluded is denied even if thread is allowlisted.
    assert not is_channel_eligible(
        channel_id=301,
        parent_channel_id=200,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset({201}),
        sensitive_channel_ids=frozenset({200}),
        sensitive_category_ids=frozenset(),
    )
    assert not is_channel_eligible(
        channel_id=302,
        parent_channel_id=201,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset({201}),
        sensitive_channel_ids=frozenset({200}),
        sensitive_category_ids=frozenset(),
    )
    assert not is_channel_eligible(
        channel_id=303,
        parent_channel_id=202,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=config,
        ignored_log_channel_ids=frozenset({201}),
        sensitive_channel_ids=frozenset({200}),
        sensitive_category_ids=frozenset(),
    )


def test_filter_explicit_and_public_non_sensitive_modes_enforce_everyone_can_view() -> None:
    explicit_cfg = AnalyticsFeatureConfig(
        passive_enabled=True,
        allowlist_mode="explicit",
        allowed_channel_ids=(100,),
    )
    assert is_channel_eligible(
        channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=explicit_cfg,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )
    # Private channel cannot be counted even if placed in allowed_channel_ids.
    assert not is_channel_eligible(
        channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=False,
        analytics_config=explicit_cfg,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )
    # Public channel not in allowed_channel_ids is denied in explicit mode.
    assert not is_channel_eligible(
        channel_id=101,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=explicit_cfg,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )

    public_cfg = AnalyticsFeatureConfig(
        passive_enabled=True,
        allowlist_mode="public_non_sensitive",
    )
    assert is_channel_eligible(
        channel_id=101,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
        analytics_config=public_cfg,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )
    assert not is_channel_eligible(
        channel_id=101,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=False,
        analytics_config=public_cfg,
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )


async def test_filter_cache_ttl_invalidation_and_snapshot_behavior() -> None:
    resource_repo = _FakeResourceRepository()
    feature_repo = _FakeFeatureConfigRepository()
    guild_1 = 10
    guild_2 = 20
    await resource_repo.set(
        guild_1,
        ResourceKey.ANNOUNCEMENTS,
        ResourceType.CHANNEL,
        500,
        updated_by=1,
    )
    await resource_repo.set(
        guild_1,
        ResourceKey.MODERATION_LOG,
        ResourceType.CHANNEL,
        501,
        updated_by=1,
    )
    await feature_repo.set(
        guild_1,
        FeatureName.ANALYTICS,
        True,
        {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
    )
    await feature_repo.set(
        guild_1,
        FeatureName.MESSAGE_LOGS,
        True,
        {"ignored_channel_ids": [502]},
    )
    await feature_repo.set(
        guild_2,
        FeatureName.ANALYTICS,
        True,
        {"passive_enabled": True, "allowlist_mode": "explicit", "allowed_channel_ids": [600]},
    )

    now = [100.0]
    cache = ListenerEligibilityCache(
        ResourceService(resource_repo),
        FeatureConfigService(feature_repo),
        ttl_seconds=15.0,
        clock=lambda: now[0],
    )

    assert cache.get_cached(guild_1) is None

    snap_1 = await cache.get_or_load(guild_1)
    assert isinstance(snap_1, GuildEligibilitySnapshot)
    assert snap_1.passive_active is True
    assert snap_1.sensitive_channel_ids == frozenset({501})
    assert snap_1.ignored_log_channel_ids == frozenset({502})
    assert len(resource_repo.list_calls) == 1
    assert len(feature_repo.list_calls) == 1

    # Warm hit within TTL does not query services again.
    now[0] = 114.9
    assert cache.get_cached(guild_1) is snap_1
    assert await cache.is_eligible(
        guild_1,
        channel_id=500,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )
    assert not await cache.is_eligible(
        guild_1,
        channel_id=501,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )
    assert not await cache.is_eligible(
        guild_1,
        channel_id=502,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )
    assert len(resource_repo.list_calls) == 1
    assert len(feature_repo.list_calls) == 1

    # Expiry after TTL triggers fresh load.
    now[0] = 115.0
    assert cache.get_cached(guild_1) is None
    await cache.get_or_load(guild_1)
    assert len(resource_repo.list_calls) == 2
    assert len(feature_repo.list_calls) == 2

    # Load guild_2 and invalidate only guild_1.
    await cache.get_or_load(guild_2)
    assert cache.get_cached(guild_2) is not None
    cache.invalidate(guild_1)
    assert cache.get_cached(guild_1) is None
    assert cache.get_cached(guild_2) is not None

    await cache.get_or_load(guild_1)
    assert len(resource_repo.list_calls) == 4  # +1 for guild_2, +1 for guild_1 reload

    # invalidate_all clears all guilds.
    cache.invalidate_all()
    assert cache.get_cached(guild_1) is None
    assert cache.get_cached(guild_2) is None


async def test_filter_cache_fails_closed_when_feature_disabled_or_config_invalid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resource_repo = _FakeResourceRepository()
    feature_repo = _FakeFeatureConfigRepository()

    # Case 1: FeatureName.ANALYTICS disabled -> fail closed even if passive_enabled=True in JSON.
    await feature_repo.set(
        1,
        FeatureName.ANALYTICS,
        False,
        {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
    )
    # Case 2: Invalid AnalyticsFeatureConfig -> fail closed with warning.
    await feature_repo.set(
        2,
        FeatureName.ANALYTICS,
        True,
        {"passive_enabled": "not-a-bool", "allowlist_mode": "public_non_sensitive"},
    )
    # Case 3: Invalid MessageLogsConfig -> fail closed with warning.
    await feature_repo.set(
        3,
        FeatureName.ANALYTICS,
        True,
        {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
    )
    await feature_repo.set(
        3,
        FeatureName.MESSAGE_LOGS,
        True,
        {"ignored_channel_ids": "bad-type"},
    )

    cache = ListenerEligibilityCache(
        ResourceService(resource_repo),
        FeatureConfigService(feature_repo),
    )

    snap_1 = await cache.get_or_load(1)
    assert snap_1.analytics_feature_enabled is False
    assert snap_1.passive_active is False
    assert not snap_1.is_channel_eligible(
        channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )

    with caplog.at_level("WARNING"):
        snap_2 = await cache.get_or_load(2)
        snap_3 = await cache.get_or_load(3)

    assert snap_2.passive_active is False
    assert not snap_2.is_channel_eligible(
        channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )
    assert snap_3.passive_active is False
    assert not snap_3.is_channel_eligible(
        channel_id=100,
        category_id=None,
        is_private_thread=False,
        everyone_can_view=True,
    )
    assert len(caplog.records) >= 2


async def test_filter_cache_inflight_invalidation_and_cancellation_do_not_store_stale_state() -> (
    None
):
    resource_repo = _FakeResourceRepository()
    feature_repo = _FakeFeatureConfigRepository()
    guild_id = 77
    await feature_repo.set(
        guild_id,
        FeatureName.ANALYTICS,
        True,
        {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
    )

    cache = ListenerEligibilityCache(
        ResourceService(resource_repo),
        FeatureConfigService(feature_repo),
    )

    for invalidate in (lambda: cache.invalidate(guild_id), cache.invalidate_all):
        resource_repo.load_started = asyncio.Event()
        resource_repo.load_release = asyncio.Event()
        load_task = asyncio.create_task(cache.get_or_load(guild_id))
        await resource_repo.load_started.wait()
        await asyncio.sleep(0)  # Feature reads finish while the resource read is blocked.
        await feature_repo.set(guild_id, FeatureName.ANALYTICS, True, {"passive_enabled": False})
        invalidate()
        resource_repo.load_release.set()
        snapshot = await load_task
        assert not snapshot.passive_active
        assert cache.get_cached(guild_id) is snapshot
        await feature_repo.set(
            guild_id,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
        )
        cache.invalidate(guild_id)

    # Cancelled in-flight load leaves cache empty.
    resource_repo.load_started = asyncio.Event()
    resource_repo.load_release = asyncio.Event()
    cancelled_task = asyncio.create_task(cache.get_or_load(guild_id))
    await resource_repo.load_started.wait()
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_task
    assert cache.get_cached(guild_id) is None


@pytest.mark.parametrize("write_path", ["repository", "update_config", "set_enabled"])
async def test_filter_cache_refresh_bypasses_inflight_pre_write_feature_read(
    monkeypatch: pytest.MonkeyPatch, write_path: str
) -> None:
    feature_repo = _FakeFeatureConfigRepository()
    features = FeatureConfigService(feature_repo)
    cache = ListenerEligibilityCache(ResourceService(_FakeResourceRepository()), features)
    guild_id = 78
    await feature_repo.set(guild_id, FeatureName.ANALYTICS, True, {"passive_enabled": True})

    read_started = asyncio.Event()
    release_old_read = asyncio.Event()
    original_list = feature_repo.list_for_guild

    async def pause_first_feature_read(
        guild_id: int, *, session: AsyncSession | None = None
    ) -> list[FeatureConfigRecord]:
        records = await original_list(guild_id, session=session)
        if not read_started.is_set():
            read_started.set()
            await release_old_read.wait()
        return records

    monkeypatch.setattr(feature_repo, "list_for_guild", pause_first_feature_read)
    old_read = asyncio.create_task(features.get(guild_id, FeatureName.ANALYTICS))
    refresh = None
    current_read = None
    try:
        await asyncio.wait_for(read_started.wait(), timeout=2)
        if write_path == "repository":
            await feature_repo.patch_config(
                guild_id, FeatureName.ANALYTICS, {"passive_enabled": False}
            )
        elif write_path == "update_config":
            await features.update_config(
                guild_id, FeatureName.ANALYTICS, {"passive_enabled": False}
            )
        else:
            await features.set_enabled(guild_id, FeatureName.ANALYTICS, False)
        cache.invalidate(guild_id)

        refresh = asyncio.create_task(cache.get_or_load(guild_id))
        snapshot = await asyncio.wait_for(asyncio.shield(refresh), timeout=2)
        assert not snapshot.passive_active

        current_read = asyncio.create_task(
            features.get(guild_id, FeatureName.ANALYTICS, fresh=write_path == "repository")
        )
        current = await asyncio.wait_for(asyncio.shield(current_read), timeout=2)
        if write_path == "set_enabled":
            assert current.enabled is False
        else:
            assert current.config["passive_enabled"] is False
        assert not old_read.done()
    finally:
        release_old_read.set()
        if refresh is not None:
            await refresh
        if current_read is not None:
            await current_read
        original = await old_read

    assert original.enabled
    assert original.config["passive_enabled"] is True


@pytest.mark.parametrize("use_list", [False, True])
async def test_filter_cache_accepts_legacy_feature_readers(use_list: bool) -> None:
    from types import SimpleNamespace

    guild_id = 79
    analytics = FeatureConfigRecord(
        guild_id, FeatureName.ANALYTICS, True, {"passive_enabled": True}
    )
    message_logs = FeatureConfigRecord(
        guild_id, FeatureName.MESSAGE_LOGS, True, {"ignored_channel_ids": [456]}
    )
    records = {record.feature: record for record in (analytics, message_logs)}

    async def get(_guild_id: int, feature: FeatureName) -> SimpleNamespace:
        record = records[feature]
        return SimpleNamespace(enabled=record.enabled, config=record.config)

    async def list_for_guild(_guild_id: int) -> list[FeatureConfigRecord]:
        return list(records.values())

    features = (
        SimpleNamespace(list_for_guild=list_for_guild) if use_list else SimpleNamespace(get=get)
    )
    cache = ListenerEligibilityCache(
        ResourceService(_FakeResourceRepository()),
        features,  # type: ignore[arg-type]
    )
    snapshot = await cache.get_or_load(guild_id)
    assert snapshot.passive_active
    assert snapshot.ignored_log_channel_ids == frozenset({456})


async def _open_migrated_telemetry_repo(
    tmp_path: Path,
    filename: str = "telemetry_repo.db",
) -> tuple[Database, SQLAlchemyTelemetryRepository]:
    db_path = tmp_path / filename
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    return database, SQLAlchemyTelemetryRepository(database)


def test_repository_truncate_helpers_normalize_offset_and_naive_datetimes() -> None:
    plus_two = timezone(timedelta(hours=2))
    aware_value = datetime(2026, 11, 19, 1, 45, 30, 123456, tzinfo=plus_two)
    assert truncate_to_utc_hour(aware_value) == datetime(2026, 11, 18, 23, 0, tzinfo=UTC)
    assert truncate_to_utc_day(aware_value) == datetime(2026, 11, 18, 0, 0, tzinfo=UTC)

    naive_value = datetime(2026, 11, 19, 14, 22, 10)  # noqa: DTZ001
    assert truncate_to_utc_hour(naive_value) == datetime(2026, 11, 19, 14, 0, tzinfo=UTC)
    assert truncate_to_utc_day(naive_value) == datetime(2026, 11, 19, 0, 0, tzinfo=UTC)


async def test_repository_flush_hourly_deltas_accumulates_and_keeps_updated_at_monotonic(
    tmp_path: Path,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "flush_deltas.db")
    try:
        guild_id = 101
        hour_10 = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
        t1 = datetime(2026, 11, 19, 10, 15, tzinfo=UTC)
        t2 = datetime(2026, 11, 19, 10, 30, tzinfo=UTC)
        t_earlier = datetime(2026, 11, 19, 10, 5, tzinfo=UTC)

        # Coalesces duplicates within a single batch, truncates to hour, and skips zero deltas.
        upserted = await repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(guild_id, hour_10 + timedelta(minutes=12), human_messages=3),
                HourlyActivityDelta(
                    guild_id,
                    hour_10 + timedelta(minutes=45),
                    human_messages=2,
                    voice_member_minutes=7,
                ),
                HourlyActivityDelta(guild_id, hour_10 + timedelta(hours=1), 0, 0),
            ],
            now=t1,
        )
        assert upserted == 1

        # Second flush on the same (guild_id, bucket_start) adds counts atomically.
        upserted_2 = await repo.flush_hourly_deltas(
            [HourlyActivityDelta(guild_id, hour_10, human_messages=4, voice_member_minutes=5)],
            now=t2,
        )
        assert upserted_2 == 1

        # Out-of-order older `now` still adds counts while preserving monotonic updated_at == t2.
        upserted_3 = await repo.flush_hourly_deltas(
            [HourlyActivityDelta(guild_id, hour_10, human_messages=1, voice_member_minutes=2)],
            now=t_earlier,
        )
        assert upserted_3 == 1

        rows = await repo.hourly_series(guild_id, hour_10, hour_10 + timedelta(hours=2))
        assert len(rows) == 1
        row = rows[0]
        assert row.guild_id == guild_id
        assert row.bucket_start == hour_10
        assert row.human_messages == 10
        assert row.voice_member_minutes == 14
        assert row.updated_at == t2

        # Negative counts are rejected without touching the database.
        with pytest.raises(ValueError, match="non-negative"):
            await repo.flush_hourly_deltas(
                [HourlyActivityDelta(guild_id, hour_10, human_messages=-1)],
                now=t2,
            )
    finally:
        await database.close()


async def test_repository_extend_healthy_coverage_coalesces_and_splits_on_gap(
    tmp_path: Path,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "extend_coverage.db")
    try:
        guild_id = 202
        base = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)

        # Zero/negative span is a no-op.
        await repo.extend_healthy_coverage(guild_id, "messages", base, base)
        assert (
            await repo.coverage_windows(guild_id, "messages", base, base + timedelta(hours=1)) == []
        )

        # Contiguous and overlapping healthy spans coalesce into a single row.
        await repo.extend_healthy_coverage(guild_id, "messages", base, base + timedelta(minutes=15))
        await repo.extend_healthy_coverage(
            guild_id, "messages", base + timedelta(minutes=15), base + timedelta(minutes=30)
        )
        await repo.extend_healthy_coverage(
            guild_id, "messages", base + timedelta(minutes=20), base + timedelta(minutes=45)
        )

        windows = await repo.coverage_windows(
            guild_id, "messages", base - timedelta(hours=1), base + timedelta(hours=2)
        )
        assert len(windows) == 1
        assert windows[0].status == "healthy"
        assert windows[0].window_start == base
        assert windows[0].window_end == base + timedelta(minutes=45)

        # Intervening downtime_gap forces a new healthy row afterward.
        gap_start = base + timedelta(minutes=45)
        gap_end = base + timedelta(minutes=60)
        await repo.record_coverage(
            guild_id,
            "messages",
            gap_start,
            gap_end,
            "downtime_gap",
            detail="x" * 250,
        )
        await repo.extend_healthy_coverage(
            guild_id, "messages", gap_end, gap_end + timedelta(minutes=20)
        )

        windows_after = await repo.coverage_windows(
            guild_id, "messages", base - timedelta(hours=1), base + timedelta(hours=3)
        )
        assert [w.status for w in windows_after] == ["healthy", "downtime_gap", "healthy"]
        assert windows_after[1].detail is not None
        assert len(windows_after[1].detail) == 200
        assert windows_after[2].window_start == gap_end
        assert windows_after[2].window_end == gap_end + timedelta(minutes=20)

        with pytest.raises(ValueError, match="Unsupported coverage status"):
            await repo.record_coverage(guild_id, "messages", base, base, "bogus")
        with pytest.raises(ValueError, match="non-negative"):
            await repo.record_coverage(
                guild_id, "messages", base, base, "degraded_drops", dropped_events=-1
            )
        with pytest.raises(ValueError, match="window_end"):
            await repo.record_coverage(
                guild_id, "messages", base + timedelta(minutes=1), base, "degraded_drops"
            )
    finally:
        await database.close()


async def test_repository_rollup_and_prune_complete_days_and_retains_boundary_day(
    tmp_path: Path,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "rollup_prune.db")
    try:
        guild_id = 303
        now = datetime(2026, 11, 19, 15, 30, tzinfo=UTC)
        today_midnight = truncate_to_utc_day(now)
        cutoff_midnight = today_midnight - timedelta(days=90)
        daily_cutoff_midnight = today_midnight - timedelta(days=365)

        old_day = cutoff_midnight - timedelta(days=1)
        boundary_day = cutoff_midnight

        # Two hours in old_day (strictly < cutoff_midnight) -> rolled up and deleted from hourly.
        # Two hours in boundary_day (>= cutoff_midnight) -> MUST remain in hourly.
        await repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(guild_id, old_day + timedelta(hours=2), 11, 20),
                HourlyActivityDelta(guild_id, old_day + timedelta(hours=23), 9, 15),
                HourlyActivityDelta(guild_id, boundary_day, 5, 10),
                HourlyActivityDelta(guild_id, boundary_day + timedelta(hours=6), 7, 12),
            ],
            now=now,
        )

        # Pre-seed an ancient daily row (< 365 days) and a boundary daily row (== 365 days).
        ancient_day = daily_cutoff_midnight - timedelta(days=1)
        async with database.unit_of_work() as session:
            session.add_all(
                [
                    GuildActivityDaily(
                        guild_id=guild_id,
                        bucket_day=ancient_day,
                        human_messages=50,
                        voice_member_minutes=100,
                        hours_covered=24,
                        updated_at=now,
                    ),
                    GuildActivityDaily(
                        guild_id=guild_id,
                        bucket_day=daily_cutoff_midnight,
                        human_messages=60,
                        voice_member_minutes=120,
                        hours_covered=24,
                        updated_at=now,
                    ),
                ]
            )

        # Coverage older than daily cutoff is pruned; coverage ending at or after cutoff stays.
        await repo.record_coverage(
            guild_id,
            "messages",
            ancient_day,
            ancient_day + timedelta(hours=12),
            "healthy",
        )
        await repo.record_coverage(
            guild_id,
            "messages",
            daily_cutoff_midnight,
            daily_cutoff_midnight + timedelta(hours=12),
            "healthy",
        )

        rolled_up, pruned_daily = await repo.rollup_and_prune(now)
        assert rolled_up == 2
        assert pruned_daily == 1

        # Old day hours gone; boundary day hours untouched in hourly table.
        remaining_hourly = await repo.hourly_series(
            guild_id, old_day, today_midnight + timedelta(days=1)
        )
        assert [row.bucket_start for row in remaining_hourly] == [
            boundary_day,
            boundary_day + timedelta(hours=6),
        ]

        # Ancient daily pruned; 365d boundary daily and newly rolled-up old_day daily present.
        daily_rows = await repo.daily_series(
            guild_id, ancient_day, today_midnight + timedelta(days=1)
        )
        assert [
            (row.bucket_day, row.human_messages, row.voice_member_minutes, row.hours_covered)
            for row in daily_rows
        ] == [
            (daily_cutoff_midnight, 60, 120, 24),
            (old_day, 20, 35, 2),
        ]

        # Old coverage pruned; boundary coverage preserved.
        cov_rows = await repo.coverage_windows(
            guild_id, "messages", ancient_day, today_midnight + timedelta(days=1)
        )
        assert len(cov_rows) == 1
        assert cov_rows[0].window_start == daily_cutoff_midnight

        # Re-rolling additional hours into an existing daily row adds counts and caps hours_covered at 24.
        async with database.unit_of_work() as session:
            await session.execute(
                sa.update(GuildActivityDaily)
                .where(
                    GuildActivityDaily.guild_id == guild_id,
                    GuildActivityDaily.bucket_day == old_day,
                )
                .values(hours_covered=23)
            )
        await repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(guild_id, old_day + timedelta(hours=4), 3, 5),
                HourlyActivityDelta(guild_id, old_day + timedelta(hours=5), 4, 6),
            ],
            now=now + timedelta(minutes=1),
        )
        rolled_up_2, pruned_2 = await repo.rollup_and_prune(now)
        assert rolled_up_2 == 2
        assert pruned_2 == 0
        updated_old_daily = await repo.daily_series(guild_id, old_day, old_day + timedelta(days=1))
        assert len(updated_old_daily) == 1
        assert updated_old_daily[0].human_messages == 27
        assert updated_old_daily[0].voice_member_minutes == 46
        assert updated_old_daily[0].hours_covered == 24
    finally:
        await database.close()


async def test_repository_rollup_and_prune_rolls_back_atomically_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "rollup_atomic.db")
    try:
        guild_id = 404
        now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
        old_day = truncate_to_utc_day(now) - timedelta(days=91)
        await repo.flush_hourly_deltas(
            [HourlyActivityDelta(guild_id, old_day + timedelta(hours=1), 15, 25)],
            now=now,
        )

        original_delete = sa.delete
        call_count = 0

        def failing_delete(*args: Any, **kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("Simulated mid-transaction failure")
            return original_delete(*args, **kwargs)

        monkeypatch.setattr(sa, "delete", failing_delete)
        with pytest.raises(RuntimeError, match="Simulated mid-transaction failure"):
            await repo.rollup_and_prune(now)

        # Hourly row was NOT lost and daily row was NOT committed.
        hourly = await repo.hourly_series(guild_id, old_day, now)
        daily = await repo.daily_series(guild_id, old_day, now)
        assert len(hourly) == 1
        assert hourly[0].human_messages == 15
        assert daily == []
    finally:
        await database.close()


def test_repository_summarize_coverage_positive_coverage_and_gaps() -> None:
    day_start = datetime(2026, 11, 19, 0, 0, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)

    # 1. Disabled -> unavailable
    disabled = summarize_coverage(
        [CoverageWindowRow(1, 1, "messages", day_start, day_end, "healthy", 0, None)],
        period_start=day_start,
        period_end=day_end,
        passive_enabled=False,
    )
    assert disabled.status == "unavailable"
    assert disabled.covered_ratio == 0.0

    # 2. Empty reporting window -> unavailable
    empty_win = summarize_coverage(
        [],
        period_start=day_end,
        period_end=day_start,
        passive_enabled=True,
    )
    assert empty_win.status == "unavailable"
    assert empty_win.covered_ratio == 0.0

    # 3. Pre-opt-in day with passive_enabled=True and zero healthy rows -> unavailable (NEVER measured zero)
    pre_opt_in = summarize_coverage(
        [],
        period_start=day_start,
        period_end=day_end,
        passive_enabled=True,
    )
    assert pre_opt_in.status == "unavailable"
    assert pre_opt_in.covered_ratio == 0.0
    assert pre_opt_in.gap_count == 0
    assert pre_opt_in.dropped_events == 0

    # 4. Fully covered day (including overlapping spans extending beyond period) -> complete
    full = summarize_coverage(
        [
            CoverageWindowRow(
                1,
                1,
                "messages",
                day_start - timedelta(hours=1),
                day_start + timedelta(hours=12),
                "healthy",
                0,
                None,
            ),
            CoverageWindowRow(
                2,
                1,
                "messages",
                day_start + timedelta(hours=10),
                day_end + timedelta(hours=1),
                "healthy",
                0,
                None,
            ),
        ],
        period_start=day_start,
        period_end=day_end,
        passive_enabled=True,
    )
    assert full.status == "complete"
    assert full.covered_ratio == 1.0
    assert full.gap_count == 0
    assert full.dropped_events == 0
    assert full.note is None

    # 5. Partially covered day (12h out of 24h) -> partial, ratio == 0.5
    partial = summarize_coverage(
        [
            CoverageWindowRow(
                1, 1, "messages", day_start, day_start + timedelta(hours=12), "healthy", 0, None
            )
        ],
        period_start=day_start,
        period_end=day_end,
        passive_enabled=True,
    )
    assert partial.status == "partial"
    assert partial.covered_ratio == pytest.approx(0.5)
    assert partial.gap_count == 0

    # 6. Covered day with a 30-minute downtime_gap -> partial, gap_count == 1
    with_gap = summarize_coverage(
        [
            CoverageWindowRow(1, 1, "messages", day_start, day_end, "healthy", 0, None),
            CoverageWindowRow(
                2,
                1,
                "messages",
                day_start + timedelta(hours=6),
                day_start + timedelta(hours=6, minutes=30),
                "downtime_gap",
                0,
                "restart",
            ),
        ],
        period_start=day_start,
        period_end=day_end,
        passive_enabled=True,
    )
    assert with_gap.status == "partial"
    assert with_gap.gap_count == 1
    assert with_gap.covered_ratio == pytest.approx((24 * 60 - 30) / (24 * 60))

    # 7. Covered day with degraded_drops -> partial, dropped_events == 5
    with_drops = summarize_coverage(
        [
            CoverageWindowRow(1, 1, "messages", day_start, day_end, "healthy", 0, None),
            CoverageWindowRow(
                2,
                1,
                "messages",
                day_start + timedelta(hours=3),
                day_start + timedelta(hours=3, minutes=1),
                "degraded_drops",
                5,
                "backpressure",
            ),
        ],
        period_start=day_start,
        period_end=day_end,
        passive_enabled=True,
    )
    assert with_drops.status == "partial"
    assert with_drops.dropped_events == 5
    assert with_drops.covered_ratio == pytest.approx(1.0)


@pytest.mark.parametrize("second_start_minutes", [0, 5])
def test_repository_summarize_coverage_merges_continuous_downtime(
    second_start_minutes: int,
) -> None:
    start = datetime(2026, 11, 19, tzinfo=UTC)
    middle = start + timedelta(minutes=5)
    end = start + timedelta(minutes=10)
    report = summarize_coverage(
        [
            CoverageWindowRow(1, 1, "voice", start, middle, "downtime_gap", 0, None),
            CoverageWindowRow(
                2,
                1,
                "voice",
                start + timedelta(minutes=second_start_minutes),
                end,
                "downtime_gap",
                0,
                None,
            ),
        ],
        period_start=start,
        period_end=end,
        passive_enabled=True,
    )
    assert report.status == "partial"
    assert report.gap_count == 1


async def test_repository_series_and_coverage_half_open_boundaries_and_earliest_activity(
    tmp_path: Path,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "boundaries.db")
    try:
        guild_id = 505
        assert await repo.earliest_activity_at(guild_id) is None

        t0 = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=1)
        t2 = t0 + timedelta(hours=2)

        await repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(guild_id, t0, human_messages=1),
                HourlyActivityDelta(guild_id, t1, human_messages=2),
                HourlyActivityDelta(guild_id, t2, human_messages=3),
            ],
            now=t2,
        )
        # Half-open [t0, t2) includes t0 and t1, excludes t2.
        hourly = await repo.hourly_series(guild_id, t0, t2)
        assert [r.bucket_start for r in hourly] == [t0, t1]

        d0 = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
        d1 = d0 + timedelta(days=1)
        async with database.unit_of_work() as session:
            session.add_all(
                [
                    GuildActivityDaily(
                        guild_id=guild_id,
                        bucket_day=d0,
                        human_messages=10,
                        voice_member_minutes=0,
                        hours_covered=1,
                        updated_at=t2,
                    ),
                    GuildActivityDaily(
                        guild_id=guild_id,
                        bucket_day=d1,
                        human_messages=20,
                        voice_member_minutes=0,
                        hours_covered=1,
                        updated_at=t2,
                    ),
                ]
            )
        daily = await repo.daily_series(guild_id, d0, d1)
        assert [r.bucket_day for r in daily] == [d0]

        # Coverage boundaries: [start, end)
        await repo.record_coverage(guild_id, "messages", t0 - timedelta(minutes=30), t0, "healthy")
        await repo.record_coverage(guild_id, "messages", t0, t1, "healthy")
        await repo.record_coverage(guild_id, "messages", t2, t2 + timedelta(minutes=30), "healthy")
        # Non-healthy coverage earlier than d0 should NOT affect earliest_activity_at.
        await repo.record_coverage(
            guild_id,
            "messages",
            d0 - timedelta(days=5),
            d0 - timedelta(days=4),
            "downtime_gap",
        )
        # Healthy coverage earlier than d0 SHOULD be returned by earliest_activity_at.
        earliest_healthy = d0 - timedelta(days=2)
        await repo.record_coverage(
            guild_id,
            "messages",
            earliest_healthy,
            earliest_healthy + timedelta(hours=1),
            "healthy",
        )

        cov = await repo.coverage_windows(guild_id, "messages", t0, t2)
        assert len(cov) == 1
        assert cov[0].window_start == t0
        assert cov[0].window_end == t1

        assert await repo.earliest_activity_at(guild_id) == earliest_healthy
    finally:
        await database.close()


async def test_repository_coverage_point_drops_respect_half_open_boundaries(
    tmp_path: Path,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "coverage_point_drops.db")
    try:
        guild_id = 506
        period_start = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
        period_end = period_start + timedelta(hours=1)
        prior_start = period_start - timedelta(minutes=30)
        await repo.record_coverage(guild_id, "messages", prior_start, period_start, "healthy")
        await repo.record_coverage(
            guild_id, "messages", period_end, period_end, "degraded_drops", dropped_events=8
        )
        assert await repo.coverage_windows(guild_id, "messages", period_start, period_end) == []

        prior_windows = await repo.coverage_windows(guild_id, "messages", prior_start, period_start)
        assert len(prior_windows) == 1
        prior_summary = summarize_coverage(
            prior_windows, period_start=period_start, period_end=period_end, passive_enabled=True
        )
        assert prior_summary.status == "unavailable"
        assert prior_summary.covered_ratio == 0.0

        await repo.record_coverage(
            guild_id, "messages", period_start, period_start, "degraded_drops", dropped_events=4
        )
        windows = await repo.coverage_windows(guild_id, "messages", period_start, period_end)
        assert [(row.window_start, row.window_end, row.status) for row in windows] == [
            (period_start, period_start, "degraded_drops")
        ]
        summary = summarize_coverage(
            windows, period_start=period_start, period_end=period_end, passive_enabled=True
        )
        assert summary.status == "partial"
        assert summary.dropped_events == 4
        assert summary.covered_ratio == 0.0

        await repo.record_coverage(guild_id, "messages", period_start, period_end, "healthy")
        windows = await repo.coverage_windows(guild_id, "messages", period_start, period_end)
        assert [row.status for row in windows] == ["degraded_drops", "healthy"]
        summary = summarize_coverage(
            windows, period_start=period_start, period_end=period_end, passive_enabled=True
        )
        assert summary.status == "partial"
        assert summary.dropped_events == 4
        assert summary.covered_ratio == 1.0
    finally:
        await database.close()


async def test_collector_voice_hour_boundary_splitting_and_periodic_flushes(
    tmp_path: Path,
) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "collector_voice_split.db")
    try:
        from marwie_bot.db.job_state import SQLAlchemyJobStateRepository

        job_state = SQLAlchemyJobStateRepository(database)
        clock = [datetime(2026, 11, 19, 10, 45, 0, tzinfo=UTC)]
        collector = TelemetryCollector(repo, job_state, clock=lambda: clock[0])

        guild_id = 601
        user_a = 1001
        user_b = 1002
        vc_1 = 2001
        vc_2 = 2002

        # User A joins at 10:45:00 and leaves at 11:20:00 -> 15m in 10:00, 20m in 11:00.
        collector.on_voice_join(guild_id, user_a, vc_1, clock[0])
        clock[0] = datetime(2026, 11, 19, 11, 20, 0, tzinfo=UTC)
        collector.on_voice_leave(guild_id, user_a, clock[0])

        flushed = await collector.flush_once([guild_id])
        assert flushed == 2

        h10 = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
        h11 = datetime(2026, 11, 19, 11, 0, tzinfo=UTC)
        rows = await repo.hourly_series(guild_id, h10, h11 + timedelta(hours=1))
        assert [(r.bucket_start, r.voice_member_minutes) for r in rows] == [
            (h10, 15),
            (h11, 20),
        ]

        # User B joins at 10:59:40 in another session (next day to isolate cleanly),
        # moves channels at 10:59:55, and flushes every 15s through 11:00:40 -> exact 1 minute.
        day2_start = datetime(2026, 11, 20, 10, 59, 40, tzinfo=UTC)
        clock[0] = day2_start
        collector.on_voice_join(guild_id, user_b, vc_1, clock[0])

        clock[0] = datetime(2026, 11, 20, 10, 59, 55, tzinfo=UTC)
        collector.on_voice_join(guild_id, user_b, vc_2, clock[0])
        await collector.flush_once([guild_id])

        clock[0] = datetime(2026, 11, 20, 11, 0, 10, tzinfo=UTC)
        await collector.flush_once([guild_id])
        clock[0] = datetime(2026, 11, 20, 11, 0, 25, tzinfo=UTC)
        await collector.flush_once([guild_id])
        clock[0] = datetime(2026, 11, 20, 11, 0, 40, tzinfo=UTC)
        await collector.flush_once([guild_id])

        day2_h10 = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
        day2_rows = await repo.hourly_series(guild_id, day2_h10, day2_h10 + timedelta(hours=2))
        assert sum(r.voice_member_minutes for r in day2_rows) == 1
    finally:
        await database.close()


async def test_collector_on_disconnect_stops_voice_accrual_immediately(tmp_path: Path) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path, "collector_disconnect.db")
    try:
        from marwie_bot.db.job_state import SQLAlchemyJobStateRepository

        job_state = SQLAlchemyJobStateRepository(database)
        t0 = datetime(2026, 11, 19, 10, 0, 0, tzinfo=UTC)
        clock = [t0]
        collector = TelemetryCollector(repo, job_state, clock=lambda: clock[0])

        guild_id = 602
        await collector.reconcile_startup([guild_id], t0)
        collector.on_voice_join(guild_id, 555, 777, t0)

        t_disconnect = t0 + timedelta(minutes=10)
        clock[0] = t_disconnect
        collector.on_disconnect(t_disconnect)

        # 30 minutes of offline time passes before next flush: zero phantom minutes accrued.
        clock[0] = t_disconnect + timedelta(minutes=30)
        await collector.flush_once([guild_id])
        state = await job_state.get(guild_id, TELEMETRY_HEARTBEAT_JOB_KEY)
        assert state is not None
        assert state.last_success_at == t0
        assert not await repo.coverage_windows(guild_id, "voice", t0, clock[0])

        await collector.reconcile_startup([guild_id], clock[0])
        gaps = await repo.coverage_windows(guild_id, "voice", t0, clock[0])
        assert [(gap.status, gap.window_start, gap.window_end) for gap in gaps] == [
            ("downtime_gap", t0, clock[0])
        ]

        rows = await repo.hourly_series(
            guild_id,
            datetime(2026, 11, 19, 10, 0, tzinfo=UTC),
            datetime(2026, 11, 19, 11, 0, tzinfo=UTC),
        )
        assert len(rows) == 1
        assert rows[0].voice_member_minutes == 10
    finally:
        await database.close()


async def test_collector_flush_discards_inactive_voice_sessions(tmp_path: Path) -> None:
    from marwie_bot.db.job_state import SQLAlchemyJobStateRepository

    database, repo = await _open_migrated_telemetry_repo(tmp_path)
    try:
        start = datetime(2026, 11, 19, 10, tzinfo=UTC)
        collector = TelemetryCollector(
            repo,
            SQLAlchemyJobStateRepository(database),
            clock=lambda: start + timedelta(minutes=5),
        )
        collector.on_voice_join(602, 555, 777, start)
        await collector.flush_once([])
        assert not await repo.hourly_series(602, start, start + timedelta(hours=1))
        assert not collector._voice_sessions
    finally:
        await database.close()


async def test_collector_backpressure_retries_drops_records_degraded_and_recovers(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy.exc import OperationalError

    from marwie_bot.db.job_state import SQLAlchemyJobStateRepository

    database, real_repo = await _open_migrated_telemetry_repo(tmp_path, "collector_backpressure.db")
    try:
        job_state = SQLAlchemyJobStateRepository(database)
        t0 = datetime(2026, 11, 19, 14, 0, 0, tzinfo=UTC)
        clock = [t0]
        fail_remaining = [5]

        class _FlakyTelemetryRepository:
            def __init__(self, inner: SQLAlchemyTelemetryRepository) -> None:
                self._inner = inner

            async def flush_hourly_deltas(
                self, deltas: Any, *, now: datetime, session: Any = None
            ) -> int:
                if fail_remaining[0] > 0:
                    fail_remaining[0] -= 1
                    raise OperationalError("INSERT", {}, Exception("database is locked"))
                return await self._inner.flush_hourly_deltas(deltas, now=now, session=session)

            async def extend_healthy_coverage(
                self,
                guild_id: int,
                metric_family: str,
                window_start: datetime,
                window_end: datetime,
                *,
                session: Any = None,
            ) -> None:
                if fail_remaining[0] > 0:
                    raise OperationalError("INSERT", {}, Exception("database is locked"))
                await self._inner.extend_healthy_coverage(
                    guild_id, metric_family, window_start, window_end, session=session
                )

            async def record_coverage(
                self,
                guild_id: int,
                metric_family: str,
                window_start: datetime,
                window_end: datetime,
                status: str,
                *,
                dropped_events: int = 0,
                detail: str | None = None,
                session: Any = None,
            ) -> None:
                if fail_remaining[0] > 0:
                    raise OperationalError("INSERT", {}, Exception("database is locked"))
                await self._inner.record_coverage(
                    guild_id,
                    metric_family,
                    window_start,
                    window_end,
                    status,
                    dropped_events=dropped_events,
                    detail=detail,
                    session=session,
                )

        flaky_repo = _FlakyTelemetryRepository(real_repo)
        collector = TelemetryCollector(
            flaky_repo,
            job_state,
            clock=lambda: clock[0],
            max_flush_retries=4,
        )

        guild_id = 603
        await collector.reconcile_startup([guild_id], t0)
        for _ in range(3):
            collector.record_human_message(guild_id, t0 + timedelta(seconds=5))

        # Failures 1..4 retry and preserve deltas.
        with caplog.at_level("WARNING"):
            for attempt in range(1, 5):
                clock[0] = t0 + timedelta(seconds=15 * attempt)
                assert await collector.flush_once([guild_id]) == 0

            # Failure 5 (> max_flush_retries=4) drops stale batch and queues degraded_drops.
            clock[0] = t0 + timedelta(seconds=75)
            assert await collector.flush_once([guild_id]) == 0

        assert fail_remaining[0] == 0

        # Next healthy flush writes queued degraded_drops, recovers cleanly, and persists new messages.
        clock[0] = t0 + timedelta(seconds=90)
        collector.record_human_message(guild_id, clock[0])
        flushed = await collector.flush_once([guild_id])
        assert flushed == 1

        rows = await real_repo.hourly_series(guild_id, t0, t0 + timedelta(hours=1))
        assert len(rows) == 1
        assert rows[0].human_messages == 1

        msg_cov = await real_repo.coverage_windows(
            guild_id, "messages", t0, t0 + timedelta(hours=1)
        )
        degraded = [w for w in msg_cov if w.status == "degraded_drops"]
        assert len(degraded) == 1
        assert degraded[0].dropped_events == 3
    finally:
        await database.close()


async def test_collector_cap_protection_drops_new_keys_and_records_degraded_drops(
    tmp_path: Path,
) -> None:
    from marwie_bot.db.job_state import SQLAlchemyJobStateRepository

    database, repo = await _open_migrated_telemetry_repo(tmp_path, "collector_cap.db")
    try:
        job_state = SQLAlchemyJobStateRepository(database)
        t0 = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
        collector = TelemetryCollector(
            repo,
            job_state,
            clock=lambda: t0,
            max_pending_keys=2,
        )

        # Two distinct hour keys fill the cap.
        collector.record_human_message(1, t0)
        collector.record_human_message(2, t0)
        # Adding to existing key still succeeds.
        collector.record_human_message(1, t0 + timedelta(minutes=1))
        # Third distinct key exceeds max_pending_keys=2 and is dropped with drop accounting.
        collector.record_human_message(3, t0)
        collector.record_human_message(3, t0 + timedelta(minutes=5))

        flushed = await collector.flush_once([1, 2, 3])
        assert flushed == 2

        rows_1 = await repo.hourly_series(1, t0, t0 + timedelta(hours=1))
        rows_2 = await repo.hourly_series(2, t0, t0 + timedelta(hours=1))
        rows_3 = await repo.hourly_series(3, t0, t0 + timedelta(hours=1))
        assert rows_1[0].human_messages == 2
        assert rows_2[0].human_messages == 1
        assert rows_3 == []

        cov_3 = await repo.coverage_windows(3, "messages", t0, t0 + timedelta(hours=1))
        degraded_3 = [w for w in cov_3 if w.status == "degraded_drops"]
        assert len(degraded_3) == 1
        assert degraded_3[0].dropped_events == 2
    finally:
        await database.close()


async def test_collector_startup_reconciliation_records_downtime_gap_and_seeds_voice_occupancy(
    tmp_path: Path,
) -> None:
    from marwie_bot.db.job_state import SQLAlchemyJobStateRepository

    database, repo = await _open_migrated_telemetry_repo(tmp_path, "collector_reconcile.db")
    try:
        job_state = SQLAlchemyJobStateRepository(database)
        guild_id = 605
        last_heartbeat = datetime(2026, 11, 19, 15, 0, tzinfo=UTC)
        now = last_heartbeat + timedelta(minutes=15)

        await job_state.upsert(
            guild_id,
            TELEMETRY_HEARTBEAT_JOB_KEY,
            last_run_at=last_heartbeat,
            last_success_at=last_heartbeat,
            status="ok",
            updated_at=last_heartbeat,
        )

        clock = [now]
        collector = TelemetryCollector(repo, job_state, clock=lambda: clock[0])
        await collector.reconcile_startup([guild_id], now)

        for family in PASSIVE_METRIC_FAMILIES:
            windows = await repo.coverage_windows(
                guild_id,
                family,
                last_heartbeat - timedelta(minutes=1),
                now + timedelta(minutes=1),
            )
            assert len(windows) == 1
            assert windows[0].status == "downtime_gap"
            assert windows[0].window_start == last_heartbeat
            assert windows[0].window_end == now

        state = await job_state.get(guild_id, TELEMETRY_HEARTBEAT_JOB_KEY)
        assert state is not None
        assert state.last_success_at == now

        # Seed live voice members starting at `now` (never retroactively across the 15m gap).
        collector.seed_voice_occupancy(guild_id, [(9001, 3001)], now)
        clock[0] = now + timedelta(minutes=5)
        await collector.flush_once([guild_id])

        hourly = await repo.hourly_series(
            guild_id, last_heartbeat.replace(minute=0), now + timedelta(hours=1)
        )
        assert sum(row.voice_member_minutes for row in hourly) == 5
    finally:
        await database.close()


async def test_collector_analytics_cog_voice_state_update_exits_early_and_filters_messages() -> (
    None
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    import discord

    from marwie_bot.features.analytics.cog import AnalyticsCog

    bot = SimpleNamespace(
        guilds=[],
        settings=SimpleNamespace(enable_background_tasks=False, cutover_read_only=False),
    )
    telemetry_filter = MagicMock()
    telemetry_filter.get_cached.return_value = None
    telemetry_filter.get_or_load = AsyncMock()
    telemetry_collector = MagicMock()

    cog = AnalyticsCog(
        bot,  # type: ignore[arg-type]
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        telemetry_filter=telemetry_filter,
        telemetry_collector=telemetry_collector,
    )

    same_channel = SimpleNamespace(id=50)
    member = SimpleNamespace(id=1, bot=False, guild=SimpleNamespace(id=10))
    await cog.on_voice_state_update(
        member,  # type: ignore[arg-type]
        SimpleNamespace(channel=same_channel),  # type: ignore[arg-type]
        SimpleNamespace(channel=same_channel),  # type: ignore[arg-type]
    )
    await cog.on_voice_state_update(
        member,  # type: ignore[arg-type]
        SimpleNamespace(channel=None),  # type: ignore[arg-type]
        SimpleNamespace(channel=None),  # type: ignore[arg-type]
    )
    telemetry_filter.get_cached.assert_not_called()
    telemetry_filter.get_or_load.assert_not_called()
    telemetry_collector.on_voice_join.assert_not_called()
    telemetry_collector.on_voice_leave.assert_not_called()

    # Bots, webhooks, DMs, private threads, and private channels are ignored on_message.
    class _DeniedContentChannel:
        id = 100
        category_id = None
        parent_id = None
        type = discord.ChannelType.text

        def permissions_for(self, _role: Any) -> Any:
            return SimpleNamespace(view_channel=True)

    guild = SimpleNamespace(id=10, default_role=SimpleNamespace(id=10))
    snapshot = GuildEligibilitySnapshot(
        analytics_feature_enabled=True,
        analytics_config=AnalyticsFeatureConfig(
            passive_enabled=True,
            allowlist_mode="public_non_sensitive",
        ),
        ignored_log_channel_ids=frozenset(),
        sensitive_channel_ids=frozenset(),
        sensitive_category_ids=frozenset(),
    )
    telemetry_filter.get_cached.return_value = snapshot

    # Bot message ignored
    await cog.on_message(
        SimpleNamespace(
            guild=guild,
            author=SimpleNamespace(bot=True, id=9),
            webhook_id=None,
            channel=_DeniedContentChannel(),
        )  # type: ignore[arg-type]
    )
    # Webhook message ignored
    await cog.on_message(
        SimpleNamespace(
            guild=guild,
            author=SimpleNamespace(bot=False, id=9),
            webhook_id=777,
            channel=_DeniedContentChannel(),
        )  # type: ignore[arg-type]
    )
    # DM ignored
    await cog.on_message(
        SimpleNamespace(
            guild=None,
            author=SimpleNamespace(bot=False, id=9),
            webhook_id=None,
            channel=_DeniedContentChannel(),
        )  # type: ignore[arg-type]
    )
    telemetry_collector.record_human_message.assert_not_called()

    # Eligible human message increments collector without reading message.content
    class _ContentForbiddenMessage:
        def __init__(self) -> None:
            self.guild = guild
            self.author = SimpleNamespace(bot=False, id=999)
            self.webhook_id = None
            self.channel = _DeniedContentChannel()

        @property
        def content(self) -> str:
            raise AssertionError("Telemetry must never read message.content")

    await cog.on_message(_ContentForbiddenMessage())  # type: ignore[arg-type]
    telemetry_collector.record_human_message.assert_called_once()
    assert telemetry_collector.record_human_message.call_args.args[0] == 10


async def test_collector_privacy_cache_invalidation_on_discord_events_and_control_actions() -> None:
    from datetime import UTC
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from marwie_bot.features.analytics.cog import AnalyticsCog
    from marwie_bot.features.control_plane.cog import ControlPlaneCog
    from marwie_bot.features.control_plane.domain import (
        ControlActionRecord,
        ControlActionStatus,
        ControlActionType,
    )

    resource_repo = _FakeResourceRepository()
    feature_repo = _FakeFeatureConfigRepository()
    guild_id = 707
    await feature_repo.set(
        guild_id,
        FeatureName.ANALYTICS,
        True,
        {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
    )
    cache = ListenerEligibilityCache(
        ResourceService(resource_repo),
        FeatureConfigService(feature_repo),
    )

    bot = SimpleNamespace(
        guilds=[],
        settings=SimpleNamespace(enable_background_tasks=False, cutover_read_only=False),
        get_cog=lambda _name: None,
    )
    analytics_cog = AnalyticsCog(
        bot,  # type: ignore[arg-type]
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        telemetry_filter=cache,
    )

    await cache.get_or_load(guild_id)
    assert cache.get_cached(guild_id) is not None
    await analytics_cog.on_guild_channel_update(
        SimpleNamespace(guild=SimpleNamespace(id=guild_id)),  # type: ignore[arg-type]
        SimpleNamespace(guild=SimpleNamespace(id=guild_id)),  # type: ignore[arg-type]
    )
    assert cache.get_cached(guild_id) is None

    await cache.get_or_load(guild_id)
    assert cache.get_cached(guild_id) is not None
    await analytics_cog.on_guild_role_update(
        SimpleNamespace(guild=SimpleNamespace(id=guild_id)),  # type: ignore[arg-type]
        SimpleNamespace(guild=SimpleNamespace(id=guild_id)),  # type: ignore[arg-type]
    )
    assert cache.get_cached(guild_id) is None

    control_repo = MagicMock()
    control_repo.complete = AsyncMock()
    control_cog = ControlPlaneCog(
        bot=bot,  # type: ignore[arg-type]
        settings=SimpleNamespace(enable_background_tasks=False),  # type: ignore[arg-type]
        repository=control_repo,
        executor=MagicMock(execute=AsyncMock(return_value={"ok": True})),
        snapshots=MagicMock(),
        analytics=MagicMock(),
        telemetry_filter=cache,
    )
    control_cog._refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    control_cog.page_saves = MagicMock(execute=AsyncMock(return_value={"saved": True}))

    for action_type in (
        ControlActionType.SET_FEATURE,
        ControlActionType.SET_RESOURCE,
        ControlActionType.SET_LOG_EXCLUSIONS,
        ControlActionType.SAVE_PAGE,
    ):
        await cache.get_or_load(guild_id)
        assert cache.get_cached(guild_id) is not None
        action = ControlActionRecord(
            id=f"act-{action_type.value}",
            guild_id=guild_id,
            actor_id=1,
            action_type=action_type,
            payload={},
            idempotency_key=f"idem-{action_type.value}",
            status=ControlActionStatus.CLAIMED,
            claimed_by="test",
            result=None,
            user_error=None,
            error_reference=None,
            created_at=datetime(2026, 11, 19, 12, 0, tzinfo=UTC),
            claimed_at=datetime(2026, 11, 19, 12, 0, tzinfo=UTC),
            finished_at=None,
        )
        await control_cog._process_action(action)
        assert cache.get_cached(guild_id) is None

    collector = MagicMock()
    control_cog.telemetry_collector = collector
    bot.get_guild = lambda _guild_id: SimpleNamespace(id=guild_id)
    await feature_repo.set(guild_id, FeatureName.ANALYTICS, False, {})
    await control_cog._process_action(action)  # SAVE_PAGE
    collector.drop_guild_voice_sessions.assert_called_once()
    assert collector.drop_guild_voice_sessions.call_args.args[0] == guild_id


async def test_collector_bot_close_triggers_shutdown_flush_before_database_close(
    tmp_path: Path,
) -> None:
    from marwie_bot.bot import MarwieBot
    from marwie_bot.config.settings import Settings

    db_path = tmp_path / "collector_shutdown.db"
    database_url = f"sqlite+aiosqlite:///{db_path}"
    await upgrade_database(database_url)

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=database_url,
        sync_commands=False,
        enable_background_tasks=False,
        cutover_read_only=False,
    )
    bot = MarwieBot(settings)
    await bot.setup_hook()
    assert bot.runtime is not None
    assert bot.database is not None

    guild_id = 808
    now = datetime(2026, 11, 19, 16, 15, tzinfo=UTC)
    bot.runtime.telemetry_collector.record_human_message(guild_id, now)

    await bot.close()
    assert bot.database is None
    assert bot.runtime is None

    verify_db = Database(database_url)
    try:
        verify_repo = SQLAlchemyTelemetryRepository(verify_db)
        rows = await verify_repo.hourly_series(
            guild_id,
            datetime(2026, 11, 19, 16, 0, tzinfo=UTC),
            datetime(2026, 11, 19, 17, 0, tzinfo=UTC),
        )
        assert len(rows) == 1
        assert rows[0].human_messages == 1
    finally:
        await verify_db.close()

    # cutover_read_only=True must skip shutdown_flush and leave DB untouched.
    ro_settings = Settings(
        _env_file=None,
        database_url=database_url,
        sync_commands=False,
        enable_background_tasks=False,
        cutover_read_only=True,
    )
    ro_bot = MarwieBot(ro_settings)
    await ro_bot.setup_hook()
    assert ro_bot.runtime is not None
    ro_bot.runtime.telemetry_collector.record_human_message(guild_id, now)
    await ro_bot.close()

    verify_db2 = Database(database_url)
    try:
        verify_repo2 = SQLAlchemyTelemetryRepository(verify_db2)
        rows2 = await verify_repo2.hourly_series(
            guild_id,
            datetime(2026, 11, 19, 16, 0, tzinfo=UTC),
            datetime(2026, 11, 19, 17, 0, tzinfo=UTC),
        )
        assert len(rows2) == 1
        assert rows2[0].human_messages == 1
    finally:
        await verify_db2.close()


@pytest.mark.parametrize(
    ("listener", "recovery_race"),
    [
        ("on_ready", None),
        ("on_resumed", None),
        ("on_resumed", "opt_out"),
        ("on_resumed", "disconnect"),
        ("on_resumed", "eligibility_disconnect"),
        ("on_resumed", "queued_disconnect"),
    ],
)
async def test_collector_analytics_cog_gateway_recovery_seeds_eligible_voice_and_tracks_moves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listener: str,
    recovery_race: str | None,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from marwie_bot.db.job_state import SQLAlchemyJobStateRepository
    from marwie_bot.features.analytics.cog import AnalyticsCog

    database, repo = await _open_migrated_telemetry_repo(tmp_path, "collector_cog_ready.db")
    try:
        job_state = SQLAlchemyJobStateRepository(database)
        resource_repo = _FakeResourceRepository()
        feature_repo = _FakeFeatureConfigRepository()
        guild_id = 909
        await feature_repo.set(
            guild_id,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
        )
        features = FeatureConfigService(feature_repo)
        cache = ListenerEligibilityCache(ResourceService(resource_repo), features)
        t0 = datetime(2026, 11, 19, 18, 0, tzinfo=UTC)
        clock = [t0]
        collector = TelemetryCollector(repo, job_state, clock=lambda: clock[0])

        def _make_vc(cid: int, can_view: bool, members: list[Any]) -> Any:
            return SimpleNamespace(
                id=cid,
                category_id=None,
                parent_id=None,
                members=members,
                permissions_for=lambda _role: SimpleNamespace(view_channel=can_view),
            )

        public_vc = _make_vc(
            4001,
            True,
            [SimpleNamespace(id=11, bot=False), SimpleNamespace(id=12, bot=True)],
        )
        private_vc = _make_vc(
            4002,
            False,
            [SimpleNamespace(id=13, bot=False)],
        )
        guild = SimpleNamespace(
            id=guild_id,
            default_role=SimpleNamespace(id=guild_id),
            voice_channels=[public_vc, private_vc],
            stage_channels=[],
            get_channel=lambda cid: public_vc if cid == public_vc.id else None,
        )
        bot = SimpleNamespace(
            guilds=[guild],
            wait_until_ready=AsyncMock(),
            settings=SimpleNamespace(enable_background_tasks=True, cutover_read_only=False),
        )
        cog = AnalyticsCog(
            bot,  # type: ignore[arg-type]
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
            job_state,
            telemetry_filter=cache,
            telemetry_collector=collector,
            telemetry_repo=repo,
        )
        await cog.cog_unload()

        monkeypatch.setattr("marwie_bot.features.analytics.cog.utc_now", lambda: clock[0])
        if listener == "on_resumed":
            await cog.on_disconnect()
            clock[0] += timedelta(minutes=5)

        if recovery_race is not None:
            heartbeat_before = await job_state.get(guild_id, "telemetry.heartbeat")
            extend_healthy = AsyncMock(wraps=repo.extend_healthy_coverage)
            monkeypatch.setattr(repo, "extend_healthy_coverage", extend_healthy)
            if recovery_race == "queued_disconnect":
                await cog._reconcile_lock.acquire()
                try:
                    recovery = asyncio.create_task(cog.on_resumed())
                    await asyncio.sleep(0)
                    clock[0] += timedelta(minutes=1)
                    await cog.on_disconnect()
                finally:
                    cog._reconcile_lock.release()
                await recovery
                assert collector.is_disconnected is True
                clock[0] += timedelta(minutes=5)
                await collector.flush_once([guild_id])
                extend_healthy.assert_not_awaited()
                assert await job_state.get(guild_id, "telemetry.heartbeat") == heartbeat_before
                rows = await repo.hourly_series(guild_id, t0, clock[0])
                assert sum(row.voice_member_minutes for row in rows) == 0
                assert not collector.voice_session_guild_ids()
                return

            read_started = asyncio.Event()
            release_read = asyncio.Event()
            eligibility_race = recovery_race == "eligibility_disconnect"
            lookup = cache if eligibility_race else job_state
            method = "get_or_load" if eligibility_race else "get"
            original_get = getattr(lookup, method)

            async def pause_recovery_read(*args: Any, **kwargs: Any) -> Any:
                read_started.set()
                await release_read.wait()
                return await original_get(*args, **kwargs)

            monkeypatch.setattr(lookup, method, pause_recovery_read)
            recovery = asyncio.create_task(cog.on_resumed())
            recovery_started_at = clock[0]
            try:
                await asyncio.wait_for(read_started.wait(), timeout=2)
                if recovery_race == "opt_out":
                    await features.update_config(
                        guild_id, FeatureName.ANALYTICS, {"passive_enabled": False}
                    )
                    cache.invalidate(guild_id)
                else:
                    clock[0] += timedelta(minutes=1)
                    await cog.on_disconnect()
            finally:
                release_read.set()
                await recovery

            if eligibility_race:
                assert collector.is_disconnected is True
                clock[0] += timedelta(minutes=5)
                await collector.flush_once([guild_id])
                extend_healthy.assert_not_awaited()
                assert await job_state.get(guild_id, "telemetry.heartbeat") == heartbeat_before
                rows = await repo.hourly_series(guild_id, t0, clock[0])
                assert sum(row.voice_member_minutes for row in rows) == 0
            assert not collector.voice_session_guild_ids()
            if recovery_race == "disconnect":
                clock[0] += timedelta(minutes=5)
                await collector.flush_once([guild_id])
                assert not await repo.coverage_windows(
                    guild_id, "voice", recovery_started_at, clock[0]
                )
                # Recovery must retain the first disconnect across the interrupted attempt.
                assert collector._disconnected_at == t0
                assert collector.is_disconnected is True
            return

        await getattr(cog, listener)()
        if listener == "on_resumed":
            gaps = await repo.coverage_windows(guild_id, "voice", t0, clock[0])
            assert [(gap.status, gap.window_start, gap.window_end) for gap in gaps] == [
                ("downtime_gap", t0, clock[0])
            ]
        # Only non-bot user 11 in public_vc was seeded.
        assert set(collector._voice_sessions.keys()) == {(guild_id, 11)}

        # Moving user 11 to private_vc stops their voice session.
        member_11 = SimpleNamespace(id=11, bot=False, guild=guild)
        await cog.on_voice_state_update(
            member_11,  # type: ignore[arg-type]
            SimpleNamespace(channel=public_vc),  # type: ignore[arg-type]
            SimpleNamespace(channel=private_vc),  # type: ignore[arg-type]
        )
        assert (guild_id, 11) not in collector._voice_sessions

        # Moving back into public_vc restarts session.
        await cog.on_voice_state_update(
            member_11,  # type: ignore[arg-type]
            SimpleNamespace(channel=private_vc),  # type: ignore[arg-type]
            SimpleNamespace(channel=public_vc),  # type: ignore[arg-type]
        )
        assert (guild_id, 11) in collector._voice_sessions
        start = clock[0]
        clock[0] += timedelta(minutes=5)
        public_vc.guild = guild
        public_vc.permissions_for = lambda _role: SimpleNamespace(view_channel=False)
        await cog.on_guild_channel_update(public_vc, public_vc)
        assert not collector._voice_sessions

        clock[0] += timedelta(minutes=5)
        await collector.flush_once([guild_id])
        rows = await repo.hourly_series(guild_id, truncate_to_utc_hour(start), clock[0])
        assert sum(row.voice_member_minutes for row in rows) == 5
    finally:
        await database.close()


async def test_analytics_service_coverage_passive_disabled_keeps_stage2_unavailable_and_none(
    tmp_path: Path,
) -> None:
    from marwie_bot.db.models import Guild
    from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
    from marwie_bot.features.analytics.service import AnalyticsService
    from marwie_bot.features.configuration.repository import SQLAlchemyFeatureConfigRepository

    database, telemetry_repo = await _open_migrated_telemetry_repo(
        tmp_path, "service_cov_disabled.db"
    )
    try:
        now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
        feature_repo = SQLAlchemyFeatureConfigRepository(database)
        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))

        for guild_id, setup_mode in (
            (1101, "missing"),
            (1102, "passive_false"),
            (1103, "flag_off"),
            (1104, "bad_json"),
        ):
            async with database.unit_of_work() as session:
                session.add(Guild(guild_id=guild_id))
            if setup_mode == "passive_false":
                await feature_repo.set(
                    guild_id, FeatureName.ANALYTICS, True, {"passive_enabled": False}
                )
            elif setup_mode == "flag_off":
                await feature_repo.set(
                    guild_id, FeatureName.ANALYTICS, False, {"passive_enabled": True}
                )
            elif setup_mode == "bad_json":
                await feature_repo.set(
                    guild_id, FeatureName.ANALYTICS, True, {"passive_enabled": "invalid"}
                )

            # Seed passive rows and healthy coverage that MUST stay hidden when passive is inactive.
            await telemetry_repo.flush_hourly_deltas(
                [
                    HourlyActivityDelta(
                        guild_id,
                        now - timedelta(hours=2),
                        human_messages=25,
                        voice_member_minutes=40,
                    )
                ],
                now=now,
            )
            await telemetry_repo.extend_healthy_coverage(
                guild_id, "messages", now - timedelta(days=7), now
            )
            await telemetry_repo.extend_healthy_coverage(
                guild_id, "voice", now - timedelta(days=7), now
            )

            assert await service.repository.earliest_activity_at(guild_id) is None

            report = await service.range_report(guild_id, "1d", now=now)
            assert report.totals.human_messages is None
            assert report.totals.voice_member_minutes is None
            assert report.coverage["business_events"].status == "complete"
            assert report.coverage["messages"].status == "unavailable"
            assert report.coverage["messages"].note == "Passive telemetry disabled"
            assert report.coverage["voice"].status == "unavailable"
            assert report.coverage["voice"].note == "Passive telemetry disabled"
            assert all(bucket.human_messages is None for bucket in report.series)
            assert all(bucket.voice_member_minutes is None for bucket in report.series)
    finally:
        await database.close()


async def test_analytics_service_coverage_complete_zero_counts_and_partial_downtime_gap(
    tmp_path: Path,
) -> None:
    from marwie_bot.db.models import Guild
    from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
    from marwie_bot.features.analytics.service import AnalyticsService
    from marwie_bot.features.configuration.repository import SQLAlchemyFeatureConfigRepository

    database, telemetry_repo = await _open_migrated_telemetry_repo(
        tmp_path, "service_cov_complete_partial.db"
    )
    try:
        now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
        feature_repo = SQLAlchemyFeatureConfigRepository(database)
        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))

        # 1. Enabled with full healthy coverage and zero messages/voice -> measured 0, complete.
        guild_zero = 1201
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=guild_zero))
        await feature_repo.set(
            guild_zero,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
        )
        await telemetry_repo.extend_healthy_coverage(
            guild_zero, "messages", now - timedelta(days=1), now
        )
        await telemetry_repo.extend_healthy_coverage(
            guild_zero, "voice", now - timedelta(days=1), now
        )

        zero_report = await service.range_report(guild_zero, "1d", now=now)
        assert zero_report.totals.human_messages == 0
        assert zero_report.totals.voice_member_minutes == 0
        assert zero_report.coverage["messages"].status == "complete"
        assert zero_report.coverage["messages"].covered_ratio == pytest.approx(1.0)
        assert zero_report.coverage["messages"].gap_count == 0
        assert zero_report.coverage["messages"].dropped_events == 0
        assert zero_report.coverage["messages"].note is None
        assert zero_report.coverage["voice"].status == "complete"
        assert all(bucket.human_messages == 0 for bucket in zero_report.series)
        assert all(bucket.voice_member_minutes == 0 for bucket in zero_report.series)

        # 2. Enabled with 12 messages across buckets and a 30-minute downtime_gap -> partial.
        guild_gap = 1202
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=guild_gap))
        await feature_repo.set(
            guild_gap,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "explicit", "allowed_channel_ids": [55]},
        )
        await telemetry_repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(
                    guild_gap, now - timedelta(hours=5), human_messages=5, voice_member_minutes=10
                ),
                HourlyActivityDelta(
                    guild_gap, now - timedelta(hours=2), human_messages=7, voice_member_minutes=8
                ),
            ],
            now=now,
        )
        await telemetry_repo.extend_healthy_coverage(
            guild_gap, "messages", now - timedelta(days=1), now
        )
        await telemetry_repo.extend_healthy_coverage(
            guild_gap, "voice", now - timedelta(days=1), now
        )
        await telemetry_repo.record_coverage(
            guild_gap,
            "messages",
            now - timedelta(hours=4),
            now - timedelta(hours=3, minutes=30),
            "downtime_gap",
            detail="restarted",
        )

        gap_report = await service.range_report(guild_gap, "1d", now=now)
        assert gap_report.totals.human_messages == 12
        assert gap_report.totals.voice_member_minutes == 18
        assert gap_report.coverage["messages"].status == "partial"
        assert gap_report.coverage["messages"].gap_count == 1
        assert gap_report.coverage["messages"].covered_ratio == pytest.approx(
            (24 * 60 - 30) / (24 * 60)
        )
        assert gap_report.coverage["voice"].status == "complete"

        dashboard = await service.dashboard(guild_gap, now=now)
        assert dashboard.ranges["1d"].totals.human_messages == 12
        assert dashboard.ranges["1d"].coverage["messages"].status == "partial"
        assert dashboard.ranges["1d"].coverage["messages"].gap_count == 1
    finally:
        await database.close()


async def test_analytics_service_coverage_pre_opt_in_buckets_stay_none(tmp_path: Path) -> None:
    from marwie_bot.db.models import Guild
    from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
    from marwie_bot.features.analytics.service import AnalyticsService
    from marwie_bot.features.configuration.repository import SQLAlchemyFeatureConfigRepository

    database, telemetry_repo = await _open_migrated_telemetry_repo(
        tmp_path, "service_cov_pre_opt_in.db"
    )
    try:
        now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
        guild_id = 1301
        feature_repo = SQLAlchemyFeatureConfigRepository(database)
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=guild_id))
        await feature_repo.set(
            guild_id,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
        )

        # Only last 2 days of 7d window have healthy coverage; first 5 days are pre-opt-in.
        await telemetry_repo.extend_healthy_coverage(
            guild_id, "messages", now - timedelta(days=2), now
        )
        await telemetry_repo.extend_healthy_coverage(
            guild_id, "voice", now - timedelta(days=2), now
        )
        await telemetry_repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(
                    guild_id, now - timedelta(hours=3), human_messages=9, voice_member_minutes=14
                )
            ],
            now=now,
        )

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(guild_id, "7d", now=now)

        assert len(report.series) == 7
        for bucket in report.series[:5]:
            assert bucket.human_messages is None
            assert bucket.voice_member_minutes is None
        assert report.series[5].human_messages == 0
        assert report.series[5].voice_member_minutes == 0
        assert report.series[6].human_messages == 9
        assert report.series[6].voice_member_minutes == 14
        assert report.totals.human_messages == 9
        assert report.totals.voice_member_minutes == 14
        assert report.coverage["messages"].status == "partial"
        assert report.coverage["messages"].covered_ratio == pytest.approx(2 / 7)
    finally:
        await database.close()


async def test_analytics_service_coverage_all_range_merges_daily_and_hourly_history(
    tmp_path: Path,
) -> None:
    from marwie_bot.db.models import Guild, ModerationCase
    from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
    from marwie_bot.features.analytics.service import AnalyticsService
    from marwie_bot.features.configuration.repository import SQLAlchemyFeatureConfigRepository

    database, telemetry_repo = await _open_migrated_telemetry_repo(
        tmp_path, "service_cov_all_history.db"
    )
    try:
        now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
        guild_id = 1401
        old_day = truncate_to_utc_day(now - timedelta(days=120))
        feature_repo = SQLAlchemyFeatureConfigRepository(database)
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=guild_id))
            session.add(
                GuildActivityDaily(
                    guild_id=guild_id,
                    bucket_day=old_day,
                    human_messages=40,
                    voice_member_minutes=100,
                    hours_covered=24,
                    updated_at=now,
                )
            )
            # Also add a moderation case mid-day on old_day to verify partial-day overlap works.
            session.add(
                ModerationCase(
                    guild_id=guild_id,
                    action="warn",
                    target_id=10,
                    moderator_id=20,
                    reason="history",
                    created_at=old_day + timedelta(hours=12),
                )
            )
        await feature_repo.set(
            guild_id,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "public_non_sensitive"},
        )
        await telemetry_repo.flush_hourly_deltas(
            [
                HourlyActivityDelta(
                    guild_id, now - timedelta(hours=2), human_messages=6, voice_member_minutes=15
                )
            ],
            now=now,
        )
        await telemetry_repo.extend_healthy_coverage(guild_id, "messages", old_day, now)
        await telemetry_repo.extend_healthy_coverage(guild_id, "voice", old_day, now)

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        assert await service.repository.earliest_activity_at(guild_id) == old_day

        all_report = await service.range_report(guild_id, "all", now=now)
        assert all_report.totals.human_messages == 46
        assert all_report.totals.voice_member_minutes == 115
        assert all_report.coverage["messages"].status == "complete"
        assert all_report.coverage["voice"].status == "complete"

        dashboard = await service.dashboard(guild_id, now=now)
        assert dashboard.ranges["all"].totals.human_messages == 46
        assert dashboard.ranges["all"].totals.voice_member_minutes == 115
    finally:
        await database.close()


async def test_setup_telemetry_updates_config_atomically_and_invalidates_cache(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock, MagicMock

    import discord
    from discord import app_commands

    from marwie_bot.features.configuration.cog import ConfigurationCog
    from marwie_bot.features.configuration.repository import (
        SQLAlchemyFeatureConfigRepository,
        SQLAlchemyResourceRepository,
    )

    db_path = tmp_path / "setup_telemetry.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    try:
        guild_id = 1501
        feature_repo = SQLAlchemyFeatureConfigRepository(database)
        resource_repo = SQLAlchemyResourceRepository(database)
        features = FeatureConfigService(feature_repo)
        resources = ResourceService(resource_repo)
        telemetry_filter = ListenerEligibilityCache(resources, features)

        # Pre-seed Analytics flag with enabled=False and sibling config keys.
        await feature_repo.set(
            guild_id,
            FeatureName.ANALYTICS,
            False,
            {
                "report_cadence_hours": 24,
                "excluded_channel_ids": [900],
                "allowed_channel_ids": [100],
            },
        )
        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None

        cog = ConfigurationCog(
            MagicMock(),
            resources,
            features,
            MagicMock(),
            MagicMock(),
            telemetry_filter=telemetry_filter,
        )

        def _make_interaction(gid: int | None) -> tuple[Any, AsyncMock]:
            send_message = AsyncMock()
            interaction = SimpleNamespace(
                guild_id=gid,
                guild=SimpleNamespace(id=gid) if gid is not None else None,
                user=SimpleNamespace(id=777),
                response=SimpleNamespace(send_message=send_message),
            )
            return interaction, send_message

        # 1. Guild-only guard
        dm_interaction, dm_send = _make_interaction(None)
        await cast(Any, cog.set_telemetry).callback(cog, dm_interaction, enabled=True)
        dm_send.assert_awaited_once()
        assert dm_send.call_args.kwargs["ephemeral"] is True
        assert "only works in a server" in dm_send.call_args.args[0]

        # 2. Reject identical add_channel and remove_channel
        same_ch = SimpleNamespace(id=300, mention="<#300>")
        same_interaction, same_send = _make_interaction(guild_id)
        await cast(Any, cog.set_telemetry).callback(
            cog,
            same_interaction,
            enabled=True,
            add_channel=same_ch,
            remove_channel=same_ch,
        )
        same_send.assert_awaited_once()
        assert same_send.call_args.kwargs["ephemeral"] is True
        assert "same channel" in same_send.call_args.args[0].lower()

        # 3. Atomic update preserves enabled=False and sibling keys, updates mode and allowed channels, invalidates cache.
        add_ch = SimpleNamespace(id=200, mention="<#200>")
        ok_interaction, ok_send = _make_interaction(guild_id)
        await cast(Any, cog.set_telemetry).callback(
            cog,
            ok_interaction,
            enabled=True,
            mode=app_commands.Choice(name="public_non_sensitive", value="public_non_sensitive"),
            add_channel=add_ch,
            remove_channel=None,
        )
        assert telemetry_filter.get_cached(guild_id) is None
        ok_send.assert_awaited_once()
        assert ok_send.call_args.kwargs["ephemeral"] is True
        reply_text = ok_send.call_args.args[0].lower()
        assert "enabled" in reply_text
        assert "public_non_sensitive" in reply_text

        saved = await feature_repo.get(guild_id, FeatureName.ANALYTICS)
        assert saved is not None
        assert saved.enabled is False
        assert saved.config == {
            "report_cadence_hours": 24,
            "excluded_channel_ids": [900],
            "allowed_channel_ids": [100, 200],
            "passive_enabled": True,
            "allowlist_mode": "public_non_sensitive",
        }

        # 4. Removing a channel keeps existing mode and other channels.
        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None
        rem_ch = SimpleNamespace(id=100, mention="<#100>")
        rem_interaction, rem_send = _make_interaction(guild_id)
        await cast(Any, cog.set_telemetry).callback(
            cog,
            rem_interaction,
            enabled=True,
            mode=None,
            add_channel=None,
            remove_channel=rem_ch,
        )
        rem_send.assert_awaited_once()
        assert telemetry_filter.get_cached(guild_id) is None
        saved_after = await feature_repo.get(guild_id, FeatureName.ANALYTICS)
        assert saved_after is not None
        assert saved_after.config["allowed_channel_ids"] == [200]
        assert saved_after.config["allowlist_mode"] == "public_non_sensitive"

        # 5. set_feature, set_log_ignore, and _set_resource also invalidate telemetry_filter.
        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None
        feat_interaction, _ = _make_interaction(guild_id)
        await cast(Any, cog.set_feature).callback(
            cog, feat_interaction, FeatureName.ANALYTICS, True
        )
        assert telemetry_filter.get_cached(guild_id) is None

        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None
        ignore_interaction, _ = _make_interaction(guild_id)
        await cast(Any, cog.set_log_ignore).callback(
            cog, ignore_interaction, SimpleNamespace(id=500, mention="<#500>"), True
        )
        assert telemetry_filter.get_cached(guild_id) is None

        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None
        res_interaction, _ = _make_interaction(guild_id)
        await cog._set_resource(
            res_interaction,
            ResourceKey.MODERATION_LOG,
            ResourceType.CHANNEL,
            600,
            "<#600>",
        )
        assert telemetry_filter.get_cached(guild_id) is None

        # 6. Check parameter types and decorator choices on setup_group.
        telemetry_cmd = next(
            c for c in ConfigurationCog.setup_group.commands if c.name == "telemetry"
        )
        assert isinstance(telemetry_cmd, app_commands.Command)
        mode_param = next(p for p in telemetry_cmd.parameters if p.name == "mode")
        assert [c.value for c in mode_param.choices] == ["explicit", "public_non_sensitive"]
        assert discord.Permissions(administrator=True).administrator

        # 7. Corrupt existing analytics config recovers cleanly via /setup telemetry.
        await feature_repo.set(
            guild_id,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": "not-a-bool", "report_cadence_hours": 12},
        )
        await telemetry_filter.get_or_load(guild_id)
        rec_interaction, rec_send = _make_interaction(guild_id)
        await cast(Any, cog.set_telemetry).callback(
            cog,
            rec_interaction,
            enabled=True,
            mode=app_commands.Choice(name="explicit", value="explicit"),
            add_channel=SimpleNamespace(id=700, mention="<#700>"),
        )
        assert telemetry_filter.get_cached(guild_id) is None
        recovered = await feature_repo.get(guild_id, FeatureName.ANALYTICS)
        assert recovered is not None
        assert recovered.config["passive_enabled"] is True
        assert recovered.config["allowlist_mode"] == "explicit"
        assert recovered.config["allowed_channel_ids"] == [700]
        assert recovered.config["report_cadence_hours"] == 12
        rec_send.assert_awaited_once()

        # 8. auto_setup and AutoSetupMutationView.approve invalidate telemetry_filter.
        from marwie_bot.features.configuration.cog import AutoSetupMutationView
        from marwie_bot.features.configuration.provisioning import (
            AutoSetupPlan,
            DiscoveryAction,
            ProvisionKind,
            ResourceBlueprint,
            ResourceDiscovery,
        )

        blueprint = ResourceBlueprint(
            key=ResourceKey.MODERATION_LOG,
            kind=ProvisionKind.TEXT,
            name="mod-log",
            private=True,
        )
        plan = AutoSetupPlan(
            resources=(
                ResourceDiscovery(
                    blueprint=blueprint,
                    action=DiscoveryAction.CREATE,
                    target=None,
                    current=None,
                ),
            )
        )
        fake_provisioner = SimpleNamespace(
            discover=AsyncMock(return_value=plan),
            connect_existing=AsyncMock(return_value=[]),
            apply_mutations=AsyncMock(return_value=[]),
        )
        auto_cog = ConfigurationCog(
            MagicMock(),
            resources,
            features,
            cast(Any, fake_provisioner),
            MagicMock(),
            telemetry_filter=telemetry_filter,
        )
        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None
        auto_interaction = SimpleNamespace(
            guild=SimpleNamespace(id=guild_id),
            user=SimpleNamespace(id=777),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock(return_value=None)),
        )
        await cast(Any, auto_cog.auto_setup).callback(auto_cog, auto_interaction)
        assert telemetry_filter.get_cached(guild_id) is None

        await telemetry_filter.get_or_load(guild_id)
        assert telemetry_filter.get_cached(guild_id) is not None
        view = AutoSetupMutationView(
            invoker_id=777,
            guild_id=guild_id,
            provisioner=cast(Any, fake_provisioner),
            plan=plan,
            connected_results=[],
            role_panel_callback=AsyncMock(),
            telemetry_filter=telemetry_filter,
        )
        approve_interaction = SimpleNamespace(
            guild=SimpleNamespace(
                id=guild_id,
                fetch_member=AsyncMock(
                    return_value=SimpleNamespace(guild_permissions=discord.Permissions.all())
                ),
            ),
            user=SimpleNamespace(id=777),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await cast(Any, view.approve).callback(approve_interaction)
        assert telemetry_filter.get_cached(guild_id) is None

        collector = MagicMock()
        cog.telemetry_collector = collector
        await cast(Any, cog.set_telemetry).callback(cog, ok_interaction, enabled=False)
        collector.drop_guild_voice_sessions.assert_called_once()
        assert collector.drop_guild_voice_sessions.call_args.args[0] == guild_id
    finally:
        await database.close()


async def test_analytics_service_counts_opening_partial_hour_once(tmp_path: Path) -> None:
    from marwie_bot.db.job_state import SQLAlchemyJobStateRepository
    from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
    from marwie_bot.features.analytics.service import AnalyticsService
    from marwie_bot.features.configuration.repository import SQLAlchemyFeatureConfigRepository

    database, repo = await _open_migrated_telemetry_repo(tmp_path)
    try:
        guild_id = 1601
        start = datetime(2026, 11, 19, 10, 30, tzinfo=UTC)
        end = start + timedelta(days=1)
        collector = TelemetryCollector(
            repo, SQLAlchemyJobStateRepository(database), clock=lambda: end
        )
        collector.record_human_message(guild_id, start + timedelta(minutes=15))
        await collector.flush_once([])
        await SQLAlchemyFeatureConfigRepository(database).set(
            guild_id, FeatureName.ANALYTICS, True, {"passive_enabled": True}
        )
        await repo.extend_healthy_coverage(guild_id, "messages", start, end)
        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(guild_id, "1d", now=end)
        assert report.totals.human_messages == 1
        assert report.series[0].human_messages == 1
        async with database.unit_of_work() as session:
            session.add(
                GuildActivityDaily(
                    guild_id=guild_id,
                    bucket_day=truncate_to_utc_day(start),
                    human_messages=1,
                    voice_member_minutes=0,
                    hours_covered=1,
                    updated_at=end,
                )
            )

        report = await service.range_report(guild_id, "1d", now=end)
        assert report.totals.human_messages == 1
    finally:
        await database.close()


async def test_repository_retention_clips_coalesced_coverage(tmp_path: Path) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path)
    try:
        guild_id = 1602
        now = datetime(2026, 11, 19, 12, tzinfo=UTC)
        cutoff = truncate_to_utc_day(now) - timedelta(days=365)
        start = cutoff - timedelta(days=1)
        end = cutoff + timedelta(days=1)
        await repo.extend_healthy_coverage(guild_id, "messages", start, now)
        await repo.rollup_and_prune(now)

        expired = await repo.coverage_windows(guild_id, "messages", start, cutoff)
        assert (
            summarize_coverage(
                expired, period_start=start, period_end=cutoff, passive_enabled=True
            ).status
            == "unavailable"
        )
        straddling = await repo.coverage_windows(guild_id, "messages", start, end)
        assert (
            summarize_coverage(
                straddling, period_start=start, period_end=end, passive_enabled=True
            ).status
            == "partial"
        )
    finally:
        await database.close()


async def test_repository_retention_preserves_cutoff_point_drops(tmp_path: Path) -> None:
    database, repo = await _open_migrated_telemetry_repo(tmp_path)
    try:
        guild_id = 1603
        now = datetime(2026, 11, 19, 12, tzinfo=UTC)
        cutoff = datetime(2025, 11, 19, tzinfo=UTC)
        expired_start = cutoff - timedelta(days=1)
        retained_end = cutoff + timedelta(days=1)
        await repo.record_coverage(guild_id, "messages", expired_start, cutoff, "healthy")
        await repo.record_coverage(guild_id, "messages", cutoff, retained_end, "healthy")
        await repo.record_coverage(
            guild_id, "messages", cutoff, cutoff, "degraded_drops", dropped_events=4
        )

        await repo.rollup_and_prune(now)

        assert not await repo.coverage_windows(guild_id, "messages", expired_start, cutoff)
        retained = await repo.coverage_windows(guild_id, "messages", cutoff, retained_end)
        summary = summarize_coverage(
            retained, period_start=cutoff, period_end=retained_end, passive_enabled=True
        )
        assert summary.status == "partial"
        assert summary.covered_ratio == 1.0
        assert summary.dropped_events == 4
    finally:
        await database.close()
