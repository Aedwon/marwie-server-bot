from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from alembic import command
from alembic.config import Config
from discord.ext import commands
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.config.resources import FeatureName, ResourceKey, ResourceType
from marwie_bot.config.settings import Settings
from marwie_bot.db.helpers import ensure_guild
from marwie_bot.db.job_state import SQLAlchemyJobStateRepository
from marwie_bot.db.migrations import PROJECT_ROOT, upgrade_database
from marwie_bot.db.models import (
    AIUpdateItem,
    AIUpdateSource,
    FeatureFlag,
    ModerationCase,
    PomodoroSession,
    QuizAnswer,
    QuizSession,
    ReputationEvent,
    ReputationTotal,
    ShowcaseSpotlight,
    Ticket,
    TicketEvent,
)
from marwie_bot.db.session import Database, normalize_database_url
from marwie_bot.db.types import ensure_utc
from marwie_bot.features.ai_updates.cog import AIUpdatesCog
from marwie_bot.features.ai_updates.repository import SQLAlchemyAIUpdatesRepository
from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
from marwie_bot.features.configuration.cog import AutoSetupMutationView
from marwie_bot.features.configuration.provisioning import AutoSetupPlan
from marwie_bot.features.configuration.repository import (
    SQLAlchemyFeatureConfigRepository,
    SQLAlchemyResourceRepository,
)
from marwie_bot.features.configuration.service import (
    FeatureConfigRecord,
    FeatureConfigService,
    GuildResourceRecord,
    ResourceService,
)
from marwie_bot.features.control_plane.domain import (
    ControlActionRecord,
    ControlActionStatus,
    ControlActionType,
)
from marwie_bot.features.control_plane.executor import ControlActionExecutor
from marwie_bot.features.control_plane.page_revisions import page_revision
from marwie_bot.features.control_plane.page_save_contract import PAGE_SAVE_ACTIONS_BY_PAGE
from marwie_bot.features.control_plane.page_save_executor import PageSaveExecutor
from marwie_bot.features.coworking.cog import CoworkingCog
from marwie_bot.features.coworking.repository import SQLAlchemyPomodoroRepository
from marwie_bot.features.coworking.service import CoworkingService
from marwie_bot.features.moderation.cog import ModerationCog
from marwie_bot.features.moderation.repository import SQLAlchemyModerationRepository
from marwie_bot.features.moderation.service import ModerationService
from marwie_bot.features.quizzes.cog import QuizzesCog
from marwie_bot.features.quizzes.repository import SQLAlchemyQuizRepository
from marwie_bot.features.quizzes.service import QuizService
from marwie_bot.features.quizzes.views import QuizAnswerView
from marwie_bot.features.reputation.repository import SQLAlchemyReputationRepository
from marwie_bot.features.reputation.role_sync import ReputationRoleSyncService
from marwie_bot.features.reputation.service import ReputationService
from marwie_bot.features.showcase.cog import ShowcaseCog
from marwie_bot.features.showcase.repository import SQLAlchemyShowcaseRepository
from marwie_bot.features.tickets.cog import TicketsCog
from marwie_bot.features.tickets.service import TicketTypeRecord
from marwie_bot.features.tickets.views import (
    TicketControlsView,
    TicketPanelView,
    TicketTypeSelect,
    TicketTypeView,
)
from marwie_bot.features.voice.cog import VoiceCog
from marwie_bot.runtime import BotRuntime
from marwie_bot.shared.errors import PermissionDeniedError


class _FakeRoleSync:
    def __init__(self) -> None:
        self.calls: list[tuple[discord.Member, int]] = []

    async def sync_member(self, member: discord.Member, points: int) -> None:
        self.calls.append((member, points))


class _FakeReputationService:
    def __init__(self, total: int = 42) -> None:
        self.total = total
        self.calls: list[tuple[int, int, str, int, int | None, str | None]] = []

    async def award(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        points: int,
        *,
        actor_id: int | None = None,
        source_ref: str | None = None,
    ) -> int:
        self.calls.append((guild_id, user_id, kind, points, actor_id, source_ref))
        return self.total


