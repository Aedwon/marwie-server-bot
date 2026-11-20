from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from sqlalchemy import select

from marwie_bot.config.resources import FeatureName
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.models import Guild
from marwie_bot.db.session import Database
from marwie_bot.features.configuration.repository import SQLAlchemyFeatureConfigRepository
from marwie_bot.features.configuration.schemas import (
    AnalyticsFeatureConfig,
    AnonymousQuestionsConfig,
    MessageLogsConfig,
    QuizFeatureConfig,
    ReputationConfig,
    ReputationThresholds,
)
from marwie_bot.features.configuration.service import FeatureConfigService


def test_reputation_thresholds_validation_and_mapping() -> None:
    defaults = ReputationThresholds()
    assert defaults == ReputationThresholds(builder=50, contributor=150, mentor=500)
    assert defaults.to_dict() == {"builder": 50, "contributor": 150, "mentor": 500}

    with pytest.raises(FrozenInstanceError):
        defaults.builder = 10  # type: ignore[misc]

    custom = ReputationThresholds(builder=10, contributor=20, mentor=30)
    assert custom.to_dict() == {"builder": 10, "contributor": 20, "mentor": 30}

    assert ReputationThresholds.from_config(None) == defaults
    assert ReputationThresholds.from_config({}) == defaults
    assert ReputationThresholds.from_config({"thresholds": {"builder": 40}}) == (
        ReputationThresholds(builder=40, contributor=150, mentor=500)
    )
    assert ReputationThresholds.from_config(
        {"thresholds": {"builder": 60, "contributor": 160, "mentor": 510}}
    ) == ReputationThresholds(builder=60, contributor=160, mentor=510)
    assert ReputationThresholds.from_config(
        {"builder": 70, "contributor": 170, "mentor": 520}
    ) == ReputationThresholds(builder=70, contributor=170, mentor=520)

    for bad_args in [
        (50, 50, 500),
        (150, 100, 500),
        (50, 500, 500),
        (0, 150, 500),
        (-1, 150, 500),
        (True, 150, 500),
        (1, False, 500),
        ("50", 150, 500),
        (50.5, 150, 500),
    ]:
        with pytest.raises(ValueError, match=r"Thresholds must increase|must be"):
            ReputationThresholds(*bad_args)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="must be an integer"):
        ReputationThresholds.from_config({"thresholds": {"builder": True}})
    with pytest.raises(ValueError, match="must be a mapping"):
        ReputationThresholds.from_config({"thresholds": "invalid"})

    rep_config = ReputationConfig.from_config(
        {"thresholds": {"builder": 25, "contributor": 75, "mentor": 250}}
    )
    assert rep_config.to_dict() == {"thresholds": {"builder": 25, "contributor": 75, "mentor": 250}}


def test_feature_config_schemas_validation() -> None:
    assert QuizFeatureConfig.from_config(None) == QuizFeatureConfig(interval_hours=None)
    assert QuizFeatureConfig.from_config({"interval_hours": 24}).to_dict() == {"interval_hours": 24}
    assert QuizFeatureConfig(interval_hours=1).interval_hours == 1
    assert QuizFeatureConfig(interval_hours=720).interval_hours == 720
    for bad_interval in [0, -1, 721, True, "24", 12.5]:
        with pytest.raises(ValueError, match="interval_hours must be"):
            QuizFeatureConfig(interval_hours=bad_interval)  # type: ignore[arg-type]

    assert MessageLogsConfig.from_config(None) == MessageLogsConfig(ignored_channel_ids=())
    logs = MessageLogsConfig.from_config({"ignored_channel_ids": [101, 202, 101]})
    assert logs.ignored_channel_ids == (101, 202)
    assert logs.to_dict() == {"ignored_channel_ids": [101, 202]}
    for bad_channels in [[0], [-5], [True], ["101"], "101", 101]:
        with pytest.raises(ValueError, match="ignored_channel_ids must be"):
            MessageLogsConfig.from_config({"ignored_channel_ids": bad_channels})

    anon_defaults = AnonymousQuestionsConfig.from_config(None)
    assert anon_defaults == AnonymousQuestionsConfig(daily_limit=3, cooldown_minutes=10)
    assert anon_defaults.to_dict() == {"daily_limit": 3, "cooldown_minutes": 10}
    assert AnonymousQuestionsConfig(daily_limit=20, cooldown_minutes=1440).daily_limit == 20
    bad_anon_cases: list[dict[str, object]] = [
        {"daily_limit": 0},
        {"daily_limit": 21},
        {"daily_limit": True},
        {"cooldown_minutes": 0},
        {"cooldown_minutes": 1441},
        {"cooldown_minutes": False},
    ]
    for bad_anon in bad_anon_cases:
        with pytest.raises(ValueError, match="must be"):
            AnonymousQuestionsConfig.from_config(bad_anon)

    analytics_defaults = AnalyticsFeatureConfig.from_config(None)
    assert analytics_defaults == AnalyticsFeatureConfig(
        passive_enabled=False,
        allowlist_mode="explicit",
        allowed_channel_ids=(),
        excluded_channel_ids=(),
        report_cadence_hours=168,
    )
    assert analytics_defaults.to_dict() == {
        "passive_enabled": False,
        "allowlist_mode": "explicit",
        "allowed_channel_ids": [],
        "excluded_channel_ids": [],
        "report_cadence_hours": 168,
    }
    analytics_custom = AnalyticsFeatureConfig.from_config(
        {
            "passive_enabled": True,
            "allowlist_mode": "public_non_sensitive",
            "allowed_channel_ids": [10, 20],
            "excluded_channel_ids": [30],
            "report_cadence_hours": 24,
        }
    )
    assert analytics_custom.allowed_channel_ids == (10, 20)
    assert analytics_custom.excluded_channel_ids == (30,)
    bad_analytics_cases: list[dict[str, object]] = [
        {"passive_enabled": "yes"},
        {"allowlist_mode": "everything"},
        {"allowed_channel_ids": [0]},
        {"excluded_channel_ids": [True]},
        {"report_cadence_hours": 0},
        {"report_cadence_hours": True},
    ]
    for bad_analytics in bad_analytics_cases:
        with pytest.raises(ValueError, match="must be"):
            AnalyticsFeatureConfig.from_config(bad_analytics)


