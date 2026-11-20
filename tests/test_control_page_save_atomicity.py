from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.config.resources import FeatureName
from marwie_bot.config.settings import Settings
from marwie_bot.db.base import Base
from marwie_bot.db.session import Database
from marwie_bot.features.configuration.repository import (
    SQLAlchemyFeatureConfigRepository,
)
from marwie_bot.features.configuration.service import FeatureConfigService
from marwie_bot.features.control_plane.domain import (
    ControlActionRecord,
    ControlActionStatus,
    ControlActionType,
)
from marwie_bot.features.control_plane.page_revisions import page_revision
from marwie_bot.features.control_plane.page_save_executor import PageSaveExecutor
from marwie_bot.features.control_plane.repository import SQLAlchemyControlRepository
from marwie_bot.features.control_plane.snapshot import GuildSnapshotBuilder
from marwie_bot.runtime import BotRuntime

GUILD_ID = 123
ACTOR_ID = 456
PAGE_KEY = "/control/community/reputation"

INITIAL_THRESHOLDS = {
    "builder": 50,
    "contributor": 150,
    "mentor": 500,
}
UPDATED_THRESHOLDS = {
    "builder": 60,
    "contributor": 160,
    "mentor": 510,
}


async def _database(path: Path | str = ":memory:") -> Database:
    database = Database(f"sqlite+aiosqlite:///{path}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return database


class RepositoryBackedSnapshots:
    def __init__(
        self,
        repository: SQLAlchemyFeatureConfigRepository,
    ) -> None:
        self.repository = repository

    async def build(self, guild: object, *, session: AsyncSession | None = None) -> dict[str, Any]:
        record = await self.repository.get(
            guild.id,  # type: ignore[attr-defined]
            FeatureName.REPUTATION,
            session=session,
        )
        assert record is not None
        return {
            "features": [
                {
                    "name": "reputation",
                    "enabled": record.enabled,
                }
            ],
            "reputation": {
                "thresholds": dict(
                    record.config.get(
                        "thresholds",
                        INITIAL_THRESHOLDS,
                    )
                )
            },
        }


class RepositoryBackedExecutor:
    def __init__(
        self,
        database: Database,
        repository: SQLAlchemyFeatureConfigRepository,
        *,
        fail_threshold_update: bool,
    ) -> None:
        self.features = FeatureConfigService(repository)
        self.control = SQLAlchemyControlRepository(database)
        self.fail_threshold_update = fail_threshold_update

    async def _actor(self, guild: object, actor_id: int) -> object:
        del guild, actor_id
        return object()

    def _require_actor_permission(
        self,
        actor: object,
        action_type: ControlActionType,
    ) -> None:
        del actor, action_type

    async def execute(
        self,
        action: ControlActionRecord,
        *,
        session: AsyncSession | None = None,
        guild: object | None = None,
        actor: object | None = None,
    ) -> dict[str, Any]:
        if action.action_type is ControlActionType.SET_FEATURE:
            record = await self.features.set_enabled(
                action.guild_id,
                FeatureName.REPUTATION,
                bool(action.payload["enabled"]),
                session=session,
            )
            return {
                "feature": "reputation",
                "enabled": record.enabled,
            }

        if action.action_type is ControlActionType.SET_REPUTATION_THRESHOLDS:
            if self.fail_threshold_update:
                raise ValueError("simulated later database mutation failure")

            values = {
                "builder": int(action.payload["builder"]),
                "contributor": int(action.payload["contributor"]),
                "mentor": int(action.payload["mentor"]),
            }
            await self.features.update_config(
                action.guild_id,
                FeatureName.REPUTATION,
                {"thresholds": values},
                session=session,
            )
            return {"thresholds": values}

        raise AssertionError(f"Unexpected nested action: {action.action_type}")


def _action(base_revision: str) -> ControlActionRecord:
    now = datetime.now(UTC)
    return ControlActionRecord(
        id="page-save-atomicity",
        guild_id=GUILD_ID,
        actor_id=ACTOR_ID,
        action_type=ControlActionType.SAVE_PAGE,
        payload={
            "page_key": PAGE_KEY,
            "base_revision": base_revision,
            "changes": [
                {
                    "action_type": ControlActionType.SET_FEATURE.value,
                    "payload": {
                        "feature": "reputation",
                        "enabled": True,
                    },
                },
                {
                    "action_type": (ControlActionType.SET_REPUTATION_THRESHOLDS.value),
                    "payload": UPDATED_THRESHOLDS,
                },
            ],
        },
        idempotency_key="page-save-atomicity",
        status=ControlActionStatus.CLAIMED,
        claimed_by="test-worker",
        result=None,
        user_error=None,
        error_reference=None,
        created_at=now,
        claimed_at=now,
        finished_at=None,
    )


async def _seed(
    repository: SQLAlchemyFeatureConfigRepository,
) -> None:
    await repository.set(
        GUILD_ID,
        FeatureName.REPUTATION,
        False,
        {"thresholds": INITIAL_THRESHOLDS},
    )


async def test_db_only_page_save_rolls_back_real_repository_mutations_together() -> None:
    database = await _database()
    repository = SQLAlchemyFeatureConfigRepository(database)

    try:
        await _seed(repository)

        guild = SimpleNamespace(id=GUILD_ID)
        snapshots = RepositoryBackedSnapshots(repository)
        before = await snapshots.build(guild)
        base_revision = page_revision(before, PAGE_KEY)

        nested = RepositoryBackedExecutor(
            database,
            repository,
            fail_threshold_update=True,
        )
        executor = PageSaveExecutor(
            bot=SimpleNamespace(get_guild=lambda guild_id: guild if guild_id == GUILD_ID else None),
            executor=nested,  # type: ignore[arg-type]
            snapshots=snapshots,  # type: ignore[arg-type]
        )

        result = await executor.execute(
            _action(base_revision),
        )

        persisted = await repository.get(
            GUILD_ID,
            FeatureName.REPUTATION,
        )
        assert persisted is not None

        # Mandatory rollback proof: the first mutation must not survive
        # failure of the later compatible DB-only mutation.
        assert persisted.enabled is False
        assert persisted.config["thresholds"] == INITIAL_THRESHOLDS

        assert result["outcome"] == "partial"
        assert result["applied_indices"] == []
        assert result["failed_indices"] == [1]
        assert result["items"][0]["status"] == "rolled_back"
        assert result["revision"] == base_revision
    finally:
        await database.close()


async def test_db_only_page_save_commits_real_repository_mutations_together() -> None:
    database = await _database()
    repository = SQLAlchemyFeatureConfigRepository(database)

    try:
        await _seed(repository)

        guild = SimpleNamespace(id=GUILD_ID)
        snapshots = RepositoryBackedSnapshots(repository)
        before = await snapshots.build(guild)
        base_revision = page_revision(before, PAGE_KEY)

        nested = RepositoryBackedExecutor(
            database,
            repository,
            fail_threshold_update=False,
        )
        executor = PageSaveExecutor(
            bot=SimpleNamespace(get_guild=lambda guild_id: guild if guild_id == GUILD_ID else None),
            executor=nested,  # type: ignore[arg-type]
            snapshots=snapshots,  # type: ignore[arg-type]
        )

        result = await executor.execute(
            _action(base_revision),
        )

        persisted = await repository.get(
            GUILD_ID,
            FeatureName.REPUTATION,
        )
        assert persisted is not None
        assert persisted.enabled is True
        assert persisted.config["thresholds"] == UPDATED_THRESHOLDS

        assert result["outcome"] == "saved"
        assert result["applied_indices"] == [0, 1]
        assert result["failed_indices"] == []
        assert result["revision"] != base_revision
    finally:
        await database.close()


def _real_snapshots(database: Database) -> tuple[discord.Guild, GuildSnapshotBuilder]:
    runtime = BotRuntime.create(
        database,
        Settings(_env_file=None, database_url=database.url),  # type: ignore[call-arg]
    )
    guild = cast(
        discord.Guild,
        SimpleNamespace(
            id=GUILD_ID,
            name="Test",
            icon=None,
            owner_id=ACTOR_ID,
            features=[],
            me=None,
            channels=[],
            categories=[],
            text_channels=[],
            voice_channels=[],
            forums=[],
            roles=[],
            members=[],
            chunked=True,
        ),
    )
    return guild, GuildSnapshotBuilder(
        resources=runtime.resources,
        features=runtime.features,
        tickets=runtime.tickets,
        ai_sources=runtime.ai_sources,
        control=runtime.control,
        provisioner=runtime.provisioner,
        settings=runtime.settings,
        quizzes=runtime.quizzes,
    )


async def test_snapshot_serializes_feature_snowflakes_as_json_strings(tmp_path: Path) -> None:
    database = await _database(tmp_path / "snapshot.db")
    try:
        repository = SQLAlchemyFeatureConfigRepository(database)
        snowflake = 1234567890123456789
        await repository.set(
            GUILD_ID, FeatureName.MESSAGE_LOGS, True, {"ignored_channel_ids": [snowflake]}
        )
        await repository.set(
            GUILD_ID,
            FeatureName.ANALYTICS,
            True,
            {
                "allowed_channel_ids": [snowflake],
                "excluded_channel_ids": [snowflake + 1],
                "report_cadence_hours": 24,
                "nested": {"owner_id": snowflake, "notify_role_ids": [snowflake], "enabled": True},
            },
        )
        guild, snapshots = _real_snapshots(database)
        snapshot = json.loads(json.dumps(await snapshots.build(guild)))
        configs = {row["name"]: row["config"] for row in snapshot["features"]}

        assert configs["message_logs"] == {"ignored_channel_ids": ["1234567890123456789"]}
        assert configs["analytics"] == {
            "allowed_channel_ids": ["1234567890123456789"],
            "excluded_channel_ids": ["1234567890123456790"],
            "report_cadence_hours": 24,
            "nested": {
                "owner_id": "1234567890123456789",
                "notify_role_ids": ["1234567890123456789"],
                "enabled": True,
            },
        }
        assert configs["analytics"]["nested"]["enabled"] is True
    finally:
        await database.close()


async def test_page_save_conflicts_after_discord_edit_during_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = await _database(tmp_path / "page-save.db")
    repository = SQLAlchemyFeatureConfigRepository(database)
    try:
        await _seed(repository)
        guild, snapshots = _real_snapshots(database)
        base_revision = page_revision(await snapshots.build(guild), PAGE_KEY)
        nested = RepositoryBackedExecutor(database, repository, fail_threshold_update=False)
        executor = PageSaveExecutor(
            bot=SimpleNamespace(get_guild=lambda _guild_id: guild),
            executor=nested,  # type: ignore[arg-type]
            snapshots=snapshots,
        )
        preflight = executor._preflight
        discord_thresholds = {"builder": 70, "contributor": 170, "mentor": 520}

        async def preflight_with_discord_edit(*args: Any) -> None:
            await preflight(*args)
            await nested.features.update_config(
                GUILD_ID, FeatureName.REPUTATION, {"thresholds": discord_thresholds}
            )

        monkeypatch.setattr(executor, "_preflight", preflight_with_discord_edit)
        result = await executor.execute(_action(base_revision))
        persisted = await repository.get(GUILD_ID, FeatureName.REPUTATION)

        assert result["outcome"] == "conflict"
        assert result["current_revision"] != base_revision
        assert result["items"] == result["applied_indices"] == result["failed_indices"] == []
        assert persisted is not None
        assert persisted.enabled is False
        assert persisted.config["thresholds"] == discord_thresholds
    finally:
        await database.close()
