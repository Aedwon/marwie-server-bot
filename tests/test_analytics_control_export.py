from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest

from marwie_bot.config.resources import ResourceKey, ResourceType
from marwie_bot.config.settings import Settings
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.models import (
    AnonymousMessage,
    AnonymousQuestion,
    Guild,
    ModerationCase,
    QuizAnswer,
    QuizQuestion,
    QuizSession,
    ReputationEvent,
    Ticket,
    TicketEvent,
)
from marwie_bot.db.session import Database
from marwie_bot.features.analytics.models import RANGE_KEYS
from marwie_bot.features.analytics.service import AnalyticsService
from marwie_bot.features.control_plane.cog import ControlPlaneCog
from marwie_bot.features.control_plane.executor import ControlActionExecutor
from marwie_bot.features.control_plane.page_revisions import (
    PAGE_REVISION_KEYS,
    build_page_revisions,
)
from marwie_bot.features.control_plane.snapshot import GuildSnapshotBuilder
from marwie_bot.runtime import BotRuntime

CONTROL_ANALYTICS_MODULE = (
    Path(__file__).resolve().parents[1] / "docs-site" / "control-analytics.js"
)
GOLDEN_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "analytics_v2_snapshot.json"
RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
FORBIDDEN_ANALYTICS_KEYS = frozenset(
    {"user_id", "author_id", "question", "content", "message_id", "source_rows"}
)
LEGACY_TOP_LEVEL_KEYS = (
    "period_start",
    "period_end",
    "moderation_cases",
    "tickets_opened",
    "tickets_closed",
    "quiz_answers",
    "quiz_accuracy",
    "anonymous_questions",
    "reputation_events",
)
RANGE_REQUIRED_KEYS = (
    "range_key",
    "bucket_granularity",
    "period_start",
    "period_end",
    "generated_at",
    "moderation_cases",
    "tickets_opened",
    "tickets_closed",
    "tickets_reopened",
    "tickets_closed_distinct",
    "open_ticket_backlog",
    "ticket_median_close_seconds",
    "quiz_answers",
    "quiz_correct",
    "quiz_accuracy",
    "anonymous_questions",
    "anonymous_messages",
    "reputation_events",
    "human_messages",
    "voice_member_minutes",
    "coverage",
    "series",
)
SERIES_BUCKET_REQUIRED_KEYS = (
    "period_start",
    "period_end",
    "moderation_cases",
    "tickets_opened",
    "tickets_closed",
    "tickets_reopened",
    "quiz_answers",
    "quiz_correct",
    "quiz_accuracy",
    "anonymous_questions",
    "anonymous_messages",
    "reputation_events",
    "human_messages",
    "voice_member_minutes",
)
INT_COUNTER_KEYS = (
    "moderation_cases",
    "tickets_opened",
    "tickets_closed",
    "tickets_reopened",
    "quiz_answers",
    "quiz_correct",
    "anonymous_questions",
    "anonymous_messages",
    "reputation_events",
)


def _walk_json_values(value: Any, path: str = "$") -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = [(path, value)]
    if isinstance(value, dict):
        for key, child in value.items():
            items.extend(_walk_json_values(child, f"{path}.{key}"))
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            items.extend(_walk_json_values(child, f"{path}[{idx}]"))
    return items


def _walk_json_keys(value: Any, path: str = "$") -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            keys.append((child_path, str(key)))
            keys.extend(_walk_json_keys(child, child_path))
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            keys.extend(_walk_json_keys(child, f"{path}[{idx}]"))
    return keys