async def test_patch_config_creates_guild_and_first_row_with_enabled_true(tmp_path: Path) -> None:
    db_path = tmp_path / "first_row.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    repo = SQLAlchemyFeatureConfigRepository(database)

    try:
        record = await repo.patch_config(
            123456,
            FeatureName.QUIZZES,
            {"interval_hours": 12},
        )
        assert record.guild_id == 123456
        assert record.feature is FeatureName.QUIZZES
        assert record.enabled is True
        assert record.config == {"interval_hours": 12}

        async with database.read_session() as session:
            guild = (
                await session.execute(select(Guild).where(Guild.guild_id == 123456))
            ).scalar_one_or_none()
            assert guild is not None

        persisted = await repo.get(123456, FeatureName.QUIZZES)
        assert persisted == record
    finally:
        await database.close()


async def test_patch_config_preserves_enabled_false_and_existing_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "preserve_enabled.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    repo = SQLAlchemyFeatureConfigRepository(database)

    try:
        await repo.set_enabled(777, FeatureName.ANALYTICS, False)
        await repo.patch_config(777, FeatureName.ANALYTICS, {"passive_enabled": True})
        updated = await repo.patch_config(777, FeatureName.ANALYTICS, {"report_cadence_hours": 24})

        assert updated.enabled is False
        assert updated.config == {"passive_enabled": True, "report_cadence_hours": 24}

        persisted = await repo.get(777, FeatureName.ANALYTICS)
        assert persisted is not None
        assert persisted.enabled is False
        assert persisted.config == {"passive_enabled": True, "report_cadence_hours": 24}
    finally:
        await database.close()


async def test_simultaneous_patch_config_calls_preserve_disjoint_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent_patch.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    repo = SQLAlchemyFeatureConfigRepository(database)
    service = FeatureConfigService(repo)

    try:
        await asyncio.gather(
            repo.patch_config(888, FeatureName.REPUTATION, {"a": 1}),
            repo.patch_config(888, FeatureName.REPUTATION, {"b": 2}),
        )
        persisted = await repo.get(888, FeatureName.REPUTATION)
        assert persisted is not None
        assert persisted.enabled is True
        assert persisted.config == {"a": 1, "b": 2}

        await asyncio.gather(
            service.update_config(888, FeatureName.REPUTATION, {"c": 3}),
            service.update_config(888, FeatureName.REPUTATION, {"d": 4}),
        )
        persisted_after_service = await repo.get(888, FeatureName.REPUTATION)
        assert persisted_after_service is not None
        assert persisted_after_service.config == {"a": 1, "b": 2, "c": 3, "d": 4}
    finally:
        await database.close()


async def test_patch_config_participates_in_unit_of_work_and_ambient_transaction_rollback(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "uow_rollback.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    repo = SQLAlchemyFeatureConfigRepository(database)
    service = FeatureConfigService(repo)

    async def _abort_uow() -> None:
        async with database.unit_of_work() as session:
            await repo.patch_config(
                999,
                FeatureName.MESSAGE_LOGS,
                {"ignored_channel_ids": [111]},
                session=session,
            )
            raise RuntimeError("abort uow")

    async def _abort_service_uow() -> None:
        async with database.unit_of_work() as session:
            await service.set_enabled(999, FeatureName.MESSAGE_LOGS, False, session=session)
            await service.update_config(
                999,
                FeatureName.MESSAGE_LOGS,
                {"ignored_channel_ids": [333]},
                session=session,
            )
            raise RuntimeError("abort service uow")

    try:
        with pytest.raises(RuntimeError, match="abort uow"):
            await _abort_uow()

        assert await repo.get(999, FeatureName.MESSAGE_LOGS) is None

        async with database.unit_of_work() as session:
            await repo.patch_config(
                999,
                FeatureName.MESSAGE_LOGS,
                {"ignored_channel_ids": [222]},
                session=session,
            )

        committed = await repo.get(999, FeatureName.MESSAGE_LOGS)
        assert committed is not None
        assert committed.config == {"ignored_channel_ids": [222]}

        with pytest.raises(RuntimeError, match="abort service uow"):
            await _abort_service_uow()

        after_ambient_rollback = await repo.get(999, FeatureName.MESSAGE_LOGS)
        assert after_ambient_rollback is not None
        assert after_ambient_rollback.enabled is True
        assert after_ambient_rollback.config == {"ignored_channel_ids": [222]}
    finally:
        await database.close()