async def test_reputation_concurrent_awards_have_zero_lost_updates(tmp_path: Path) -> None:
    db_path = tmp_path / "reputation_awards.db"
    database_url = f"sqlite:///{db_path}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        repository = SQLAlchemyReputationRepository(database)
        service = ReputationService(repository)
        guild_id = 1001
        user_id = 2002

        results = await asyncio.gather(
            *(
                service.award(
                    guild_id,
                    user_id,
                    "staff_award",
                    7,
                    actor_id=9001,
                    source_ref=f"award:{idx}",
                )
                for idx in range(10)
            )
        )
        assert len(results) == 10

        async with database.read_session() as session:
            total_row = (
                await session.execute(
                    select(ReputationTotal).where(
                        ReputationTotal.guild_id == guild_id,
                        ReputationTotal.user_id == user_id,
                    )
                )
            ).scalar_one()
            events = (
                (
                    await session.execute(
                        select(ReputationEvent).where(
                            ReputationEvent.guild_id == guild_id,
                            ReputationEvent.user_id == user_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert total_row.total_points == 70
            assert len(events) == 10
    finally:
        await database.close()


async def test_reputation_concurrent_award_message_respects_cooldown(tmp_path: Path) -> None:
    db_path = tmp_path / "reputation_cooldown.db"
    database_url = f"sqlite:///{db_path}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        repository = SQLAlchemyReputationRepository(database)
        service = ReputationService(repository)
        guild_id = 1001
        user_id = 3003

        results = await asyncio.gather(
            *(service.award_message(guild_id, user_id, f"message:{idx}") for idx in range(5))
        )
        assert results.count(1) == 1
        assert results.count(None) == 4
        assert await repository.total(guild_id, user_id) == 1
    finally:
        await database.close()


async def test_reputation_role_sync_service_syncs_roles_and_survives_http_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guild_id = 555
    builder_role = MagicMock(spec=discord.Role)
    builder_role.id = 101
    contributor_role = MagicMock(spec=discord.Role)
    contributor_role.id = 102
    mentor_role = MagicMock(spec=discord.Role)
    mentor_role.id = 103
    roles_by_id = {
        builder_role.id: builder_role,
        contributor_role.id: contributor_role,
        mentor_role.id: mentor_role,
    }

    resources = MagicMock(spec=ResourceService)
    resource_map = {
        ResourceKey.BUILDER_ROLE: GuildResourceRecord(
            guild_id, ResourceKey.BUILDER_ROLE, ResourceType.ROLE, builder_role.id, 1
        ),
        ResourceKey.CONTRIBUTOR_ROLE: GuildResourceRecord(
            guild_id, ResourceKey.CONTRIBUTOR_ROLE, ResourceType.ROLE, contributor_role.id, 1
        ),
        ResourceKey.MENTOR_ROLE: GuildResourceRecord(
            guild_id, ResourceKey.MENTOR_ROLE, ResourceType.ROLE, mentor_role.id, 1
        ),
    }
    resources.get = AsyncMock(side_effect=lambda _gid, key: resource_map.get(key))

    features = MagicMock(spec=FeatureConfigService)
    features.get = AsyncMock(
        return_value=FeatureConfigRecord(
            guild_id,
            FeatureName.REPUTATION,
            True,
            {"thresholds": {"builder": 10, "contributor": 25, "mentor": 50}},
        )
    )

    service = ReputationRoleSyncService(resources, features)

    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.get_role = MagicMock(side_effect=lambda role_id: roles_by_id.get(role_id))

    member = MagicMock(spec=discord.Member)
    member.id = 777
    member.guild = guild
    member.roles = [mentor_role]
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()

    await service.sync_member(member, 30)

    added_roles = [call.args[0] for call in member.add_roles.await_args_list]
    removed_roles = [call.args[0] for call in member.remove_roles.await_args_list]
    assert added_roles == [builder_role, contributor_role]
    assert removed_roles == [mentor_role]

    failing_response = MagicMock()
    failing_response.status = 403
    failing_response.reason = "Forbidden"
    failing_member = MagicMock(spec=discord.Member)
    failing_member.id = 888
    failing_member.guild = guild
    failing_member.roles = []
    failing_member.add_roles = AsyncMock(
        side_effect=discord.HTTPException(failing_response, "Missing Permissions")
    )
    failing_member.remove_roles = AsyncMock()

    with caplog.at_level(logging.WARNING):
        await service.sync_member(failing_member, 60)

    assert any(record.levelno == logging.WARNING for record in caplog.records)


async def test_control_executor_adjust_reputation_uses_role_sync_service_without_get_cog() -> None:
    def _forbid_get_cog(_name: str) -> object:
        raise AssertionError("get_cog must not be called")

    member = MagicMock(spec=discord.Member)
    member.id = 4242
    actor = MagicMock(spec=discord.Member)
    actor.id = 9001

    guild = MagicMock(spec=discord.Guild)
    guild.id = 1001
    guild.get_member = MagicMock(side_effect=lambda uid: member if uid == member.id else None)

    bot = cast(commands.Bot, SimpleNamespace(get_cog=_forbid_get_cog))
    reputation = _FakeReputationService(total=85)
    role_sync = _FakeRoleSync()

    executor = ControlActionExecutor(
        bot=bot,
        settings=cast(Any, object()),
        resources=cast(Any, object()),
        features=cast(Any, object()),
        provisioner=cast(Any, object()),
        tickets=cast(Any, object()),
        reputation=cast(Any, reputation),
        quizzes=cast(Any, object()),
        ai_sources=cast(Any, object()),
        control=cast(Any, object()),
        role_sync=cast(Any, role_sync),
    )

    result = await executor._adjust_reputation(
        guild,
        actor,
        {"member_id": member.id, "points": 15, "reason": "Helpful code review"},
    )

    assert result == {"member_id": member.id, "total": 85}
    assert reputation.calls == [
        (guild.id, member.id, "staff_award", 15, actor.id, "Helpful code review")
    ]
    assert role_sync.calls == [(member, 85)]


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


async def test_migration_0011_downgrade_preserves_quiz_answers(tmp_path: Path) -> None:
    db_path = tmp_path / "migration_0011_downgrade.db"
    db_url = f"sqlite:///{db_path}"
    await _run_alembic(db_url, "upgrade", "20261119_0010")

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("INSERT INTO guilds (guild_id) VALUES (?)", (1001,))
        conn.execute(
            """
            INSERT INTO quiz_questions
                (guild_id, category, prompt, option_a, option_b, option_c, option_d, correct_index, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (1001, "python", "Q?", "A", "B", "C", "D", 0, 1),
        )
        question_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO quiz_sessions
                (guild_id, channel_id, message_id, question_id, status, starts_at, closes_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1001,
                2001,
                3001,
                question_id,
                "open",
                "2026-11-19 10:00:00.000000",
                "2026-11-19 11:00:00.000000",
            ),
        )
        session_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        answer_ids: list[int] = []
        for user_id, answer_index, is_correct in [(4001, 0, 1), (4002, 1, 0)]:
            conn.execute(
                """
                INSERT INTO quiz_answers
                    (session_id, guild_id, user_id, answer_index, is_correct, answered_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, 1001, user_id, answer_index, is_correct, "2026-11-19 10:05:00.000000"),
            )
            answer_ids.append(int(conn.execute("SELECT last_insert_rowid()").fetchone()[0]))
        conn.commit()

    await _run_alembic(db_url, "upgrade", "20261119_0011")
    await _run_alembic(db_url, "downgrade", "20261119_0010")

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        remaining_ids = [
            int(row[0])
            for row in conn.execute("SELECT id FROM quiz_answers ORDER BY id").fetchall()
        ]
        assert remaining_ids == answer_ids
        quiz_session_cols = {
            str(row[1]) for row in conn.execute('PRAGMA table_info("quiz_sessions")').fetchall()
        }
        assert "result_posted_at" not in quiz_session_cols


@pytest.mark.parametrize("partial_upgrade", [False, True])
async def test_migration_0011_legacy_backfills_and_showcase_dedupe(
    tmp_path: Path, partial_upgrade: bool
) -> None:
    db_path = tmp_path / "migration_0011_backfill.db"
    db_url = f"sqlite:///{db_path}"
    await _run_alembic(db_url, "upgrade", "20261119_0010")

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("INSERT INTO guilds (guild_id) VALUES (?)", (1001,))
        conn.execute(
            """
            INSERT INTO quiz_questions
                (guild_id, category, prompt, option_a, option_b, option_c, option_d, correct_index, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (1001, "python", "Q?", "A", "B", "C", "D", 0, 1),
        )
        question_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO quiz_sessions
                (guild_id, channel_id, message_id, question_id, status, starts_at, closes_at, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1001,
                2001,
                3001,
                question_id,
                "closed",
                "2026-11-18 10:00:00.000000",
                "2026-11-18 11:00:00.000000",
                "2026-11-18 11:00:05.000000",
            ),
        )
        closed_quiz_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO quiz_sessions
                (guild_id, channel_id, message_id, question_id, status, starts_at, closes_at, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1001,
                2001,
                3002,
                question_id,
                "open",
                "2026-11-19 10:00:00.000000",
                "2026-11-19 11:00:00.000000",
                None,
            ),
        )
        open_quiz_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        conn.execute(
            """
            INSERT INTO ai_update_sources (guild_id, name, url, category, enabled)
            VALUES (?, ?, ?, ?, ?)
            """,
            (1001, "Feed", "https://example.test/feed.xml", "ai", 1),
        )
        source_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO ai_update_items
                (guild_id, source_id, dedupe_key, title, url, posted_message_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1001,
                source_id,
                "k1",
                "Posted",
                "https://example.test/1",
                999,
                "2026-11-18 12:00:00.000000",
            ),
        )
        conn.execute(
            """
            INSERT INTO ai_update_items
                (guild_id, source_id, dedupe_key, title, url, posted_message_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1001,
                source_id,
                "k2",
                "Legacy Unposted",
                "https://example.test/2",
                None,
                "2026-11-18 12:00:00.000000",
            ),
        )

        conn.execute(
            """
            INSERT INTO moderation_cases
                (guild_id, action, target_id, moderator_id, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (1001, "warn", 5001, 6001, "legacy", "2026-11-18 12:00:00.000000"),
        )

        conn.execute(
            """
            INSERT INTO showcase_spotlights
                (guild_id, thread_id, posted_message_id, selected_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (1001, 5555, None, 6001, "2026-11-18 12:00:00.000000"),
        )
        conn.execute(
            """
            INSERT INTO showcase_spotlights
                (guild_id, thread_id, posted_message_id, selected_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (1001, 5555, 777, 6001, "2026-11-18 12:01:00.000000"),
        )
        if partial_upgrade:
            conn.execute("ALTER TABLE quiz_sessions ADD COLUMN result_posted_at VARCHAR(32)")
            conn.execute(
                "ALTER TABLE ai_update_items ADD COLUMN delivery_status "
                "VARCHAR(24) NOT NULL DEFAULT 'pending'"
            )
            conn.execute(
                "UPDATE ai_update_items SET delivery_status = 'posting' WHERE dedupe_key = 'k2'"
            )
        conn.commit()

    await _run_alembic(db_url, "upgrade", "head")

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        durability_columns = {
            "quiz_sessions": {"result_posted_at"},
            "ai_update_items": {"delivery_status", "delivery_attempts", "last_error"},
            "ai_update_sources": {"last_error_at", "last_error"},
            "pomodoro_sessions": {"completed_at", "delivery_status"},
            "moderation_cases": {"delivery_status"},
        }
        for table, expected in durability_columns.items():
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            assert expected <= columns

        closed_result_posted = conn.execute(
            "SELECT result_posted_at FROM quiz_sessions WHERE id = ?", (closed_quiz_id,)
        ).fetchone()
        open_result_posted = conn.execute(
            "SELECT result_posted_at FROM quiz_sessions WHERE id = ?", (open_quiz_id,)
        ).fetchone()
        assert closed_result_posted is not None
        assert closed_result_posted[0] is not None
        assert open_result_posted == (None,)

        ai_rows = conn.execute(
            "SELECT dedupe_key, delivery_status, delivery_attempts FROM ai_update_items ORDER BY dedupe_key"
        ).fetchall()
        assert ai_rows == [
            ("k1", "posted", 0),
            ("k2", "posting" if partial_upgrade else "legacy_unposted", 0),
        ]

        mod_status = conn.execute("SELECT delivery_status FROM moderation_cases").fetchone()
        assert mod_status == ("applied",)

        spotlights = conn.execute(
            "SELECT guild_id, thread_id, posted_message_id FROM showcase_spotlights"
        ).fetchall()
        assert spotlights == [(1001, 5555, 777)]
        schema = conn.execute(
            "SELECT sql FROM sqlite_schema WHERE name = 'showcase_spotlights'"
        ).fetchone()[0]
        assert "uq_showcase_spotlights_guild_thread" in schema

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO showcase_spotlights
                    (guild_id, thread_id, posted_message_id, selected_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (1001, 5555, 888, 6001, "2026-11-19 12:00:00.000000"),
            )


async def test_quiz_submit_answer_with_reward_rolls_back_both_tables_on_failure(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "quiz_atomic_rollback.db"
    database_url = f"sqlite:///{db_path}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        async with database.unit_of_work() as session:
            await ensure_guild(session, 1001)

        quiz_repo = SQLAlchemyQuizRepository(database)
        quiz_service = QuizService(quiz_repo)
        question = await quiz_repo.add_question(
            1001,
            "python",
            "What is 1+1?",
            ("1", "2", "3", "4"),
            1,
            None,
        )
        quiz_session = await quiz_repo.create_session(
            1001,
            2001,
            question.id,
            datetime.now(UTC) + timedelta(hours=1),
        )
        await quiz_repo.attach_message(quiz_session.id, 9001)

        class _FailingReputationService(ReputationService):
            async def award(
                self,
                guild_id: int,
                user_id: int,
                kind: str,
                points: int,
                *,
                actor_id: int | None = None,
                source_ref: str | None = None,
                session: Any = None,
            ) -> int:
                await super().award(
                    guild_id,
                    user_id,
                    kind,
                    points,
                    actor_id=actor_id,
                    source_ref=source_ref,
                    session=session,
                )
                raise RuntimeError("boom")

        failing_rep = _FailingReputationService(SQLAlchemyReputationRepository(database))

        with pytest.raises(RuntimeError, match="boom"):
            await quiz_service.submit_answer_with_reward(
                9001,
                1001,
                7001,
                1,
                reputation=failing_rep,
                database=database,
            )

        async with database.read_session() as session:
            answer_count = (await session.execute(select(func.count(QuizAnswer.id)))).scalar_one()
            rep_event_count = (
                await session.execute(select(func.count(ReputationEvent.id)))
            ).scalar_one()
            rep_total_count = (
                await session.execute(select(func.count(ReputationTotal.user_id)))
            ).scalar_one()
            assert answer_count == 0
            assert rep_event_count == 0
            assert rep_total_count == 0
    finally:
        await database.close()


async def test_quiz_duplicate_click_and_answer_vs_close_race(tmp_path: Path) -> None:
    db_path = tmp_path / "quiz_races.db"
    database_url = f"sqlite:///{db_path}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        async with database.unit_of_work() as session:
            await ensure_guild(session, 1001)

        quiz_repo = SQLAlchemyQuizRepository(database)
        quiz_service = QuizService(quiz_repo)
        rep_repo = SQLAlchemyReputationRepository(database)
        rep_service = ReputationService(rep_repo)

        question = await quiz_repo.add_question(
            1001,
            "python",
            "What is 2+2?",
            ("3", "4", "5", "6"),
            1,
            None,
        )
        session_1 = await quiz_repo.create_session(
            1001,
            2001,
            question.id,
            datetime.now(UTC) + timedelta(hours=1),
        )
        await quiz_repo.attach_message(session_1.id, 9101)

        outcomes = await asyncio.gather(
            *(
                quiz_service.submit_answer_with_reward(
                    9101,
                    1001,
                    8001,
                    1,
                    reputation=rep_service,
                    database=database,
                )
                for _ in range(5)
            )
        )
        stored_outcomes = [o for o in outcomes if o is not None and o.stored]
        assert len(stored_outcomes) == 1
        assert stored_outcomes[0].awarded_points == 2
        assert stored_outcomes[0].total_points == 2
        assert len([o for o in outcomes if o is not None and not o.stored]) == 4
        assert await rep_repo.total(1001, 8001) == 2

        session_2 = await quiz_repo.create_session(
            1001,
            2001,
            question.id,
            datetime.now(UTC) + timedelta(hours=1),
        )
        await quiz_repo.attach_message(session_2.id, 9102)

        answer_outcome, close_result = await asyncio.gather(
            quiz_service.submit_answer_with_reward(
                9102,
                1001,
                8001,
                1,
                reputation=rep_service,
                database=database,
            ),
            quiz_repo.try_close_session(session_2.id),
        )
        closed, total, correct = close_result
        assert closed is True
        total_rep = await rep_repo.total(1001, 8001)
        if answer_outcome is None:
            assert total == 0
            assert correct == 0
            assert total_rep == 2
        else:
            assert answer_outcome.stored is True
            assert total == 1
            assert correct == 1
            assert total_rep == 4

        second_close = await quiz_repo.try_close_session(session_2.id)
        assert second_close == (False, total, correct)
    finally:
        await database.close()


def _assert_retry_nonce(nonces: list[Any], expected: str) -> None:
    assert nonces == [expected] * len(nonces)
    assert expected.isascii()
    assert 0 < len(expected) <= 25


@pytest.mark.parametrize("gateway_status", [502, 504])
async def test_discord_send_enforces_nonce_across_http_retries(
    monkeypatch: pytest.MonkeyPatch, gateway_status: int
) -> None:
    client = discord.Client(intents=discord.Intents.none())
    statuses = iter((gateway_status, 403, 200))
    payloads: list[dict[str, Any]] = []
    nonce = "quiz-res-42"

    def request(method: str, url: str, *, data: str, **kwargs: Any) -> MagicMock:
        payloads.append(json.loads(data))
        status = next(statuses)
        body = (
            {"id": "100", "type": 0, "content": "Quiz closed.", "nonce": nonce}
            if status == 200
            else {"message": "Simulated delivery failure"}
        )
        response = MagicMock(
            status=status, reason="Simulated", headers={"content-type": "application/json"}
        )
        response.text = AsyncMock(return_value=json.dumps(body))
        context = MagicMock()
        context.__aenter__.return_value = response
        return context

    transport = MagicMock(spec=aiohttp.ClientSession)
    transport.request.side_effect = request
    async with client:
        ready = asyncio.Event()
        ready.set()
        monkeypatch.setattr(client.http, "_global_over", ready)
        monkeypatch.setattr(client.http, "_HTTPClient__session", transport)
        channel = client.get_partial_messageable(555)
        with pytest.raises(discord.Forbidden):
            await channel.send("Quiz closed.", nonce=nonce)
        message = await channel.send("Quiz closed.", nonce=nonce)

    assert message.id == 100
    assert len(payloads) == 3
    _assert_retry_nonce([payload.get("nonce") for payload in payloads], nonce)
    assert all(payload.get("enforce_nonce") is True for payload in payloads)


def _gateway_timeout() -> discord.HTTPException:
    return discord.HTTPException(
        MagicMock(status=504, reason="Gateway Timeout"), "Uncertain delivery"
    )


@pytest.mark.parametrize(
    "ambiguous_error",
    [TimeoutError("gateway timeout"), _gateway_timeout()],
    ids=["timeout", "http-504"],
)
async def test_quiz_close_announcement_retry_wake_and_interrupted_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ambiguous_error: Exception,
) -> None:
    db_path = tmp_path / "quiz_close_recovery.db"
    database_url = f"sqlite:///{db_path}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        async with database.unit_of_work() as session:
            await ensure_guild(session, 1001)

        quiz_repo = SQLAlchemyQuizRepository(database)
        quiz_service = QuizService(quiz_repo)
        rep_service = ReputationService(SQLAlchemyReputationRepository(database))
        resources = ResourceService(SQLAlchemyResourceRepository(database))
        features = FeatureConfigService(SQLAlchemyFeatureConfigRepository(database))
        job_state = SQLAlchemyJobStateRepository(database)

        question = await quiz_repo.add_question(
            1001,
            "python",
            "What is 3+3?",
            ("5", "6", "7", "8"),
            1,
            "3+3 is 6.",
        )

        # Case A: clear pre-delivery Discord error -> bounded retry wake, then succeeds
        due_1 = await quiz_repo.create_session(
            1001,
            555,
            question.id,
            datetime.now(UTC) - timedelta(minutes=5),
        )
        await quiz_repo.attach_message(due_1.id, 9201)

        http_response = MagicMock()
        http_response.status = 403
        http_response.reason = "Forbidden"
        sent_messages: list[str] = []
        send_behavior: list[Any] = [
            discord.Forbidden(http_response, "Missing Access"),
            "ok",
        ]

        async def _channel_send(content: str = "", **_kwargs: Any) -> object:
            action = send_behavior.pop(0) if send_behavior else "ok"
            if isinstance(action, BaseException):
                raise action
            sent_messages.append(content)
            return SimpleNamespace(id=len(sent_messages) + 100)

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 555
        channel.send = AsyncMock(side_effect=_channel_send)

        guild = MagicMock(spec=discord.Guild)
        guild.id = 1001
        guild.get_channel = MagicMock(side_effect=lambda cid: channel if cid == 555 else None)

        bot = MagicMock(spec=commands.Bot)
        bot.settings = Settings(
            database_url=database_url,
            enable_background_tasks=False,
        )
        bot.guilds = [guild]
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 1001 else None)

        cog = QuizzesCog(
            bot,
            quiz_service,
            quiz_repo,
            rep_service,
            resources,
            features,
            job_state=job_state,
            database=database,
        )

        before_wake = datetime.now(UTC)
        wake_1 = await cog._scheduler_cycle()
        assert wake_1 is not None
        assert wake_1 > before_wake

        async with database.read_session() as session:
            row_1 = await session.get(QuizSession, due_1.id)
            assert row_1 is not None
            assert row_1.status == "closed"
            assert row_1.result_posted_at is None

        wake_2 = await cog._scheduler_cycle()
        assert wake_2 is None
        assert len(sent_messages) == 1
        assert channel.send.await_count == 2
        _assert_retry_nonce(
            [call.kwargs.get("nonce") for call in channel.send.await_args_list],
            f"quiz-res-{due_1.id}",
        )

        async with database.read_session() as session:
            row_1_after = await session.get(QuizSession, due_1.id)
            assert row_1_after is not None
            assert row_1_after.result_posted_at is not None

        await cog._scheduler_cycle()
        assert len(sent_messages) == 1

        # Case B: ambiguous transport timeout -> marked interrupted, never blindly resent
        due_2 = await quiz_repo.create_session(
            1001,
            555,
            question.id,
            datetime.now(UTC) - timedelta(minutes=5),
        )
        await quiz_repo.attach_message(due_2.id, 9202)
        send_behavior.append(ambiguous_error)

        wake_3 = await cog._scheduler_cycle()
        assert wake_3 is None
        assert len(sent_messages) == 1

        async with database.read_session() as session:
            row_2 = await session.get(QuizSession, due_2.id)
            assert row_2 is not None
            assert row_2.status == "interrupted"
            assert row_2.result_posted_at is None

        await cog._scheduler_cycle()
        assert channel.send.await_count == 3
        assert len(sent_messages) == 1

        crashed = await quiz_repo.create_session(
            1001, 555, question.id, datetime.now(UTC) - timedelta(minutes=5)
        )
        await quiz_repo.attach_message(crashed.id, 9203)
        with monkeypatch.context() as patch:
            patch.setattr(
                quiz_repo, "mark_result_posted", AsyncMock(side_effect=RuntimeError("Crash"))
            )
            with pytest.raises(RuntimeError, match="Crash"):
                await cog._close_due_sessions(datetime.now(UTC))

        assert len(sent_messages) == 2
        async with database.read_session() as session:
            row = await session.get(QuizSession, crashed.id)
            assert row is not None
            assert row.status == "announcing"
            assert row.result_posted_at is None
        await cog._close_due_sessions(datetime.now(UTC))
        assert len(sent_messages) == 2
    finally:
        await database.close()


async def test_quiz_auto_post_uses_guild_job_state_and_resets_from_control_and_command(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "quiz_job_state.db"
    database_url = f"sqlite:///{db_path}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        async with database.unit_of_work() as session:
            await ensure_guild(session, 1001)

        quiz_repo = SQLAlchemyQuizRepository(database)
        quiz_service = QuizService(quiz_repo)
        rep_service = ReputationService(SQLAlchemyReputationRepository(database))
        resources = ResourceService(SQLAlchemyResourceRepository(database))
        features = FeatureConfigService(SQLAlchemyFeatureConfigRepository(database))
        job_state = SQLAlchemyJobStateRepository(database)

        await resources.set_channel(1001, ResourceKey.QUIZ_CHANNEL, 555, 9001)
        await quiz_repo.add_question(
            1001,
            "python",
            "Auto question?",
            ("A", "B", "C", "D"),
            0,
            None,
        )

        now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
        legacy_iso = (now - timedelta(hours=7)).isoformat()
        await features.set_enabled(1001, FeatureName.QUIZZES, True)
        await features.update_config(
            1001,
            FeatureName.QUIZZES,
            {"interval_hours": 6, "last_posted_at": legacy_iso},
        )

        posted_ids: list[int] = []

        async def _send(**_kwargs: Any) -> object:
            msg_id = 10_000 + len(posted_ids) + 1
            posted_ids.append(msg_id)
            return SimpleNamespace(id=msg_id, jump_url=f"https://discord.test/{msg_id}")

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 555
        channel.send = AsyncMock(side_effect=_send)

        actor = MagicMock(spec=discord.Member)
        actor.id = 9001
        actor.guild_permissions = discord.Permissions(administrator=True, manage_guild=True)

        guild = MagicMock(spec=discord.Guild)
        guild.id = 1001
        guild.get_channel = MagicMock(side_effect=lambda cid: channel if cid == 555 else None)
        guild.get_member = MagicMock(side_effect=lambda uid: actor if uid == 9001 else None)

        bot = MagicMock(spec=commands.Bot)
        bot.settings = Settings(database_url=database_url, enable_background_tasks=False)
        bot.guilds = [guild]
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 1001 else None)

        cog = QuizzesCog(
            bot,
            quiz_service,
            quiz_repo,
            rep_service,
            resources,
            features,
            job_state=job_state,
            database=database,
        )

        # Fallback to legacy config.config["last_posted_at"] posts once and writes guild_job_state
        next_due = await cog._process_auto_guild(guild, now)
        assert next_due == now + timedelta(hours=6)
        assert len(posted_ids) == 1

        state = await job_state.get(1001, "quizzes.auto_post")
        assert state is not None
        assert state.last_success_at == now
        assert state.next_run_at == now + timedelta(hours=6)
        assert state.status == "ok"

        # feature_flags.config_json must NOT have last_posted_at mutated by _process_auto_guild
        async with database.read_session() as session:
            flag_row = (
                await session.execute(
                    select(FeatureFlag).where(
                        FeatureFlag.guild_id == 1001,
                        FeatureFlag.feature == FeatureName.QUIZZES.value,
                    )
                )
            ).scalar_one()
            assert (flag_row.config_json or {}).get("last_posted_at") == legacy_iso

        # Before next_due, _process_auto_guild reads guild_job_state and skips posting
        assert await cog._process_auto_guild(guild, now + timedelta(hours=2)) == now + timedelta(
            hours=6
        )
        assert len(posted_ids) == 1

        # /quiz schedule resets guild_job_state
        interaction = SimpleNamespace(
            guild_id=1001,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        await cast(Any, cog.schedule.callback)(cog, cast(discord.Interaction, interaction), 12)
        reset_state = await job_state.get(1001, "quizzes.auto_post")
        assert reset_state is not None
        assert reset_state.last_success_at is None
        assert reset_state.next_run_at is None
        assert reset_state.status == "reset"

        # Even if a stale last_posted_at existed in feature_flags, status="reset" overrides fallback
        await features.update_config(
            1001,
            FeatureName.QUIZZES,
            {"last_posted_at": (now + timedelta(hours=1)).isoformat()},
        )
        t2 = now + timedelta(hours=2)
        next_due_2 = await cog._process_auto_guild(guild, t2)
        assert next_due_2 == t2 + timedelta(hours=12)
        assert len(posted_ids) == 2

        # ControlActionExecutor SET_QUIZ_SCHEDULE also resets guild_job_state
        executor = ControlActionExecutor(
            bot=bot,
            settings=bot.settings,
            resources=resources,
            features=features,
            provisioner=cast(Any, object()),
            tickets=cast(Any, object()),
            reputation=rep_service,
            quizzes=quiz_service,
            ai_sources=cast(Any, object()),
            control=cast(Any, object()),
            job_state=job_state,
        )
        action = ControlActionRecord(
            id="act-quiz-sched",
            guild_id=1001,
            actor_id=9001,
            action_type=ControlActionType.SET_QUIZ_SCHEDULE,
            payload={"interval_hours": 4},
            idempotency_key="idem-quiz-sched",
            status=ControlActionStatus.CLAIMED,
            claimed_by="test-worker",
            result=None,
            user_error=None,
            error_reference=None,
            created_at=t2,
            claimed_at=t2,
            finished_at=None,
        )
        assert await executor.execute(action) == {"interval_hours": 4}
        reset_state_2 = await job_state.get(1001, "quizzes.auto_post")
        assert reset_state_2 is not None
        assert reset_state_2.last_success_at is None
        assert reset_state_2.next_run_at is None
        assert reset_state_2.status == "reset"
    finally:
        await database.close()


async def test_quiz_answer_view_uses_injected_callback_without_get_cog() -> None:
    calls: list[tuple[object, int]] = []

    async def _on_answer(interaction: discord.Interaction, index: int) -> None:
        calls.append((interaction, index))

    def _forbid_get_cog(_name: str) -> object:
        raise AssertionError("get_cog must not be called")

    view = QuizAnswerView(on_answer=_on_answer)
    interaction = cast(
        discord.Interaction,
        SimpleNamespace(
            client=SimpleNamespace(get_cog=_forbid_get_cog),
            response=SimpleNamespace(send_message=AsyncMock()),
        ),
    )

    await view.answer_c.callback(interaction)
    assert calls == [(interaction, 2)]


@pytest.fixture
async def ai_updates_polling(tmp_path: Path) -> AsyncIterator[tuple[AIUpdatesCog, MagicMock]]:
    database_url = f"sqlite:///{tmp_path / 'ai_updates.db'}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        destination = MagicMock(spec=discord.TextChannel)
        destination.send.return_value = SimpleNamespace(id=456)
        guild = SimpleNamespace(id=123, get_channel=MagicMock(return_value=destination))
        bot = cast(
            commands.Bot,
            SimpleNamespace(
                settings=SimpleNamespace(enable_background_tasks=False),
                get_guild=MagicMock(return_value=guild),
            ),
        )
        resources = MagicMock(spec=ResourceService)
        resources.get.return_value = SimpleNamespace(discord_id=789)
        features = MagicMock(spec=FeatureConfigService)
        features.is_enabled.return_value = True
        cog = AIUpdatesCog(bot, SQLAlchemyAIUpdatesRepository(database), resources, features)
        yield cog, destination
    finally:
        await database.close()


def _ai_feed(title: str) -> str:
    return (
        f"<rss><channel><item><title>{title}</title>"
        f"<link>https://example.test/{title}</link></item></channel></rss>"
    )


def _ai_feed_response(xml: str) -> MagicMock:
    response = MagicMock()
    response.__aenter__.return_value = SimpleNamespace(
        raise_for_status=MagicMock(), text=AsyncMock(return_value=xml)
    )
    return response


async def _ai_update_item(cog: AIUpdatesCog, title: str) -> AIUpdateItem:
    async with cog.repository.database.session() as session:
        return (
            await session.scalars(select(AIUpdateItem).where(AIUpdateItem.title == title))
        ).one()


async def test_ai_updates_retries_clear_pre_delivery_failure_and_bounds_attempts(
    ai_updates_polling: tuple[AIUpdatesCog, MagicMock],
) -> None:
    cog, destination = ai_updates_polling
    source = await cog.repository.add_source(123, "Feed", "https://example.test/rss", "AI")
    http = MagicMock(spec=aiohttp.ClientSession)
    http.get.return_value = _ai_feed_response(_ai_feed("Recoverable"))
    cog.http = http
    destination.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing permission"
    )

    assert await cog._poll_source(source) == 0
    failed = await _ai_update_item(cog, "Recoverable")
    assert failed.delivery_status == "failed"
    assert failed.delivery_attempts == 1
    assert failed.posted_message_id is None
    assert failed.last_error
    assert await cog.repository.existing_dedupe_keys(123, [failed.dedupe_key]) == set()

    first_nonce = destination.send.await_args.kwargs.get("nonce")
    destination.send.reset_mock(side_effect=True)
    http.get.return_value = _ai_feed_response("<rss><channel/></rss>")
    assert await cog._poll_source(source) == 1
    destination.send.assert_awaited_once()
    posted = await _ai_update_item(cog, "Recoverable")
    _assert_retry_nonce(
        [first_nonce, destination.send.await_args.kwargs.get("nonce")],
        f"ai-item-{failed.id}",
    )
    assert posted.id == failed.id
    assert posted.delivery_status == "posted"
    assert posted.delivery_attempts == 2
    assert posted.posted_message_id == 456
    assert posted.last_error is None
    assert await cog.repository.existing_dedupe_keys(123, [posted.dedupe_key]) == {
        posted.dedupe_key
    }

    http.get.return_value = _ai_feed_response(_ai_feed("Recoverable"))
    assert await cog._poll_source(source) == 0
    destination.send.assert_awaited_once()

    http.get.return_value = _ai_feed_response(_ai_feed("Exhausted"))
    destination.send.reset_mock()
    destination.send.side_effect = discord.HTTPException(
        SimpleNamespace(status=500, reason="Internal Server Error"), "Server error"
    )
    for attempt in range(1, 4):
        assert await cog._poll_source(source) == 0
        item = await _ai_update_item(cog, "Exhausted")
        assert item.delivery_status == "failed"
        assert item.delivery_attempts == attempt
        assert destination.send.await_count == attempt

    assert await cog._poll_source(source) == 0
    assert destination.send.await_count == 3
    assert (await _ai_update_item(cog, "Exhausted")).delivery_attempts == 3


@pytest.mark.parametrize(
    "ambiguous_error",
    [TimeoutError("Discord did not respond"), _gateway_timeout()],
    ids=["timeout", "http-504"],
)
async def test_ai_updates_marks_ambiguous_delivery_interrupted_without_blind_resend(
    ai_updates_polling: tuple[AIUpdatesCog, MagicMock],
    ambiguous_error: Exception,
) -> None:
    cog, destination = ai_updates_polling
    source = await cog.repository.add_source(123, "Feed", "https://example.test/rss", "AI")
    http = MagicMock(spec=aiohttp.ClientSession)
    http.get.return_value = _ai_feed_response(_ai_feed("Ambiguous"))
    cog.http = http
    destination.send.side_effect = ambiguous_error

    assert await cog._poll_source(source) == 0
    interrupted = await _ai_update_item(cog, "Ambiguous")
    assert interrupted.delivery_status == "interrupted"
    assert interrupted.delivery_attempts == 1
    assert interrupted.posted_message_id is None
    assert interrupted.last_error

    destination.send.reset_mock(side_effect=True)
    assert await cog._poll_source(source) == 0
    destination.send.assert_not_awaited()


@pytest.mark.parametrize(
    "fetch_error",
    [aiohttp.ClientError("Feed unavailable"), LookupError("Unexpected fetch error"), None],
    ids=["http-error", "unexpected-error", "invalid-xml"],
)
async def test_ai_updates_fetch_error_preserves_last_checked_at_and_isolates_sources(
    ai_updates_polling: tuple[AIUpdatesCog, MagicMock],
    fetch_error: Exception | None,
) -> None:
    cog, destination = ai_updates_polling
    repository = cog.repository
    broken = await repository.add_source(123, "A", "https://example.test/broken", "AI")
    healthy = await repository.add_source(123, "B", "https://example.test/healthy", "AI")
    previously_checked = datetime(2026, 11, 19, tzinfo=UTC)
    async with repository.database.session() as session:
        broken_model = await session.get(AIUpdateSource, broken.id)
        healthy_model = await session.get(AIUpdateSource, healthy.id)
        assert broken_model is not None
        assert healthy_model is not None
        broken_model.last_checked_at = previously_checked
        healthy_model.last_error_at = previously_checked
        healthy_model.last_error = "Previous fetch error"
        await session.commit()

    def get_feed(url: str, *, allow_redirects: bool) -> MagicMock:
        if url == broken.url:
            if fetch_error is not None:
                raise fetch_error
            return _ai_feed_response("<rss>")
        assert url == healthy.url
        return _ai_feed_response(_ai_feed("Healthy"))

    http = MagicMock(spec=aiohttp.ClientSession)
    http.get.side_effect = get_feed
    cog.http = http

    await AIUpdatesCog.poll_loop.coro(cog)

    async with repository.database.session() as session:
        broken_model = await session.get(AIUpdateSource, broken.id)
        healthy_model = await session.get(AIUpdateSource, healthy.id)
        assert broken_model is not None
        assert healthy_model is not None
        assert broken_model.last_checked_at is not None
        assert broken_model.last_checked_at.replace(tzinfo=UTC) == previously_checked
        assert broken_model.last_error_at is not None
        assert broken_model.last_error
        assert healthy_model.last_checked_at is not None
        assert healthy_model.last_error_at is None
        assert healthy_model.last_error is None

    destination.send.assert_awaited_once()
    posted = await _ai_update_item(cog, "Healthy")
    assert posted.source_id == healthy.id
    assert posted.delivery_status == "posted"
    assert posted.posted_message_id == 456


@pytest.fixture
async def moderation_database(tmp_path: Path) -> AsyncIterator[Database]:
    database_url = f"sqlite:///{tmp_path / 'moderation.db'}"
    await upgrade_database(database_url)
    database = Database(database_url)
    try:
        yield database
    finally:
        await database.close()


def _moderation_command_context(
    database: Database,
) -> tuple[ModerationCog, MagicMock, MagicMock, MagicMock, MagicMock]:
    guild = MagicMock(spec=discord.Guild, id=1001, owner_id=9001, name="Test guild")
    guild.me = MagicMock(spec=discord.Member)
    guild.me.guild_permissions = discord.Permissions.all()
    guild.me.top_role.position = 30
    moderator = MagicMock(spec=discord.Member, id=2002)
    moderator.guild_permissions = discord.Permissions.all()
    moderator.top_role.position = 20
    live_moderator = MagicMock(spec=discord.Member, id=moderator.id)
    live_moderator.guild_permissions = discord.Permissions.all()
    live_moderator.top_role.position = 20
    guild.get_member.return_value = live_moderator
    member = MagicMock(spec=discord.Member, id=3003)
    member.top_role.position = 10
    guild.fetch_member.return_value = member
    interaction = MagicMock(spec=discord.Interaction, guild=guild, user=moderator)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    cog = ModerationCog(
        MagicMock(spec=commands.Bot),
        ModerationService(SQLAlchemyModerationRepository(database)),
        ResourceService(SQLAlchemyResourceRepository(database)),
        FeatureConfigService(SQLAlchemyFeatureConfigRepository(database)),
    )
    return cog, guild, live_moderator, member, interaction


@pytest.mark.parametrize(
    ("command_name", "permission"),
    [("timeout", "moderate_members"), ("ban", "ban_members"), ("unban", "ban_members")],
)
@pytest.mark.parametrize("missing_actor", ["moderator", "bot"])
async def test_moderation_live_permission_recheck_blocks_revoked_moderator(
    moderation_database: Database, command_name: str, permission: str, missing_actor: str
) -> None:
    cog, guild, live_moderator, member, interaction = _moderation_command_context(
        moderation_database
    )
    actor = live_moderator if missing_actor == "moderator" else guild.me
    setattr(actor.guild_permissions, permission, False)

    if command_name == "timeout":
        invoke = cast(Any, cog.timeout.callback)(cog, interaction, member, 10, "Spam")
    elif command_name == "ban":
        invoke = cast(Any, cog.ban.callback)(cog, interaction, member, "Spam")
    else:
        invoke = cast(Any, cog.unban.callback)(cog, interaction, str(member.id), "Appeal accepted")
    with pytest.raises(PermissionDeniedError, match=permission):
        await invoke

    member.timeout.assert_not_called()
    member.send.assert_not_called()
    guild.ban.assert_not_called()
    guild.unban.assert_not_called()
    async with moderation_database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(ModerationCase)) == 0


async def test_moderation_intent_first_preserves_pending_case_and_logs_critical_on_finalize_failure(
    moderation_database: Database, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    cog, guild, moderator, member, interaction = _moderation_command_context(moderation_database)

    async def verify_committed_intent(*args: Any, **kwargs: Any) -> None:
        async with moderation_database.read_session() as session:
            assert await session.scalar(select(ModerationCase.delivery_status)) == "pending"

    member.timeout.side_effect = verify_committed_intent
    monkeypatch.setattr(
        cog.moderation,
        "finalize_case",
        AsyncMock(side_effect=RuntimeError("finalization failed")),
        raising=False,
    )

    with pytest.raises(RuntimeError, match="finalization failed"):
        await cast(Any, cog.timeout.callback)(cog, interaction, member, 10, "Spam")

    member.timeout.assert_awaited_once()
    async with moderation_database.read_session() as session:
        case = (await session.scalars(select(ModerationCase))).one()
        assert case.delivery_status == "pending"
    assert (
        logging.CRITICAL,
        f"MODERATION_AUDIT_FINALIZE_FAILED case_id={case.id} guild_id={guild.id} "
        f"action=timeout target_id={member.id} moderator_id={moderator.id}",
    ) in [(record.levelno, record.getMessage()) for record in caplog.records]


async def test_moderation_discord_forbidden_marks_case_failed_and_excludes_from_analytics(
    moderation_database: Database,
) -> None:
    cog, guild, moderator, member, interaction = _moderation_command_context(moderation_database)
    response = MagicMock(status=403, reason="Forbidden")
    error = discord.Forbidden(response, "Missing permissions")
    member.timeout.side_effect = error
    start = datetime.now(UTC) - timedelta(days=2)

    with pytest.raises(discord.Forbidden):
        await cast(Any, cog.timeout.callback)(cog, interaction, member, 10, "Spam")

    async with moderation_database.read_session() as session:
        failed = (await session.scalars(select(ModerationCase))).one()
        assert failed.delivery_status == "failed"
        assert failed.metadata_json is not None
        assert failed.metadata_json["error"] == str(error)

    async with moderation_database.unit_of_work() as session:
        session.add(
            ModerationCase(
                guild_id=guild.id,
                action="ban",
                target_id=member.id,
                moderator_id=moderator.id,
                reason="Spam",
                delivery_status="pending",
                created_at=start + timedelta(days=1),
            )
        )

    member.timeout.side_effect = None
    await cast(Any, cog.timeout.callback)(cog, interaction, member, 10, "Spam")
    page = await cog.moderation.history_page(guild.id, member.id)
    assert page.total_cases == 2
    assert {case.delivery_status for case in page.cases} == {"applied", "pending"}
    (applied,) = (case for case in page.cases if case.delivery_status == "applied")

    analytics = SQLAlchemyAnalyticsRepository(moderation_database)
    activity = await analytics.fetch_activity(guild.id, start, datetime.now(UTC))
    applied_at = ensure_utc(applied.created_at)
    assert activity.moderation_timestamps == (applied_at,)
    assert await analytics.earliest_activity_at(guild.id) == applied_at


async def test_tickets_views_use_injected_callbacks_without_get_cog() -> None:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client.get_cog.side_effect = AssertionError("get_cog must not be called")
    interaction.response.send_modal = AsyncMock()
    on_open, on_claim, on_close, on_reopen, on_select = (AsyncMock() for _ in range(5))
    panel = TicketPanelView(on_open=on_open)
    controls = TicketControlsView(on_claim=on_claim, on_close=on_close, on_reopen=on_reopen)
    types = TicketTypeView(
        [TicketTypeRecord(1, "help", "Help", "Get help", True)], on_select=on_select
    )
    await panel.open_ticket.callback(interaction)
    await controls.claim.callback(interaction)
    await controls.close.callback(interaction)
    modal = interaction.response.send_modal.call_args.args[0]
    await modal.on_submit(interaction)
    await controls.reopen.callback(interaction)
    selector = cast(TicketTypeSelect, types.children[0])
    selector._values = ["help"]
    await selector.callback(interaction)
    on_open.assert_awaited_once_with(interaction)
    on_claim.assert_awaited_once_with(interaction)
    on_close.assert_awaited_once_with(interaction, "")
    on_reopen.assert_awaited_once_with(interaction)
    on_select.assert_awaited_once_with(interaction, "help")


@pytest.fixture
async def stage5_runtime(tmp_path: Path) -> AsyncIterator[BotRuntime]:
    url = f"sqlite:///{tmp_path / 'stage5.db'}"
    await upgrade_database(url)
    database = Database(url)
    try:
        yield BotRuntime.create(database, Settings(database_url=url, enable_background_tasks=False))
    finally:
        await database.close()


def _discord_send_error() -> discord.HTTPException:
    return discord.HTTPException(MagicMock(status=500, reason="Server error"), "Failed")


@pytest.mark.parametrize("scenario", ["missing-log", "failed-log", "orphan", "race", "reopen"])
async def test_tickets_transcript_honesty_orphan_cleanup_and_single_active_race(
    stage5_runtime: BotRuntime, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    runtime = stage5_runtime
    guild = MagicMock(spec=discord.Guild, id=1)
    opener = MagicMock(spec=discord.Member, id=2, name="opener")
    opener.name = "opener"
    opener.mention = "<@2>"
    opener.guild_permissions = discord.Permissions.all()
    category = MagicMock(spec=discord.CategoryChannel, id=3)
    log = MagicMock(spec=discord.TextChannel, id=4)
    log.send.side_effect = _discord_send_error()
    channels = {3: category, 4: log}
    created: list[MagicMock] = []
    guild.get_channel.side_effect = channels.get
    guild.get_member.return_value = opener

    async def create_channel(name: str, **kwargs: Any) -> Any:
        await asyncio.sleep(0.01)
        channel_id = 10 + len(created)
        channel = MagicMock(spec=discord.TextChannel, id=channel_id, guild=guild)
        channel.name = name
        channel.mention = f"<#{channel_id}>"
        channels[channel_id] = channel
        created.append(channel)
        return channel

    guild.create_text_channel.side_effect = create_channel
    await runtime.resources.set_resource(
        1, ResourceKey.TICKET_CATEGORY, ResourceType.CATEGORY, 3, 2
    )
    if scenario == "failed-log":
        await runtime.resources.set_resource(1, ResourceKey.TICKET_LOGS, ResourceType.CHANNEL, 4, 2)
    await runtime.tickets.upsert_type(1, "help", "Help", "Get help")
    cog = TicketsCog(
        MagicMock(spec=commands.Bot), runtime.tickets, runtime.resources, runtime.features
    )

    def interaction(channel: Any = None) -> Any:
        result = MagicMock(spec=discord.Interaction, guild=guild, user=opener, channel=channel)
        result.response.defer = AsyncMock()
        result.response.send_message = AsyncMock()
        result.followup.send = AsyncMock()
        return result

    first = interaction()
    if scenario == "orphan":
        monkeypatch.setattr(
            runtime.tickets, "create", AsyncMock(side_effect=RuntimeError("DB failed"))
        )
        with pytest.raises(RuntimeError, match="DB failed"):
            await cog.create_ticket(first, "help")
        created[0].delete.assert_awaited_once()
        return
    if scenario == "race":
        second = interaction()
        await asyncio.gather(cog.create_ticket(first, "help"), cog.create_ticket(second, "help"))
        assert len(created) == 1
        async with runtime.database.read_session() as session:
            assert await session.scalar(select(func.count()).select_from(Ticket)) == 1
        rejected = next(item for item in (first, second) if item.response.send_message.await_count)
        assert "already have an active ticket" in rejected.response.send_message.call_args.args[0]
        return

    await cog.create_ticket(first, "help")
    close = interaction(created[0])
    monkeypatch.setattr(cog, "_transcript", AsyncMock(return_value=b"Transcript"))
    await cog.close_ticket(close, "Resolved")
    if scenario == "reopen":
        await cog.create_ticket(interaction(), "help")
        reopen = interaction(created[0])
        await cog.reopen_ticket(reopen)
        reopen.response.defer.assert_awaited_once_with(ephemeral=True)
        assert "already has an active ticket" in reopen.followup.send.call_args.args[0]
        original = await runtime.tickets.get_by_channel(created[0].id)
        assert original is not None
        assert original.status == "closed"
        return
    reply = close.followup.send.call_args.args[0]
    assert "transcript logged" not in reply
    assert "transcript could not be logged" in reply


async def test_voice_mute_deafen_guard_performs_zero_db_or_config_calls() -> None:
    bot = MagicMock(spec=commands.Bot)
    bot.settings = SimpleNamespace(enable_background_tasks=False)
    repository, resources, features = (AsyncMock() for _ in range(3))
    cog = VoiceCog(bot, repository, resources, features)
    channel = MagicMock(spec=discord.VoiceChannel)
    before = cast(discord.VoiceState, SimpleNamespace(channel=channel, mute=False))
    after = cast(discord.VoiceState, SimpleNamespace(channel=channel, mute=True))
    await cog.on_voice_state_update(MagicMock(spec=discord.Member), before, after)
    assert repository.mock_calls == resources.mock_calls == features.mock_calls == []


async def test_showcase_reservation_before_send_idempotency_job_state_and_isolation(
    stage5_runtime: BotRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = stage5_runtime
    guild = MagicMock(spec=discord.Guild, id=2)
    bad_guild = MagicMock(spec=discord.Guild, id=1)
    bot = MagicMock(spec=commands.Bot, guilds=[bad_guild, guild], user=None)
    bot.settings = runtime.settings
    repository = SQLAlchemyShowcaseRepository(runtime.database)
    cog = ShowcaseCog(
        bot, repository, runtime.resources, runtime.features, job_state=runtime.job_state
    )

    def thread(thread_id: int) -> Any:
        return SimpleNamespace(
            id=thread_id, parent_id=3, mention=f"<#{thread_id}>", name="App", message_count=10
        )

    forum = MagicMock(spec=discord.ForumChannel, id=3, threads=[thread(6)])
    destination = MagicMock(spec=discord.TextChannel)

    async def resolve(current_guild: discord.Guild) -> Any:
        if current_guild.id == 1:
            raise RuntimeError("Broken guild")
        return forum, destination

    async def send(**kwargs: Any) -> Any:
        async with runtime.database.read_session() as session:
            pending = (
                await session.scalars(
                    select(ShowcaseSpotlight).where(
                        ShowcaseSpotlight.guild_id == 2,
                        ShowcaseSpotlight.posted_message_id.is_(None),
                    )
                )
            ).one()
            return SimpleNamespace(id=pending.thread_id + 100)

    monkeypatch.setattr(cog, "_resources", resolve)
    destination.send.side_effect = send
    for current in (bad_guild, guild):
        await runtime.features.set_enabled(current.id, FeatureName.SHOWCASE, True)
    results = await asyncio.gather(*(cog._post_spotlight(guild, thread(5), 2) for _ in range(2)))
    assert sum(result is not None for result in results) == 1
    destination.send.assert_awaited_once()
    async with runtime.database.read_session() as session:
        assert await session.scalar(select(ShowcaseSpotlight.posted_message_id)) == 105
    await cog.weekly_loop()
    assert destination.send.await_count == 2
    checkpoint = await runtime.job_state.get(guild.id, "showcase.weekly_spotlight")
    assert checkpoint is not None
    assert checkpoint.status == "ok"
    config = await runtime.features.get(guild.id, FeatureName.SHOWCASE)
    assert "last_posted_at" not in config.config


async def test_coworking_pomodoro_persists_completed_at_and_delivery_status_with_isolation(
    stage5_runtime: BotRuntime,
) -> None:
    runtime = stage5_runtime
    bad_channel = MagicMock(spec=discord.TextChannel)
    bad_channel.send.side_effect = _discord_send_error()
    good_channel = MagicMock(spec=discord.TextChannel)
    guild = MagicMock(spec=discord.Guild)
    guild.get_channel.side_effect = {10: bad_channel, 20: good_channel}.get
    bot = MagicMock(spec=commands.Bot)
    bot.settings = runtime.settings
    bot.get_guild.return_value = guild
    repository = SQLAlchemyPomodoroRepository(runtime.database)
    await runtime.features.set_enabled(1, FeatureName.COWORKING, True)
    due = datetime.now(UTC) - timedelta(minutes=1)
    for channel_id in (10, 20):
        await repository.create(1, channel_id, channel_id, due)
    cog = CoworkingCog(
        bot, CoworkingService(repository), repository, runtime.resources, runtime.features
    )
    await cog._complete_due_timers()
    async with runtime.database.read_session() as session:
        rows = (
            await session.scalars(select(PomodoroSession).order_by(PomodoroSession.channel_id))
        ).all()
        assert [(item.status, item.delivery_status) for item in rows] == [
            ("completed", "failed"),
            ("completed", "sent"),
        ]
        assert all(item.completed_at is not None for item in rows)
    good_channel.send.assert_awaited_once()


@pytest.mark.parametrize("scenario", ["api", "commit", "rollback", "race"])
async def test_page_save_explicit_unit_of_work_rollback_concurrency_and_no_ambient_session(
    stage5_runtime: BotRuntime, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    runtime = stage5_runtime
    if scenario == "api":
        assert not hasattr(runtime.database, "_ambient_session")
        assert not hasattr(runtime.database, "transaction")
        source = await asyncio.to_thread(Path(inspect.getfile(Database)).read_text)
        assert "_ManagedAsyncSession" not in source
        assert "_rob_defer_commit" not in source
        return

    guild = MagicMock(spec=discord.Guild, id=1)
    channel = MagicMock(spec=discord.TextChannel, id=99)
    guild.get_channel.return_value = channel
    actor = MagicMock(spec=discord.Member, id=2, guild_permissions=discord.Permissions.all())
    guild.get_member.return_value = None
    guild.fetch_member.return_value = actor
    bot = MagicMock(spec=commands.Bot)
    bot.get_guild.return_value = guild
    executor = ControlActionExecutor(
        bot=bot,
        settings=runtime.settings,
        resources=runtime.resources,
        features=runtime.features,
        provisioner=runtime.provisioner,
        tickets=runtime.tickets,
        reputation=runtime.reputation,
        quizzes=runtime.quizzes,
        ai_sources=runtime.ai_sources,
        control=runtime.control,
        job_state=runtime.job_state,
    )
    await runtime.features.set_enabled(1, FeatureName.QUIZZES, False)
    now = datetime.now(UTC)
    await runtime.job_state.upsert(
        1, "quizzes.auto_post", last_success_at=now, next_run_at=now, status="ok"
    )

    async def snapshot(
        guild: discord.Guild, *, session: AsyncSession | None = None
    ) -> dict[str, Any]:
        quiz = await runtime.features.get(guild.id, FeatureName.QUIZZES, session=session)
        return {
            "features": [{"name": "quizzes", "enabled": quiz.enabled}],
            "quiz": {"interval_hours": quiz.config.get("interval_hours")},
        }

    page_save = PageSaveExecutor(
        bot=bot,
        executor=executor,
        snapshots=SimpleNamespace(build=snapshot),  # type: ignore[arg-type]
    )
    page = "/control/community/quizzes"
    revision = page_revision(await snapshot(guild), page)
    question = {
        "category": "General",
        "prompt": "What is two plus two?",
        "options": ["3", "4", "5", "6"],
        "correct": 2,
        "explanation": "",
    }
    changes: list[tuple[str, dict[str, Any]]] = [
        ("set_resource", {"key": "quiz_channel", "discord_id": 99}),
        ("set_feature", {"feature": "quizzes", "enabled": True}),
        ("upsert_ticket_type", {"key": "help", "label": "Help", "description": "Get help"}),
        ("set_quiz_schedule", {"interval_hours": 48}),
        ("add_quiz_question", question),
        (
            "upsert_ai_source",
            {"name": "Example", "url": "https://example.org/feed", "category": "news"},
        ),
    ]
    if scenario == "rollback":
        changes.append(("update_quiz_question", {**question, "question_id": 999}))
    if scenario == "race":
        changes = [changes[1]]
    # Exercise all repository types in one transaction without broadening production page ownership.
    monkeypatch.setitem(PAGE_SAVE_ACTIONS_BY_PAGE, page, frozenset(kind for kind, _ in changes))

    action = ControlActionRecord(
        id="test-save",
        guild_id=1,
        actor_id=2,
        action_type=ControlActionType.SAVE_PAGE,
        payload={
            "page_key": page,
            "base_revision": revision,
            "changes": [{"action_type": kind, "payload": payload} for kind, payload in changes],
        },
        idempotency_key="test-save",
        status=ControlActionStatus.CLAIMED,
        claimed_by="worker",
        result=None,
        user_error=None,
        error_reference=None,
        created_at=now,
        claimed_at=now,
        finished_at=None,
    )
    if scenario == "race":
        outcomes = await asyncio.gather(page_save.execute(action), page_save.execute(action))
        assert sorted(result["outcome"] for result in outcomes) == ["conflict", "saved"]
        assert guild.fetch_member.await_count == 2
        return

    result = await page_save.execute(action)
    rollback = scenario == "rollback"
    assert result["outcome"] == ("partial" if rollback else "saved")
    assert result["applied_indices"] == ([] if rollback else list(range(len(changes))))
    assert guild.fetch_member.await_count == 1
    assert (await runtime.resources.get(1, ResourceKey.QUIZ_CHANNEL) is None) == rollback
    config = await runtime.features.get(1, FeatureName.QUIZZES)
    assert config.enabled == (not rollback)
    assert (config.config.get("interval_hours") == 48) == (not rollback)
    assert len(await runtime.tickets.list_types(1)) == (0 if rollback else 1)
    assert len(await runtime.quiz_repository.list_questions(1)) == (0 if rollback else 1)
    assert len(await runtime.ai_sources.list_sources(1)) == (0 if rollback else 1)
    checkpoint = await runtime.job_state.get(1, "quizzes.auto_post")
    assert checkpoint is not None
    assert (checkpoint.status, checkpoint.last_success_at, checkpoint.next_run_at) == (
        ("ok", now, now) if rollback else ("reset", None, None)
    )


@pytest.mark.parametrize("command_name", ["ban", "unban"])
async def test_moderation_fetches_uncached_live_moderator(
    moderation_database: Database, command_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cog, guild, moderator, member, interaction = _moderation_command_context(moderation_database)
    guild.get_member.return_value = None
    guild.fetch_member.side_effect = {moderator.id: moderator, member.id: member}.__getitem__
    monkeypatch.setattr(cog.bot, "fetch_user", AsyncMock(return_value=member))
    if command_name == "ban":
        await cast(Any, cog.ban.callback)(cog, interaction, member, "Spam")
        guild.ban.assert_awaited_once()
        assert [call.args[0] for call in guild.fetch_member.await_args_list] == [
            moderator.id,
            member.id,
        ]
    else:
        await cast(Any, cog.unban.callback)(cog, interaction, str(member.id), "Appeal accepted")
        guild.unban.assert_awaited_once()
        guild.fetch_member.assert_awaited_once_with(moderator.id)


@pytest.mark.parametrize("concurrent", [True, False], ids=["close-race", "uncached-opener"])
async def test_batch3_ticket_close_and_reopen(
    stage5_runtime: BotRuntime, monkeypatch: pytest.MonkeyPatch, concurrent: bool
) -> None:
    runtime = stage5_runtime
    guild = MagicMock(spec=discord.Guild, id=1)
    opener = MagicMock(spec=discord.Member, id=2)
    staff = MagicMock(spec=discord.Member, id=3, guild_permissions=discord.Permissions.all())
    guild.get_member.return_value = None
    guild.fetch_member.return_value = opener
    channel = MagicMock(spec=discord.TextChannel, id=4, guild=guild)
    channel.name = "help"
    guild.get_channel.return_value = channel
    ticket = await runtime.tickets.create(1, 4, 2, "help")
    cog = TicketsCog(
        MagicMock(spec=commands.Bot), runtime.tickets, runtime.resources, runtime.features
    )
    log = AsyncMock(return_value=True)
    monkeypatch.setattr(cog, "_send_transcript", log)
    monkeypatch.setattr(cog, "_transcript", AsyncMock(return_value=b"Transcript"))

    def interaction() -> MagicMock:
        action = MagicMock(spec=discord.Interaction, guild=guild, user=staff, channel=channel)
        action.response.defer = AsyncMock()
        action.response.send_message = AsyncMock()
        action.followup.send = AsyncMock()
        return action

    first = interaction()
    if concurrent:
        second = interaction()
        original_lookup = runtime.tickets.get_by_channel
        ready = asyncio.Barrier(2)

        async def lookup(channel_id: int) -> Any:
            record = await original_lookup(channel_id)
            await ready.wait()
            return record

        monkeypatch.setattr(runtime.tickets, "get_by_channel", lookup)
        await asyncio.gather(cog.close_ticket(first, ""), cog.close_ticket(second, ""))
        async with runtime.database.read_session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(TicketEvent)
                    .where(TicketEvent.ticket_id == ticket.id, TicketEvent.event == "closed")
                )
                == 1
            )
        channel.edit.assert_awaited_once()
        log.assert_awaited_once()
        assert sorted(action.followup.send.call_args.args[0] for action in (first, second)) == [
            "This ticket is already closed or unavailable.",
            "Ticket closed and transcript logged.",
        ]
        assert all(action.followup.send.call_args.kwargs["ephemeral"] for action in (first, second))
    else:
        await cog.close_ticket(first, "")
        channel.set_permissions.assert_awaited_once_with(
            opener, view_channel=False, send_messages=False
        )
        await cog.reopen_ticket(interaction())
        channel.set_permissions.assert_awaited_with(
            opener, view_channel=True, send_messages=True, read_message_history=True
        )
        assert guild.fetch_member.await_count == 2
        guild.fetch_member.assert_awaited_with(opener.id)


async def test_batch3_moderation_rejects_promoted_target(moderation_database: Database) -> None:
    cog, guild, _, member, interaction = _moderation_command_context(moderation_database)
    live_target = MagicMock(spec=discord.Member, id=member.id)
    live_target.top_role.position = 25
    guild.fetch_member.return_value = live_target
    assert await cog._ready_member_action(interaction, member, "moderate_members") is None
    guild.fetch_member.assert_awaited_once_with(member.id)
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_batch3_auto_setup_rejects_demoted_admin() -> None:
    provisioner = SimpleNamespace(apply_mutations=AsyncMock(return_value=[]))
    view = AutoSetupMutationView(
        invoker_id=2,
        guild_id=1,
        provisioner=cast(Any, provisioner),
        plan=AutoSetupPlan(resources=()),
        connected_results=[],
        role_panel_callback=AsyncMock(),
    )
    admin = MagicMock(spec=discord.Member, id=2, guild_permissions=discord.Permissions.all())
    demoted = MagicMock(spec=discord.Member, id=2, guild_permissions=discord.Permissions.none())
    guild = MagicMock(spec=discord.Guild, id=1)
    guild.get_member.return_value = admin
    guild.fetch_member.return_value = demoted
    interaction = MagicMock(spec=discord.Interaction, guild=guild, user=admin)
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    await view.approve.callback(interaction)
    assert not view.completed
    provisioner.apply_mutations.assert_not_awaited()
    guild.fetch_member.assert_awaited_once_with(admin.id)
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_batch3_ai_updates_does_not_replay_after_post_send_crash(
    ai_updates_polling: tuple[AIUpdatesCog, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    cog, destination = ai_updates_polling
    source = await cog.repository.add_source(123, "Feed", "https://example.test/rss", "AI")
    http = MagicMock(spec=aiohttp.ClientSession)
    http.get.return_value = _ai_feed_response(_ai_feed("Crash"))
    cog.http = http
    with monkeypatch.context() as patch:
        patch.setattr(cog.repository, "mark_posted", AsyncMock(side_effect=RuntimeError("Crash")))
        with pytest.raises(RuntimeError, match="Crash"):
            await cog._poll_source(source)

    item = await _ai_update_item(cog, "Crash")
    assert item.delivery_status == "sending"
    assert item.delivery_attempts == 1
    assert await cog.repository.existing_dedupe_keys(123, [item.dedupe_key]) == {item.dedupe_key}
    assert await cog._poll_source(source) == 0
    destination.send.assert_awaited_once()


async def test_batch3_pomodoro_does_not_replay_after_post_send_crash(
    stage5_runtime: BotRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = stage5_runtime
    channel = MagicMock(spec=discord.TextChannel)
    guild = MagicMock(spec=discord.Guild)
    guild.get_channel.return_value = channel
    bot = MagicMock(spec=commands.Bot)
    bot.settings = runtime.settings
    bot.get_guild.return_value = guild
    repository = SQLAlchemyPomodoroRepository(runtime.database)
    await repository.create(1, 2, 3, datetime.now(UTC) - timedelta(minutes=1))
    cog = CoworkingCog(
        bot, CoworkingService(repository), repository, runtime.resources, runtime.features
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            repository,
            "set_delivery_status",
            AsyncMock(side_effect=RuntimeError("Crash")),
            raising=False,
        )
        await cog._complete_due_timers()

    async with runtime.database.read_session() as session:
        timer = (await session.scalars(select(PomodoroSession))).one()
        assert (timer.status, timer.delivery_status) == ("completed", "pending")
        assert timer.completed_at is not None
    await cog._complete_due_timers()
    channel.send.assert_awaited_once()


@pytest.mark.parametrize(
    "error",
    [_discord_send_error(), TimeoutError("Uncertain delivery"), _gateway_timeout()],
    ids=["http-failure", "timeout", "http-504"],
)
async def test_batch3_showcase_reservation_retry(
    stage5_runtime: BotRuntime,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    runtime = stage5_runtime
    bot = MagicMock(spec=commands.Bot)
    bot.settings = runtime.settings
    guild = MagicMock(spec=discord.Guild, id=1)
    thread = MagicMock(spec=discord.Thread, id=2, parent_id=3, mention="<#2>", message_count=10)
    thread.name = "App"
    destination = MagicMock(spec=discord.TextChannel)
    destination.send.return_value = SimpleNamespace(id=4)
    repository = SQLAlchemyShowcaseRepository(runtime.database)
    cog = ShowcaseCog(
        bot, repository, runtime.resources, runtime.features, job_state=runtime.job_state
    )
    monkeypatch.setattr(
        cog, "_resources", AsyncMock(return_value=(SimpleNamespace(id=3), destination))
    )
    ambiguous = getattr(error, "status", None) != 500
    destination.send.side_effect = error
    with pytest.raises(type(error)):
        await cog._post_spotlight(guild, thread, 5)

    async with runtime.database.read_session() as session:
        reservation = (await session.scalars(select(ShowcaseSpotlight))).one_or_none()
        if ambiguous:
            assert reservation is not None
            assert reservation.posted_message_id is None
            assert f"reservation_id={reservation.id}" in caplog.text
        else:
            assert reservation is None

    destination.send.side_effect = None
    retried = await cog._post_spotlight(guild, thread, 5)
    assert (retried is None) == ambiguous
    assert destination.send.await_count == (1 if ambiguous else 2)
    if not ambiguous:
        _assert_retry_nonce(
            [call.kwargs.get("nonce") for call in destination.send.await_args_list],
            "show-17fca5eb4af67bc809",
        )


@pytest.fixture
async def ticket_for_delivery_test(
    stage5_runtime: BotRuntime, monkeypatch: pytest.MonkeyPatch
) -> tuple[TicketsCog, MagicMock, MagicMock]:
    runtime = stage5_runtime
    guild = MagicMock(spec=discord.Guild, id=1)
    guild.get_member.return_value = None
    guild.fetch_member.return_value = MagicMock(spec=discord.Member, id=2)
    channel = MagicMock(spec=discord.TextChannel, id=4, guild=guild)
    channel.name = "help"
    guild.get_channel.return_value = channel
    await runtime.tickets.create(1, 4, 2, "help")
    cog = TicketsCog(
        MagicMock(spec=commands.Bot), runtime.tickets, runtime.resources, runtime.features
    )
    monkeypatch.setattr(cog, "_transcript", AsyncMock(return_value=b"Transcript"))
    monkeypatch.setattr(cog, "_send_transcript", AsyncMock(return_value=True))
    return cog, guild, channel


def _staff_ticket_interaction(guild: MagicMock, channel: MagicMock) -> MagicMock:
    staff = MagicMock(spec=discord.Member, id=3, guild_permissions=discord.Permissions.all())
    action = MagicMock(spec=discord.Interaction, guild=guild, user=staff, channel=channel)
    action.response.defer = AsyncMock()
    action.response.send_message = AsyncMock()
    action.followup.send = AsyncMock()
    return action


async def test_ticket_renames_with_stale_channel_cache(
    ticket_for_delivery_test: tuple[TicketsCog, MagicMock, MagicMock],
) -> None:
    cog, guild, channel = ticket_for_delivery_test
    await cog.tickets.close(channel.id, 3, "Resolved")
    channel.name = "closed-closed-help"
    remote_names: list[str] = []

    async def rename(*, name: str, reason: str) -> MagicMock:
        remote_names.append(name)
        edited = MagicMock(spec=discord.TextChannel, id=channel.id)
        edited.name = name
        return edited

    channel.edit.side_effect = rename
    await cog.reopen_ticket(_staff_ticket_interaction(guild, channel))
    await cog.close_ticket(_staff_ticket_interaction(guild, channel), "Resolved")
    await cog.reopen_ticket(_staff_ticket_interaction(guild, channel))

    assert remote_names == ["help", "closed-help", "help"]


async def test_ticket_reopen_waits_for_close_channel_updates(
    ticket_for_delivery_test: tuple[TicketsCog, MagicMock, MagicMock],
) -> None:
    cog, guild, channel = ticket_for_delivery_test
    closing_permissions = asyncio.Event()
    finish_close = asyncio.Event()
    reopen_deferred = asyncio.Event()
    visible = True

    async def set_permissions(
        _member: discord.Member, *, view_channel: bool, **kwargs: Any
    ) -> None:
        nonlocal visible
        if not view_channel:
            closing_permissions.set()
            await finish_close.wait()
        visible = view_channel

    async def rename(*, name: str, reason: str) -> None:
        channel.name = name

    channel.set_permissions.side_effect = set_permissions
    channel.edit.side_effect = rename
    close = _staff_ticket_interaction(guild, channel)
    reopen = _staff_ticket_interaction(guild, channel)
    reopen.response.defer.side_effect = lambda **kwargs: reopen_deferred.set()
    close_task = asyncio.create_task(cog.close_ticket(close, "Resolved"))
    reopen_task: asyncio.Task[None] | None = None
    defer_task: asyncio.Task[bool] | None = None
    try:
        await asyncio.wait_for(closing_permissions.wait(), timeout=5)
        record = await cog.tickets.get_by_channel(channel.id)
        assert record is not None
        assert record.status == "closed"
        reopen_task = asyncio.create_task(cog.reopen_ticket(reopen))
        defer_task = asyncio.create_task(reopen_deferred.wait())
        done, _ = await asyncio.wait(
            (reopen_task, defer_task), timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        assert done
    finally:
        finish_close.set()
        if defer_task is not None:
            defer_task.cancel()
        await asyncio.gather(close_task, *(task for task in (reopen_task,) if task is not None))
    record = await cog.tickets.get_by_channel(channel.id)
    assert record is not None
    assert record.status == "open"
    assert visible
    assert channel.name == "help"
    reopen.response.defer.assert_awaited_once_with(ephemeral=True)
    reopen.followup.send.assert_awaited_once_with("Ticket reopened.", ephemeral=True)


@pytest.mark.parametrize(
    ("operation", "failure", "logged"),
    [
        ("close", "lookup", True),
        ("close", "lookup", False),
        ("close", "permissions", True),
        ("close", "permissions", False),
        ("close", "missing", True),
        ("reopen", "lookup", True),
        ("reopen", "permissions", True),
    ],
)
async def test_ticket_reports_opener_permission_failures(
    ticket_for_delivery_test: tuple[TicketsCog, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
    failure: str,
    logged: bool,
) -> None:
    cog, guild, channel = ticket_for_delivery_test
    if operation == "reopen":
        await cog.tickets.close(channel.id, 3, "Resolved")
        channel.name = "closed-help"
    monkeypatch.setattr(cog, "_send_transcript", AsyncMock(return_value=logged))
    if failure == "lookup":
        guild.fetch_member.side_effect = _discord_send_error()
    elif failure == "permissions":
        channel.set_permissions.side_effect = _discord_send_error()
    else:
        guild.fetch_member.side_effect = discord.NotFound(MagicMock(status=404), "Unknown Member")

    action = _staff_ticket_interaction(guild, channel)
    if operation == "close":
        await cog.close_ticket(action, "Resolved")
    else:
        await cog.reopen_ticket(action)

    if failure == "missing":
        action.followup.send.assert_awaited_once_with(
            "Ticket closed and transcript logged.", ephemeral=True
        )
        channel.set_permissions.assert_not_awaited()
        assert not caplog.records
        return

    action.followup.send.assert_awaited_once()
    assert action.followup.send.call_args.kwargs["ephemeral"]
    reply = action.followup.send.call_args.args[0]
    expected = "updated" if operation == "close" else "restored"
    assert f"opener channel permissions could not be {expected}" in reply.lower()
    assert "manually" in reply.lower()
    if operation == "close":
        assert ("transcript logged" if logged else "transcript could not be logged") in reply
    assert any(
        record.levelname == "WARNING" and "ticket" in record.name for record in caplog.records
    )


@pytest.mark.parametrize("outcome", ["http-504", "success", "exhausted"])
async def test_pomodoro_retries_only_definite_send_failure(
    stage5_runtime: BotRuntime, outcome: str
) -> None:
    runtime = stage5_runtime
    channel = MagicMock(spec=discord.TextChannel)
    guild = MagicMock(spec=discord.Guild)
    guild.get_channel.return_value = channel
    bot = MagicMock(spec=commands.Bot, settings=runtime.settings)
    bot.get_guild.return_value = guild
    repository = SQLAlchemyPomodoroRepository(runtime.database)
    record = await repository.create(1, 2, 3, datetime.now(UTC) - timedelta(minutes=1))
    cog = CoworkingCog(
        bot, CoworkingService(repository), repository, runtime.resources, runtime.features
    )
    forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing permission")
    channel.send.side_effect = _gateway_timeout() if outcome == "http-504" else forbidden

    async def delivery_status() -> str | None:
        async with runtime.database.read_session() as session:
            timer = await session.get(PomodoroSession, record.id)
            assert timer is not None
            assert timer.completed_at is not None
            assert timer.status == "completed"
            return timer.delivery_status

    await cog._complete_due_timers()
    channel.send.assert_awaited_once()
    assert await delivery_status() == ("interrupted" if outcome == "http-504" else "failed")
    if outcome != "exhausted":
        channel.send.side_effect = None
    for _ in range(4):
        await cog._complete_due_timers()
    assert (
        await delivery_status()
        == {"http-504": "interrupted", "success": "sent", "exhausted": "failed"}[outcome]
    )
    assert channel.send.await_count == {"http-504": 1, "success": 2, "exhausted": 3}[outcome]
    if outcome == "success":
        _assert_retry_nonce(
            [call.kwargs.get("nonce") for call in channel.send.await_args_list],
            f"pomo-done-{record.id}",
        )