async def _seed_deterministic_analytics_db(
    database: Database, guild_id: int, now: datetime
) -> None:
    async with database.unit_of_work() as session:
        session.add(Guild(guild_id=guild_id))

        # Moderation cases spanning 1d, 3d, 7d, 2w, 1m, and all (> 30d).
        session.add_all(
            [
                ModerationCase(
                    guild_id=guild_id,
                    action="warn",
                    target_id=423456789012345601,
                    moderator_id=423456789012345699,
                    reason="warn-1d",
                    created_at=now - timedelta(hours=2),
                ),
                ModerationCase(
                    guild_id=guild_id,
                    action="timeout",
                    target_id=423456789012345602,
                    moderator_id=423456789012345699,
                    reason="timeout-3d",
                    created_at=now - timedelta(hours=36),
                ),
                ModerationCase(
                    guild_id=guild_id,
                    action="kick",
                    target_id=423456789012345603,
                    moderator_id=423456789012345699,
                    reason="kick-7d",
                    created_at=now - timedelta(days=5),
                ),
                ModerationCase(
                    guild_id=guild_id,
                    action="warn",
                    target_id=423456789012345604,
                    moderator_id=423456789012345699,
                    reason="warn-2w",
                    created_at=now - timedelta(days=10),
                ),
                ModerationCase(
                    guild_id=guild_id,
                    action="ban",
                    target_id=423456789012345605,
                    moderator_id=423456789012345699,
                    reason="ban-1m",
                    created_at=now - timedelta(days=20),
                ),
                ModerationCase(
                    guild_id=guild_id,
                    action="warn",
                    target_id=423456789012345606,
                    moderator_id=423456789012345699,
                    reason="warn-all",
                    created_at=now - timedelta(days=45),
                ),
            ]
        )

        # Tickets:
        # 1) Opened -> closed -> reopened inside 1d (closed_at cleared on reopen).
        t_reopened = Ticket(
            guild_id=guild_id,
            channel_id=523456789012345601,
            opener_id=423456789012345610,
            type_key="support",
            status="open",
            created_at=now - timedelta(hours=10),
            closed_at=None,
        )
        # 2) Opened before 7d window (10d ago), closed inside 1d window (3h ago).
        t_cross_window = Ticket(
            guild_id=guild_id,
            channel_id=523456789012345602,
            opener_id=423456789012345611,
            type_key="support",
            status="closed",
            closed_by=423456789012345699,
            close_reason="resolved",
            created_at=now - timedelta(days=10),
            closed_at=now - timedelta(hours=3),
        )
        # 3) Opened and closed inside 2w window.
        t_two_weeks = Ticket(
            guild_id=guild_id,
            channel_id=523456789012345603,
            opener_id=423456789012345612,
            type_key="billing",
            status="closed",
            closed_by=423456789012345699,
            close_reason="done",
            created_at=now - timedelta(days=9),
            closed_at=now - timedelta(days=8),
        )
        # 4) Open backlog ticket from 20d ago.
        t_open_backlog = Ticket(
            guild_id=guild_id,
            channel_id=523456789012345604,
            opener_id=423456789012345613,
            type_key="general",
            status="claimed",
            claimed_by=423456789012345699,
            created_at=now - timedelta(days=20),
            closed_at=None,
        )
        session.add_all([t_reopened, t_cross_window, t_two_weeks, t_open_backlog])
        await session.flush()

        session.add_all(
            [
                TicketEvent(
                    ticket_id=t_reopened.id,
                    guild_id=guild_id,
                    actor_id=423456789012345610,
                    event="opened",
                    detail="support",
                    created_at=now - timedelta(hours=10),
                ),
                TicketEvent(
                    ticket_id=t_reopened.id,
                    guild_id=guild_id,
                    actor_id=423456789012345699,
                    event="closed",
                    detail="done",
                    created_at=now - timedelta(hours=6),
                ),
                TicketEvent(
                    ticket_id=t_reopened.id,
                    guild_id=guild_id,
                    actor_id=423456789012345610,
                    event="reopened",
                    detail="follow-up",
                    created_at=now - timedelta(hours=2),
                ),
                TicketEvent(
                    ticket_id=t_cross_window.id,
                    guild_id=guild_id,
                    actor_id=423456789012345611,
                    event="opened",
                    detail="support",
                    created_at=now - timedelta(days=10),
                ),
                TicketEvent(
                    ticket_id=t_cross_window.id,
                    guild_id=guild_id,
                    actor_id=423456789012345699,
                    event="closed",
                    detail="resolved",
                    created_at=now - timedelta(hours=3),
                ),
                TicketEvent(
                    ticket_id=t_two_weeks.id,
                    guild_id=guild_id,
                    actor_id=423456789012345612,
                    event="opened",
                    detail="billing",
                    created_at=now - timedelta(days=9),
                ),
                TicketEvent(
                    ticket_id=t_two_weeks.id,
                    guild_id=guild_id,
                    actor_id=423456789012345699,
                    event="closed",
                    detail="done",
                    created_at=now - timedelta(days=8),
                ),
                TicketEvent(
                    ticket_id=t_open_backlog.id,
                    guild_id=guild_id,
                    actor_id=423456789012345613,
                    event="opened",
                    detail="general",
                    created_at=now - timedelta(days=20),
                ),
            ]
        )

        # Quizzes with mixed correctness across buckets and windows.
        question = QuizQuestion(
            guild_id=guild_id,
            category="python",
            prompt="Which statement defines a tuple?",
            option_a="(1,)",
            option_b="[1]",
            option_c="{1}",
            option_d="tuple{1}",
            correct_index=0,
        )
        session.add(question)
        await session.flush()

        q_sessions = [
            QuizSession(
                guild_id=guild_id,
                channel_id=523456789012345620,
                question_id=question.id,
                status="closed",
                starts_at=now - timedelta(hours=4),
                closes_at=now - timedelta(hours=3, minutes=50),
            ),
            QuizSession(
                guild_id=guild_id,
                channel_id=523456789012345620,
                question_id=question.id,
                status="closed",
                starts_at=now - timedelta(hours=2),
                closes_at=now - timedelta(hours=1, minutes=50),
            ),
            QuizSession(
                guild_id=guild_id,
                channel_id=523456789012345620,
                question_id=question.id,
                status="closed",
                starts_at=now - timedelta(days=4),
                closes_at=now - timedelta(days=4) + timedelta(minutes=10),
            ),
            QuizSession(
                guild_id=guild_id,
                channel_id=523456789012345620,
                question_id=question.id,
                status="closed",
                starts_at=now - timedelta(days=18),
                closes_at=now - timedelta(days=18) + timedelta(minutes=10),
            ),
        ]
        session.add_all(q_sessions)
        await session.flush()

        session.add_all(
            [
                QuizAnswer(
                    session_id=q_sessions[0].id,
                    guild_id=guild_id,
                    user_id=423456789012345630,
                    answer_index=0,
                    is_correct=True,
                    answered_at=now - timedelta(hours=4),
                ),
                QuizAnswer(
                    session_id=q_sessions[1].id,
                    guild_id=guild_id,
                    user_id=423456789012345630,
                    answer_index=1,
                    is_correct=False,
                    answered_at=now - timedelta(hours=2),
                ),
                QuizAnswer(
                    session_id=q_sessions[1].id,
                    guild_id=guild_id,
                    user_id=423456789012345631,
                    answer_index=2,
                    is_correct=False,
                    answered_at=now - timedelta(hours=2),
                ),
                QuizAnswer(
                    session_id=q_sessions[1].id,
                    guild_id=guild_id,
                    user_id=423456789012345632,
                    answer_index=3,
                    is_correct=False,
                    answered_at=now - timedelta(hours=2),
                ),
                QuizAnswer(
                    session_id=q_sessions[2].id,
                    guild_id=guild_id,
                    user_id=423456789012345630,
                    answer_index=0,
                    is_correct=True,
                    answered_at=now - timedelta(days=4),
                ),
                QuizAnswer(
                    session_id=q_sessions[2].id,
                    guild_id=guild_id,
                    user_id=423456789012345631,
                    answer_index=0,
                    is_correct=True,
                    answered_at=now - timedelta(days=4),
                ),
                QuizAnswer(
                    session_id=q_sessions[3].id,
                    guild_id=guild_id,
                    user_id=423456789012345630,
                    answer_index=0,
                    is_correct=True,
                    answered_at=now - timedelta(days=18),
                ),
                QuizAnswer(
                    session_id=q_sessions[3].id,
                    guild_id=guild_id,
                    user_id=423456789012345631,
                    answer_index=1,
                    is_correct=False,
                    answered_at=now - timedelta(days=18),
                ),
            ]
        )

        # Published and unpublished anonymous questions and messages.
        session.add_all(
            [
                AnonymousQuestion(
                    guild_id=guild_id,
                    user_id=423456789012345640,
                    channel_id=523456789012345630,
                    message_id=None,
                    question="Unpublished secret question",
                    created_at=now - timedelta(hours=1),
                ),
                AnonymousQuestion(
                    guild_id=guild_id,
                    user_id=423456789012345641,
                    channel_id=523456789012345630,
                    message_id=987654321012345601,
                    question="Published question 1",
                    created_at=now - timedelta(hours=1),
                ),
                AnonymousQuestion(
                    guild_id=guild_id,
                    user_id=423456789012345642,
                    channel_id=523456789012345630,
                    message_id=987654321012345602,
                    question="Published question 2",
                    created_at=now - timedelta(days=12),
                ),
                AnonymousMessage(
                    guild_id=guild_id,
                    user_id=423456789012345643,
                    channel_id=523456789012345631,
                    message_id=None,
                    kind="post",
                    content="Unpublished secret message",
                    created_at=now - timedelta(hours=1),
                ),
                AnonymousMessage(
                    guild_id=guild_id,
                    user_id=423456789012345644,
                    channel_id=523456789012345631,
                    message_id=987654321012345603,
                    kind="post",
                    content="Published message 1",
                    created_at=now - timedelta(hours=1),
                ),
                AnonymousMessage(
                    guild_id=guild_id,
                    user_id=423456789012345645,
                    channel_id=523456789012345631,
                    message_id=987654321012345604,
                    kind="reply",
                    content="Published message 2",
                    created_at=now - timedelta(days=40),
                ),
            ]
        )

        # Reputation events across ranges.
        session.add_all(
            [
                ReputationEvent(
                    guild_id=guild_id,
                    user_id=423456789012345650,
                    kind="community_message",
                    points=2,
                    created_at=now - timedelta(hours=5),
                ),
                ReputationEvent(
                    guild_id=guild_id,
                    user_id=423456789012345651,
                    kind="quiz_correct",
                    points=10,
                    created_at=now - timedelta(hours=50),
                ),
                ReputationEvent(
                    guild_id=guild_id,
                    user_id=423456789012345652,
                    kind="staff_award",
                    points=25,
                    actor_id=423456789012345699,
                    created_at=now - timedelta(days=4),
                ),
                ReputationEvent(
                    guild_id=guild_id,
                    user_id=423456789012345653,
                    kind="community_message",
                    points=2,
                    created_at=now - timedelta(days=12),
                ),
                ReputationEvent(
                    guild_id=guild_id,
                    user_id=423456789012345654,
                    kind="community_message",
                    points=2,
                    created_at=now - timedelta(days=25),
                ),
            ]
        )


def _make_fake_guild(guild_id: int) -> Any:
    bot_member = SimpleNamespace(
        id=323456789012345678,
        guild_permissions=discord.Permissions(administrator=True),
        top_role=SimpleNamespace(position=5),
    )
    emoji = SimpleNamespace(
        id=723456789012345678,
        name="marwie_spark",
        animated=False,
        available=True,
        url="https://cdn.discordapp.com/emojis/723456789012345678.webp",
    )
    member = SimpleNamespace(
        id=423456789012345601,
        display_name="CommunityMember",
        bot=False,
    )
    return SimpleNamespace(
        id=guild_id,
        name="Marwie Test Guild",
        icon=None,
        owner_id=223456789012345678,
        features=("COMMUNITY",),
        emojis=[emoji],
        me=bot_member,
        channels=[],
        categories=[],
        text_channels=[],
        voice_channels=[],
        forums=[],
        roles=[],
        members=[member],
        chunked=True,
        get_channel=lambda _cid: None,
        get_role=lambda _rid: None,
    )


async def test_control_refresh_snapshot_exports_v2_without_pii_or_raw_snowflakes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "control_export_v2.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    guild_id = 123456789012345678
    fixed_now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    database = Database(db_url)
    try:
        await _seed_deterministic_analytics_db(database, guild_id, fixed_now)
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=db_url,
            enable_background_tasks=False,
        )
        runtime = BotRuntime.create(database, settings, clock=lambda: fixed_now)
        await runtime.resources.set_resource(
            guild_id=guild_id,
            key=ResourceKey.MODERATION_LOG,
            resource_type=ResourceType.CHANNEL,
            discord_id=523456789012345678,
            updated_by=223456789012345678,
        )
        await runtime.control.save_notification_panel(
            guild_id=guild_id,
            channel_id=523456789012345679,
            message_id=823456789012345678,
            title="Roles",
            description="Pick a role",
            buttons=[
                {
                    "role_id": 623456789012345678,
                    "label": "Updates",
                    "emoji": "",
                    "style": "primary",
                }
            ],
            updated_by=223456789012345678,
        )

        fake_guild = _make_fake_guild(guild_id)
        fake_bot = SimpleNamespace(
            get_guild=lambda gid: fake_guild if gid == guild_id else None,
            guilds=[fake_guild],
        )
        executor = ControlActionExecutor(
            bot=cast(Any, fake_bot),
            settings=runtime.settings,
            resources=runtime.resources,
            features=runtime.features,
            provisioner=runtime.provisioner,
            tickets=runtime.tickets,
            reputation=runtime.reputation,
            quizzes=runtime.quizzes,
            ai_sources=runtime.ai_sources,
            control=runtime.control,
        )
        snapshots = GuildSnapshotBuilder(
            resources=runtime.resources,
            features=runtime.features,
            tickets=runtime.tickets,
            ai_sources=runtime.ai_sources,
            control=runtime.control,
            provisioner=runtime.provisioner,
            settings=runtime.settings,
            quizzes=runtime.quizzes,
        )
        cog = ControlPlaneCog(
            bot=cast(Any, fake_bot),
            settings=runtime.settings,
            repository=runtime.control,
            executor=executor,
            snapshots=snapshots,
            analytics=runtime.analytics,
        )

        await cog._refresh_snapshot(guild_id)
        persisted = await runtime.control.get_snapshot(guild_id)
        assert persisted is not None

        snapshot = persisted.snapshot
        analytics = snapshot["analytics"]

        assert analytics["schema_version"] == 2
        assert analytics["default_range"] == "7d"
        assert RFC3339_UTC_RE.match(analytics["generated_at"])
        assert set(analytics["coverage"].keys()) == {"business_events", "messages", "voice"}
        assert tuple(analytics["ranges"].keys()) == RANGE_KEYS

        report_7d = analytics["ranges"]["7d"]
        for key in LEGACY_TOP_LEVEL_KEYS:
            assert analytics[key] == report_7d[key]

        for key_path, key_name in _walk_json_keys(analytics, "$.analytics"):
            assert key_name not in FORBIDDEN_ANALYTICS_KEYS, (
                f"Forbidden PII key {key_name!r} at {key_path}"
            )

        for value_path, val in _walk_json_values(snapshot, "$"):
            is_raw_snowflake = (
                isinstance(val, int) and not isinstance(val, bool) and abs(val) >= 10**15
            )
            assert not is_raw_snowflake, f"Raw integer snowflake {val!r} found at {value_path}"
    finally:
        await database.close()


def test_page_revisions_are_invariant_to_analytics_changes() -> None:
    snapshot: dict[str, Any] = {
        "features": [
            {"name": "reputation", "enabled": True, "config": {"thresholds": {"builder": 50}}},
            {"name": "quizzes", "enabled": True, "config": {"interval_hours": 24}},
            {"name": "analytics", "enabled": True, "config": {}},
        ],
        "reputation": {"thresholds": {"builder": 50, "contributor": 150, "mentor": 500}},
        "quiz": {"interval_hours": 24, "questions": []},
        "resources": [{"key": "analytics", "id": "523456789012345678"}],
        "ai_sources": [],
        "ticket_types": [],
        "notification_panel": None,
        "log_exclusions": [],
        "analytics": {
            "schema_version": 2,
            "generated_at": "2026-11-19T12:00:00.000000Z",
            "default_range": "7d",
            "period_start": "2026-11-12T12:00:00.000000Z",
            "period_end": "2026-11-19T12:00:00.000000Z",
            "moderation_cases": 3,
            "tickets_opened": 1,
            "tickets_closed": 2,
            "quiz_answers": 6,
            "quiz_accuracy": 0.5,
            "anonymous_questions": 1,
            "reputation_events": 3,
            "coverage": {
                "business_events": {
                    "status": "complete",
                    "covered_ratio": 1.0,
                    "gap_count": 0,
                    "dropped_events": 0,
                    "note": None,
                },
                "messages": {
                    "status": "unavailable",
                    "covered_ratio": 0.0,
                    "gap_count": 0,
                    "dropped_events": 0,
                    "note": "Passive telemetry disabled",
                },
                "voice": {
                    "status": "unavailable",
                    "covered_ratio": 0.0,
                    "gap_count": 0,
                    "dropped_events": 0,
                    "note": "Passive telemetry disabled",
                },
            },
            "ranges": {
                "7d": {
                    "range_key": "7d",
                    "moderation_cases": 3,
                    "series": [
                        {
                            "period_start": "2026-11-18T12:00:00.000000Z",
                            "period_end": "2026-11-19T12:00:00.000000Z",
                            "moderation_cases": 1,
                        }
                    ],
                }
            },
        },
    }

    revisions_before = build_page_revisions(snapshot)
    assert set(revisions_before.keys()) == set(PAGE_REVISION_KEYS)

    mutated = deepcopy(snapshot)
    mutated["analytics"]["generated_at"] = "2026-11-19T13:00:00.000000Z"
    mutated["analytics"]["moderation_cases"] = 99
    mutated["analytics"]["tickets_opened"] = 42
    mutated["analytics"]["quiz_accuracy"] = 0.99
    mutated["analytics"]["coverage"]["messages"]["status"] = "partial"
    mutated["analytics"]["coverage"]["messages"]["gap_count"] = 2
    mutated["analytics"]["ranges"]["7d"]["moderation_cases"] = 99
    mutated["analytics"]["ranges"]["7d"]["series"][0]["moderation_cases"] = 99

    revisions_after = build_page_revisions(mutated)
    assert revisions_before == revisions_after


async def test_analytics_v2_golden_fixture_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Asia/Manila")
    db_path = tmp_path / "golden_analytics_v2.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    guild_id = 123456789012345678
    fixed_now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    database = Database(db_url)
    try:
        await _seed_deterministic_analytics_db(database, guild_id, fixed_now)
        produced = (
            await AnalyticsService(database).dashboard(guild_id, now=fixed_now)
        ).to_snapshot()
    finally:
        await database.close()

    expected = json.loads(GOLDEN_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert produced == expected

    # Verify RFC 3339 Z timestamp format everywhere and backward-compatible keys.
    for field in ("generated_at", "period_start", "period_end"):
        assert RFC3339_UTC_RE.match(produced[field])
    for key in LEGACY_TOP_LEVEL_KEYS:
        assert key in produced
        assert produced[key] == produced["ranges"]["7d"][key]

    saw_zero_bucket = False
    for range_key in RANGE_KEYS:
        report = produced["ranges"][range_key]
        for required_key in RANGE_REQUIRED_KEYS:
            assert required_key in report
        for ts_field in ("generated_at", "period_start", "period_end"):
            assert RFC3339_UTC_RE.match(report[ts_field])
        assert report["human_messages"] is None
        assert report["voice_member_minutes"] is None
        for counter in (*INT_COUNTER_KEYS, "tickets_closed_distinct", "open_ticket_backlog"):
            assert isinstance(report[counter], int)
            assert not isinstance(report[counter], bool)

        for bucket in report["series"]:
            for required_key in SERIES_BUCKET_REQUIRED_KEYS:
                assert required_key in bucket
            for ts_field in ("period_start", "period_end"):
                assert RFC3339_UTC_RE.match(bucket[ts_field])
            assert bucket["human_messages"] is None
            assert bucket["voice_member_minutes"] is None
            for counter in INT_COUNTER_KEYS:
                assert isinstance(bucket[counter], int)
                assert not isinstance(bucket[counter], bool)
            if bucket["quiz_answers"] == 0:
                assert bucket["quiz_accuracy"] is None
                saw_zero_bucket = True
            else:
                assert isinstance(bucket["quiz_accuracy"], float)

    assert saw_zero_bucket


@pytest.fixture
def node_binary() -> str:
    node = shutil.which("node")
    if node is None:
        fallback = Path("/opt/homebrew/bin/node")
        if fallback.is_file() and os.access(fallback, os.X_OK):
            node = str(fallback)
        else:
            pytest.skip("Node.js is unavailable on PATH and at /opt/homebrew/bin/node")

    return node


async def test_stage6_node_control_analytics_snapshot_parity(
    tmp_path: Path, node_binary: str
) -> None:
    db_url = f"sqlite:///{tmp_path / 'stage6_node_control.db'}"
    await upgrade_database(db_url)
    fixed_now = datetime(2026, 11, 19, 12, tzinfo=UTC)
    guild_id = 123456789012345678
    empty_guild_id = guild_id + 1
    database = Database(db_url)
    try:
        await _seed_deterministic_analytics_db(database, guild_id, fixed_now)
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=empty_guild_id))
        service = AnalyticsService(database)
        populated = (await service.dashboard(guild_id, now=fixed_now)).to_snapshot()
        empty = (await service.dashboard(empty_guild_id, now=fixed_now)).to_snapshot()
    finally:
        await database.close()

    golden = json.loads(GOLDEN_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert golden["schema_version"] == populated["schema_version"] == empty["schema_version"] == 2
    assert empty["quiz_answers"] == 0
    assert empty["quiz_accuracy"] is None
    legacy = {key: golden[key] for key in LEGACY_TOP_LEVEL_KEYS}
    script = """
        import assert from 'node:assert/strict';
        import { readFileSync } from 'node:fs';
        import { pathToFileURL } from 'node:url';

        const { analyticsPageMarkup, createAnalyticsPageDefinition } =
          await import(pathToFileURL(process.argv[1]).href);
        const snapshot = JSON.parse(readFileSync(0, 'utf8'));
        const page = createAnalyticsPageDefinition();
        const persisted = page.selectPersisted(snapshot);
        assert.deepEqual(persisted, { enabled: true });
        const draft = page.cloneDraft(persisted);
        assert.deepEqual(page.validateDraft(draft), {});
        assert.deepEqual(page.diffDraft(persisted, draft), []);
        draft.enabled = false;
        assert.deepEqual(page.validateDraft(draft), {});
        assert.deepEqual(page.diffDraft(persisted, draft), [
          { action_type: 'set_feature', payload: { feature: 'analytics', enabled: false } },
        ]);
        const state = { mode: 'read', persisted };
        process.stdout.write(analyticsPageMarkup({ state, snapshot }));
    """
    labels = (
        "Moderation cases",
        "Tickets opened",
        "Tickets closed",
        "Quiz answers",
        "Quiz accuracy",
        "Anonymous questions",
        "Reputation events",
    )
    with_answers = ("3", "1", "2", "6", "50%", "1", "3")
    cases = (
        ("golden v2", golden, with_answers),
        ("legacy flat keys", legacy, with_answers),
        ("fresh v2", populated, with_answers),
        (
            "fresh v2 without answers",
            empty,
            ("0", "0", "0", "0", "No answers in this period", "0", "0"),
        ),
    )
    for name, payload, expected_values in cases:
        wrapper = {
            "features": [{"name": "analytics", "enabled": True, "config": {}}],
            "resources": [
                {
                    "key": "analytics",
                    "id": "523456789012345678",
                    "name": "weekly-analytics",
                    "exists": True,
                    "kind": "text",
                }
            ],
            "analytics": payload,
        }
        rendered = {}
        for tz in ("UTC", "Asia/Manila"):
            result = await asyncio.to_thread(
                subprocess.run,
                [node_binary, "--input-type=module", "-e", script, str(CONTROL_ANALYTICS_MODULE)],
                input=json.dumps(wrapper).encode("utf-8"),
                capture_output=True,
                check=False,
                timeout=15,
                env={**os.environ, "TZ": tz, "LC_ALL": "en_US.UTF-8"},
            )
            assert result.returncode == 0, (name, tz, result.stderr.decode("utf-8"))
            assert result.stderr == b"", (name, tz)
            rendered[tz] = result.stdout
            html = result.stdout.decode("utf-8")
            assert "<h1>Analytics</h1>" in html
            assert '<dl class="analytics-metrics"' in html
            assert html.count("<dt>") == html.count("<dd>") == 7
            assert "Analytics data unavailable" not in html
            assert "<strong>weekly-analytics</strong>" in html
            assert re.findall(r"<dt>([^<]+)</dt>\s*<dd>([^<]+)</dd>", html) == list(
                zip(labels, expected_values, strict=True)
            ), (name, tz)
            assert "<strong>From</strong> Nov 12, 2026, 12:00 PM UTC</span>" in html
            assert "<strong>To</strong> Nov 19, 2026, 12:00 PM UTC</span>" in html

        assert rendered["UTC"] == rendered["Asia/Manila"], name
