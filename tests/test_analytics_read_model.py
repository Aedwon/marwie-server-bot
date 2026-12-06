from __future__ import annotations

import ast
import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.db.job_state import SQLAlchemyJobStateRepository
from marwie_bot.db.migrations import PROJECT_ROOT, upgrade_database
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
from marwie_bot.db.session import Database, normalize_database_url
from marwie_bot.features.analytics import cog as analytics_cog_module
from marwie_bot.features.analytics.cog import WEEKLY_REPORT_JOB_KEY, AnalyticsCog
from marwie_bot.features.analytics.models import (
    RANGE_KEYS,
    AnalyticsDashboardV2,
    CoverageSummary,
    MetricBucket,
    RangeKey,
    RangeReport,
    RatioValue,
    plan_buckets,
)
from marwie_bot.features.analytics.repository import (
    SQLAlchemyAnalyticsRepository,
    TicketOperationalSummary,
)
from marwie_bot.features.analytics.service import AnalyticsService
from marwie_bot.features.configuration.repository import (
    SQLAlchemyFeatureConfigRepository,
    SQLAlchemyResourceRepository,
)
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository


def _assert_contiguous_utc_slices(
    slices: list[tuple[datetime, datetime]],
    *,
    expected_start: datetime,
    expected_end: datetime,
    expected_count: int | None = None,
) -> None:
    assert len(slices) >= 1
    if expected_count is not None:
        assert len(slices) == expected_count
    assert slices[0][0] == expected_start
    assert slices[-1][1] == expected_end
    for idx, (start, end) in enumerate(slices):
        assert start.tzinfo is UTC
        assert end.tzinfo is UTC
        assert start < end
        if idx > 0:
            assert slices[idx - 1][1] == start


def test_plan_buckets_fixed_ranges_and_timezone_normalization() -> None:
    manila = timezone(timedelta(hours=8))
    now_manila = datetime(2026, 11, 19, 18, 30, 15, 123456, tzinfo=manila)
    now_utc = datetime(2026, 11, 19, 10, 30, 15, 123456, tzinfo=UTC)

    expected_specs: dict[RangeKey, tuple[str, int, timedelta, timedelta]] = {
        "1d": ("hour", 24, timedelta(hours=24), timedelta(hours=1)),
        "3d": ("6hour", 12, timedelta(hours=72), timedelta(hours=6)),
        "7d": ("day", 7, timedelta(hours=168), timedelta(days=1)),
        "2w": ("day", 14, timedelta(days=14), timedelta(days=1)),
        "1m": ("day", 30, timedelta(days=30), timedelta(days=1)),
    }

    for range_key, (expected_granularity, count, total_span, step) in expected_specs.items():
        granularity, slices = plan_buckets(range_key, now_manila)
        assert granularity == expected_granularity
        _assert_contiguous_utc_slices(
            slices,
            expected_start=now_utc - total_span,
            expected_end=now_utc,
            expected_count=count,
        )
        for start, end in slices:
            assert end - start == step

    naive_now = now_utc.replace(tzinfo=None)
    granularity, slices = plan_buckets("1d", naive_now)
    assert granularity == "hour"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=now_utc - timedelta(hours=24),
        expected_end=now_utc,
        expected_count=24,
    )


def test_plan_buckets_all_range_edge_cases_and_spans() -> None:
    now_utc = datetime(2026, 11, 19, 10, 30, 0, tzinfo=UTC)

    # earliest=None -> 1 day fallback
    granularity, slices = plan_buckets("all", now_utc, earliest=None)
    assert granularity == "day"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=now_utc - timedelta(days=1),
        expected_end=now_utc,
        expected_count=1,
    )

    # earliest >= now -> 1 day fallback
    for offset in (timedelta(0), timedelta(hours=2)):
        granularity, slices = plan_buckets("all", now_utc, earliest=now_utc + offset)
        assert granularity == "day"
        _assert_contiguous_utc_slices(
            slices,
            expected_start=now_utc - timedelta(days=1),
            expected_end=now_utc,
            expected_count=1,
        )

    # Short span <= 24h (30m -> 1 hour-granularity slice)
    earliest_30m = now_utc - timedelta(minutes=30)
    granularity, slices = plan_buckets("all", now_utc, earliest=earliest_30m)
    assert granularity == "hour"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=earliest_30m,
        expected_end=now_utc,
        expected_count=1,
    )

    # Short span <= 24h (10h -> 10 slices)
    earliest_10h = now_utc - timedelta(hours=10)
    granularity, slices = plan_buckets("all", now_utc, earliest=earliest_10h)
    assert granularity == "hour"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=earliest_10h,
        expected_end=now_utc,
        expected_count=10,
    )

    # Exact 24h boundary -> <= 12 slices
    earliest_24h = now_utc - timedelta(hours=24)
    granularity, slices = plan_buckets("all", now_utc, earliest=earliest_24h)
    assert granularity == "hour"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=earliest_24h,
        expected_end=now_utc,
        expected_count=12,
    )

    # 48h -> 6hour granularity, 8 slices
    earliest_48h = now_utc - timedelta(hours=48)
    granularity, slices = plan_buckets("all", now_utc, earliest=earliest_48h)
    assert granularity == "6hour"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=earliest_48h,
        expected_end=now_utc,
        expected_count=8,
    )

    # 10d -> day granularity, 10 slices
    earliest_10d = now_utc - timedelta(days=10)
    granularity, slices = plan_buckets("all", now_utc, earliest=earliest_10d)
    assert granularity == "day"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=earliest_10d,
        expected_end=now_utc,
        expected_count=10,
    )

    # Multi-month span with non-UTC earliest -> week granularity, 12 slices
    manila = timezone(timedelta(hours=8))
    earliest_manila = (now_utc - timedelta(days=180)).astimezone(manila)
    granularity, slices = plan_buckets("all", now_utc, earliest=earliest_manila)
    assert granularity == "week"
    _assert_contiguous_utc_slices(
        slices,
        expected_start=now_utc - timedelta(days=180),
        expected_end=now_utc,
        expected_count=12,
    )


def test_ratio_value_and_coverage_summary() -> None:
    assert RatioValue(0, 0).rate is None
    assert RatioValue(3, 4).rate == pytest.approx(0.75)

    coverage = CoverageSummary(
        status="partial",
        covered_ratio=0.92,
        gap_count=1,
        dropped_events=3,
        note="1 outage gap",
    )
    assert coverage.to_dict() == {
        "status": "partial",
        "covered_ratio": 0.92,
        "gap_count": 1,
        "dropped_events": 3,
        "note": "1 outage gap",
    }


def test_metric_bucket_range_report_and_dashboard_serialization() -> None:
    generated_at = datetime(2026, 11, 19, 10, 30, 0, tzinfo=UTC)
    bucket_start = datetime(2026, 11, 18, 10, 0, 0, tzinfo=UTC)
    bucket_end = datetime(2026, 11, 18, 11, 0, 0, tzinfo=UTC)

    bucket = MetricBucket(
        period_start=bucket_start,
        period_end=bucket_end,
        moderation_cases=1,
        tickets_opened=2,
        tickets_closed=1,
        tickets_reopened=1,
        quiz_answers=4,
        quiz_correct=3,
        anonymous_questions=1,
        anonymous_messages=2,
        reputation_events=7,
        human_messages=None,
        voice_member_minutes=0,
    )
    assert bucket.quiz_accuracy == RatioValue(3, 4)
    assert bucket.to_dict() == {
        "period_start": "2026-11-18T10:00:00.000000Z",
        "period_end": "2026-11-18T11:00:00.000000Z",
        "moderation_cases": 1,
        "tickets_opened": 2,
        "tickets_closed": 1,
        "tickets_reopened": 1,
        "quiz_answers": 4,
        "quiz_correct": 3,
        "quiz_accuracy": 0.75,
        "anonymous_questions": 1,
        "anonymous_messages": 2,
        "reputation_events": 7,
        "human_messages": None,
        "voice_member_minutes": 0,
    }

    coverage = {
        "business_events": CoverageSummary("complete", 1.0, 0, 0, None),
        "messages": CoverageSummary("unavailable", 0.0, 0, 0, "Passive telemetry disabled"),
        "voice": CoverageSummary("unavailable", 0.0, 0, 0, "Passive telemetry disabled"),
    }

    def make_report(range_key: RangeKey, offset_days: int) -> RangeReport:
        start = generated_at - timedelta(days=offset_days)
        totals = MetricBucket(
            period_start=start,
            period_end=generated_at,
            moderation_cases=offset_days,
            tickets_opened=offset_days + 1,
            tickets_closed=offset_days,
            tickets_reopened=1,
            quiz_answers=4,
            quiz_correct=1,
            anonymous_questions=2,
            anonymous_messages=3,
            reputation_events=10 * offset_days,
            human_messages=None,
            voice_member_minutes=None,
        )
        return RangeReport(
            range_key=range_key,
            bucket_granularity="day",
            period_start=start,
            period_end=generated_at,
            generated_at=generated_at,
            coverage=coverage,
            totals=totals,
            quiz_accuracy=totals.quiz_accuracy,
            tickets_closed_distinct=offset_days,
            open_ticket_backlog=2,
            ticket_median_close_seconds=1840,
            series=(bucket,),
        )

    reports: dict[RangeKey, RangeReport] = {
        "all": make_report("all", 90),
        "1m": make_report("1m", 30),
        "2w": make_report("2w", 14),
        "7d": make_report("7d", 7),
        "3d": make_report("3d", 3),
        "1d": make_report("1d", 1),
    }

    report_7d_dict = reports["7d"].to_dict()
    assert report_7d_dict["range_key"] == "7d"
    assert report_7d_dict["bucket_granularity"] == "day"
    assert report_7d_dict["period_start"] == "2026-11-12T10:30:00.000000Z"
    assert report_7d_dict["period_end"] == "2026-11-19T10:30:00.000000Z"
    assert report_7d_dict["generated_at"] == "2026-11-19T10:30:00.000000Z"
    assert report_7d_dict["moderation_cases"] == 7
    assert report_7d_dict["tickets_opened"] == 8
    assert report_7d_dict["tickets_closed"] == 7
    assert report_7d_dict["tickets_reopened"] == 1
    assert report_7d_dict["tickets_closed_distinct"] == 7
    assert report_7d_dict["open_ticket_backlog"] == 2
    assert report_7d_dict["ticket_median_close_seconds"] == 1840
    assert report_7d_dict["quiz_answers"] == 4
    assert report_7d_dict["quiz_correct"] == 1
    assert report_7d_dict["quiz_accuracy"] == pytest.approx(0.25)
    assert report_7d_dict["anonymous_questions"] == 2
    assert report_7d_dict["anonymous_messages"] == 3
    assert report_7d_dict["reputation_events"] == 70
    assert report_7d_dict["human_messages"] is None
    assert report_7d_dict["voice_member_minutes"] is None
    assert report_7d_dict["coverage"]["business_events"]["status"] == "complete"
    assert len(report_7d_dict["series"]) == 1

    dashboard = AnalyticsDashboardV2(ranges=reports, generated_at=generated_at)
    snapshot = dashboard.to_snapshot()
    assert snapshot["schema_version"] == 2
    assert snapshot["generated_at"] == "2026-11-19T10:30:00.000000Z"
    assert snapshot["default_range"] == "7d"
    assert snapshot["period_start"] == report_7d_dict["period_start"]
    assert snapshot["period_end"] == report_7d_dict["period_end"]
    assert snapshot["moderation_cases"] == report_7d_dict["moderation_cases"]
    assert snapshot["tickets_opened"] == report_7d_dict["tickets_opened"]
    assert snapshot["tickets_closed"] == report_7d_dict["tickets_closed"]
    assert snapshot["quiz_answers"] == report_7d_dict["quiz_answers"]
    assert snapshot["quiz_accuracy"] == report_7d_dict["quiz_accuracy"]
    assert snapshot["anonymous_questions"] == report_7d_dict["anonymous_questions"]
    assert snapshot["reputation_events"] == report_7d_dict["reputation_events"]
    assert snapshot["coverage"] == report_7d_dict["coverage"]
    assert tuple(snapshot["ranges"].keys()) == RANGE_KEYS
    for key in RANGE_KEYS:
        assert snapshot["ranges"][key] == reports[key].to_dict()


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


async def test_migration_0009_backfills_missing_ticket_events_idempotently(tmp_path: Path) -> None:
    db_path = tmp_path / "migration_0009.db"
    db_url = f"sqlite:///{db_path}"

    await _run_alembic(db_url, "upgrade", "20261119_0008")

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO guilds (guild_id, created_at) VALUES (?, ?)",
            (101, "2026-11-01 00:00:00.000000"),
        )
        # 1: Open ticket missing opened event
        conn.execute(
            """
            INSERT INTO tickets (
                id, guild_id, channel_id, opener_id, type_key, status,
                claimed_by, closed_by, close_reason, created_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                101,
                5001,
                7001,
                "support",
                "open",
                None,
                None,
                None,
                "2026-11-10 08:00:00.000000",
                None,
            ),
        )
        # 2: Closed ticket missing both opened and closed events
        conn.execute(
            """
            INSERT INTO tickets (
                id, guild_id, channel_id, opener_id, type_key, status,
                claimed_by, closed_by, close_reason, created_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                2,
                101,
                5002,
                7002,
                "billing",
                "closed",
                None,
                9002,
                "resolved",
                "2026-11-11 09:00:00.000000",
                "2026-11-12 15:30:00.000000",
            ),
        )
        # 3: Closed ticket that already has both opened and closed events
        conn.execute(
            """
            INSERT INTO tickets (
                id, guild_id, channel_id, opener_id, type_key, status,
                claimed_by, closed_by, close_reason, created_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                3,
                101,
                5003,
                7003,
                "general",
                "closed",
                None,
                9003,
                "done",
                "2026-11-12 10:00:00.000000",
                "2026-11-12 11:00:00.000000",
            ),
        )
        conn.execute(
            """
            INSERT INTO ticket_events (ticket_id, guild_id, actor_id, event, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (3, 101, 7003, "opened", "general", "2026-11-12 10:00:00.000000"),
        )
        conn.execute(
            """
            INSERT INTO ticket_events (ticket_id, guild_id, actor_id, event, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (3, 101, 9003, "closed", "done", "2026-11-12 11:00:00.000000"),
        )
        # 4: Deleted ticket with closed_at set -> gets opened if missing, NEVER a fake closed event
        conn.execute(
            """
            INSERT INTO tickets (
                id, guild_id, channel_id, opener_id, type_key, status,
                claimed_by, closed_by, close_reason, created_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                4,
                101,
                5004,
                7004,
                "general",
                "deleted",
                None,
                None,
                None,
                "2026-11-13 10:00:00.000000",
                "2026-11-13 12:00:00.000000",
            ),
        )
        conn.commit()

    await _run_alembic(db_url, "upgrade", "head")

    def _fetch_events() -> list[tuple[int, int, int | None, str, str | None, str]]:
        with sqlite3.connect(db_path) as conn:
            return conn.execute(
                """
                SELECT ticket_id, guild_id, actor_id, event, detail, created_at
                FROM ticket_events
                ORDER BY ticket_id, event, id
                """
            ).fetchall()

    expected_events = [
        (1, 101, 7001, "opened", "support", "2026-11-10 08:00:00.000000"),
        (2, 101, 9002, "closed", "resolved", "2026-11-12 15:30:00.000000"),
        (2, 101, 7002, "opened", "billing", "2026-11-11 09:00:00.000000"),
        (3, 101, 9003, "closed", "done", "2026-11-12 11:00:00.000000"),
        (3, 101, 7003, "opened", "general", "2026-11-12 10:00:00.000000"),
        (4, 101, 7004, "opened", "general", "2026-11-13 10:00:00.000000"),
    ]
    assert _fetch_events() == expected_events

    await _run_alembic(db_url, "downgrade", "20261119_0008")
    await _run_alembic(db_url, "upgrade", "head")
    assert _fetch_events() == expected_events


async def test_ticket_reopen_survives_in_event_based_analytics(tmp_path: Path) -> None:
    db_path = tmp_path / "ticket_reopen.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    database = Database(db_url)
    try:
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=1))

        ticket_repo = SQLAlchemyTicketRepository(database)
        created = await ticket_repo.create(
            guild_id=1, channel_id=8801, opener_id=501, type_key="support"
        )
        assert created.channel_id is not None
        closed = await ticket_repo.set_state(
            channel_id=created.channel_id, status="closed", actor_id=601, detail="resolved"
        )
        assert closed is not None
        reopened = await ticket_repo.set_state(
            channel_id=created.channel_id, status="open", actor_id=602, detail="need follow-up"
        )
        assert reopened is not None
        assert reopened.closed_at is None

        now = datetime.now(UTC) + timedelta(seconds=5)
        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(1, "7d", now=now)

        assert report.totals.tickets_opened == 1
        assert report.totals.tickets_closed == 1
        assert report.tickets_closed_distinct == 1
        assert report.totals.tickets_reopened == 1
        assert report.open_ticket_backlog == 1
        assert report.ticket_median_close_seconds is not None
        assert report.ticket_median_close_seconds >= 0
    finally:
        await database.close()


async def test_cross_window_median_close_seconds(tmp_path: Path) -> None:
    db_path = tmp_path / "cross_window_median.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    opened_at = now - timedelta(days=10)
    closed_at = now - timedelta(hours=1)
    expected_seconds = round((closed_at - opened_at).total_seconds())

    database = Database(db_url)
    try:
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=1))
            ticket = Ticket(
                guild_id=1,
                channel_id=9901,
                opener_id=401,
                type_key="support",
                status="closed",
                closed_by=402,
                close_reason="done",
                created_at=opened_at,
                closed_at=closed_at,
            )
            session.add(ticket)
            await session.flush()
            session.add_all(
                [
                    TicketEvent(
                        ticket_id=ticket.id,
                        guild_id=1,
                        actor_id=401,
                        event="opened",
                        detail="support",
                        created_at=opened_at,
                    ),
                    TicketEvent(
                        ticket_id=ticket.id,
                        guild_id=1,
                        actor_id=402,
                        event="closed",
                        detail="done",
                        created_at=closed_at,
                    ),
                ]
            )

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(1, "7d", now=now)
        assert report.totals.tickets_opened == 0
        assert report.totals.tickets_closed == 1
        assert report.tickets_closed_distinct == 1
        assert report.ticket_median_close_seconds == expected_seconds
        assert isinstance(
            TicketOperationalSummary(0, 1, 1, 0, 0, expected_seconds),
            TicketOperationalSummary,
        )
    finally:
        await database.close()


async def test_quiz_accuracy_aggregates_counts_not_bucket_percentages(tmp_path: Path) -> None:
    db_path = tmp_path / "quiz_ratio.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    bucket_1_ts = now - timedelta(hours=36)
    bucket_2_ts = now - timedelta(hours=12)

    database = Database(db_url)
    try:
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=1))
            question = QuizQuestion(
                guild_id=1,
                category="general",
                prompt="Question?",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_index=0,
            )
            session.add(question)
            await session.flush()
            session_1 = QuizSession(
                guild_id=1,
                channel_id=100,
                question_id=question.id,
                status="closed",
                starts_at=bucket_1_ts,
                closes_at=bucket_1_ts + timedelta(minutes=5),
            )
            session_2 = QuizSession(
                guild_id=1,
                channel_id=100,
                question_id=question.id,
                status="closed",
                starts_at=bucket_2_ts,
                closes_at=bucket_2_ts + timedelta(minutes=5),
            )
            session.add_all([session_1, session_2])
            await session.flush()
            session.add_all(
                [
                    QuizAnswer(
                        session_id=session_1.id,
                        guild_id=1,
                        user_id=1,
                        answer_index=0,
                        is_correct=True,
                        answered_at=bucket_1_ts,
                    ),
                    QuizAnswer(
                        session_id=session_2.id,
                        guild_id=1,
                        user_id=2,
                        answer_index=1,
                        is_correct=False,
                        answered_at=bucket_2_ts,
                    ),
                    QuizAnswer(
                        session_id=session_2.id,
                        guild_id=1,
                        user_id=3,
                        answer_index=2,
                        is_correct=False,
                        answered_at=bucket_2_ts,
                    ),
                    QuizAnswer(
                        session_id=session_2.id,
                        guild_id=1,
                        user_id=4,
                        answer_index=3,
                        is_correct=False,
                        answered_at=bucket_2_ts,
                    ),
                ]
            )

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(1, "7d", now=now)
        assert report.totals.quiz_answers == 4
        assert report.totals.quiz_correct == 1
        assert report.quiz_accuracy == RatioValue(1, 4)
        assert report.quiz_accuracy.rate == pytest.approx(0.25)
    finally:
        await database.close()


async def test_anonymous_privacy_and_published_filtering(tmp_path: Path) -> None:
    db_path = tmp_path / "anonymous_privacy.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    inside = now - timedelta(hours=2)

    database = Database(db_url)
    try:
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=1))
            session.add_all(
                [
                    AnonymousQuestion(
                        guild_id=1,
                        user_id=111,
                        channel_id=200,
                        message_id=None,
                        question="unpublished question",
                        created_at=inside,
                    ),
                    AnonymousQuestion(
                        guild_id=1,
                        user_id=112,
                        channel_id=200,
                        message_id=999,
                        question="published question",
                        created_at=inside,
                    ),
                    AnonymousMessage(
                        guild_id=1,
                        user_id=113,
                        channel_id=201,
                        message_id=None,
                        kind="post",
                        content="unpublished message",
                        created_at=inside,
                    ),
                    AnonymousMessage(
                        guild_id=1,
                        user_id=114,
                        channel_id=201,
                        message_id=1001,
                        kind="post",
                        content="published message",
                        created_at=inside,
                    ),
                ]
            )

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(1, "7d", now=now)
        assert report.totals.anonymous_questions == 1
        assert report.totals.anonymous_messages == 1
    finally:
        await database.close()

    repo_path = PROJECT_ROOT / "src" / "marwie_bot" / "features" / "analytics" / "repository.py"
    repo_source = repo_path.read_text(encoding="utf-8")
    tree = ast.parse(repo_source)
    forbidden_attrs = {"user_id", "question", "content"}
    referenced_attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert forbidden_attrs.isdisjoint(referenced_attrs)


async def test_cross_guild_isolation_and_exact_utc_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Asia/Manila")
    db_path = tmp_path / "boundaries.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    manila = timezone(timedelta(hours=8))
    now_manila = datetime(2026, 11, 19, 20, 0, 0, tzinfo=manila)
    now_utc = now_manila.astimezone(UTC)
    start_utc = now_utc - timedelta(days=7)
    before_start = start_utc - timedelta(microseconds=1)
    before_end = now_utc - timedelta(microseconds=1)

    database = Database(db_url)
    try:
        async with database.unit_of_work() as session:
            session.add_all([Guild(guild_id=1), Guild(guild_id=2)])
            question_1 = QuizQuestion(
                guild_id=1,
                category="general",
                prompt="Q1",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_index=0,
            )
            question_2 = QuizQuestion(
                guild_id=2,
                category="general",
                prompt="Q2",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_index=0,
            )
            session.add_all([question_1, question_2])
            await session.flush()
            qz_1 = QuizSession(
                guild_id=1,
                channel_id=10,
                question_id=question_1.id,
                status="closed",
                starts_at=start_utc,
                closes_at=now_utc,
            )
            qz_2 = QuizSession(
                guild_id=2,
                channel_id=20,
                question_id=question_2.id,
                status="closed",
                starts_at=start_utc,
                closes_at=now_utc,
            )
            session.add_all([qz_1, qz_2])
            await session.flush()

            session.add_all(
                [
                    ModerationCase(
                        guild_id=1,
                        action="warn",
                        target_id=1,
                        moderator_id=2,
                        reason="before",
                        created_at=before_start,
                    ),
                    ModerationCase(
                        guild_id=1,
                        action="warn",
                        target_id=2,
                        moderator_id=2,
                        reason="at_start",
                        created_at=start_utc,
                    ),
                    ModerationCase(
                        guild_id=1,
                        action="warn",
                        target_id=3,
                        moderator_id=2,
                        reason="before_end",
                        created_at=before_end,
                    ),
                    ModerationCase(
                        guild_id=1,
                        action="warn",
                        target_id=4,
                        moderator_id=2,
                        reason="at_end",
                        created_at=now_utc,
                    ),
                    ModerationCase(
                        guild_id=2,
                        action="warn",
                        target_id=5,
                        moderator_id=2,
                        reason="guild_2",
                        created_at=start_utc,
                    ),
                    QuizAnswer(
                        session_id=qz_1.id,
                        guild_id=1,
                        user_id=1,
                        answer_index=0,
                        is_correct=True,
                        answered_at=start_utc,
                    ),
                    QuizAnswer(
                        session_id=qz_1.id,
                        guild_id=1,
                        user_id=2,
                        answer_index=1,
                        is_correct=False,
                        answered_at=now_utc,
                    ),
                    QuizAnswer(
                        session_id=qz_2.id,
                        guild_id=2,
                        user_id=3,
                        answer_index=0,
                        is_correct=True,
                        answered_at=start_utc,
                    ),
                    ReputationEvent(
                        guild_id=1,
                        user_id=1,
                        kind="award",
                        points=5,
                        actor_id=2,
                        created_at=before_end,
                    ),
                    ReputationEvent(
                        guild_id=2,
                        user_id=2,
                        kind="award",
                        points=5,
                        actor_id=2,
                        created_at=before_end,
                    ),
                    AnonymousQuestion(
                        guild_id=1,
                        user_id=10,
                        channel_id=30,
                        message_id=300,
                        question="g1",
                        created_at=start_utc,
                    ),
                    AnonymousQuestion(
                        guild_id=2,
                        user_id=11,
                        channel_id=31,
                        message_id=301,
                        question="g2",
                        created_at=start_utc,
                    ),
                    AnonymousMessage(
                        guild_id=1,
                        user_id=12,
                        channel_id=32,
                        message_id=302,
                        kind="post",
                        content="g1",
                        created_at=before_end,
                    ),
                    AnonymousMessage(
                        guild_id=2,
                        user_id=13,
                        channel_id=33,
                        message_id=303,
                        kind="post",
                        content="g2",
                        created_at=before_end,
                    ),
                ]
            )
            # Also insert a 19-char SQLite UTC timestamp exactly at start_utc to verify padding safety
            await session.execute(
                text(
                    """
                    INSERT INTO reputation_events (guild_id, user_id, kind, points, actor_id, created_at)
                    VALUES (:guild_id, :user_id, :kind, :points, :actor_id, :created_at)
                    """
                ),
                {
                    "guild_id": 1,
                    "user_id": 99,
                    "kind": "award",
                    "points": 1,
                    "actor_id": 2,
                    "created_at": start_utc.strftime("%Y-%m-%d %H:%M:%S"),
                },
            )

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        report = await service.range_report(1, "7d", now=now_manila)

        assert report.period_start == start_utc
        assert report.period_end == now_utc
        assert report.totals.moderation_cases == 2
        assert report.totals.quiz_answers == 1
        assert report.totals.quiz_correct == 1
        assert report.totals.reputation_events == 2
        assert report.totals.anonymous_questions == 1
        assert report.totals.anonymous_messages == 1
    finally:
        await database.close()


async def test_dashboard_builds_all_six_ranges_and_matches_weekly(tmp_path: Path) -> None:
    db_path = tmp_path / "dashboard.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    database = Database(db_url)
    try:
        async with database.unit_of_work() as session:
            session.add(Guild(guild_id=1))
            t1 = Ticket(
                guild_id=1,
                channel_id=4001,
                opener_id=10,
                type_key="support",
                status="open",
                created_at=now - timedelta(days=45),
            )
            t2 = Ticket(
                guild_id=1,
                channel_id=4002,
                opener_id=11,
                type_key="support",
                status="closed",
                closed_by=20,
                close_reason="done",
                created_at=now - timedelta(days=3),
                closed_at=now - timedelta(hours=2),
            )
            session.add_all([t1, t2])
            await session.flush()
            session.add_all(
                [
                    TicketEvent(
                        ticket_id=t1.id,
                        guild_id=1,
                        actor_id=10,
                        event="opened",
                        detail="support",
                        created_at=now - timedelta(days=45),
                    ),
                    TicketEvent(
                        ticket_id=t2.id,
                        guild_id=1,
                        actor_id=11,
                        event="opened",
                        detail="support",
                        created_at=now - timedelta(days=3),
                    ),
                    TicketEvent(
                        ticket_id=t2.id,
                        guild_id=1,
                        actor_id=20,
                        event="closed",
                        detail="done",
                        created_at=now - timedelta(hours=2),
                    ),
                    ModerationCase(
                        guild_id=1,
                        action="warn",
                        target_id=1,
                        moderator_id=2,
                        reason="recent",
                        created_at=now - timedelta(hours=2),
                    ),
                    ReputationEvent(
                        guild_id=1,
                        user_id=1,
                        kind="award",
                        points=3,
                        actor_id=2,
                        created_at=now - timedelta(days=10),
                    ),
                ]
            )

        service = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
        dashboard = await service.dashboard(1, now=now)
        weekly = await service.weekly(1, now=now)

        assert dashboard.generated_at == now
        assert dashboard.default_range == "7d"
        assert tuple(dashboard.ranges.keys()) == RANGE_KEYS

        report_7d = dashboard.ranges["7d"]
        assert report_7d.period_start == weekly.period_start
        assert report_7d.period_end == weekly.period_end
        assert report_7d.totals.moderation_cases == weekly.moderation_cases == 1
        assert report_7d.totals.tickets_opened == weekly.tickets_opened == 1
        assert report_7d.totals.tickets_closed == weekly.tickets_closed == 1
        assert report_7d.open_ticket_backlog == 1
        assert report_7d.totals.human_messages is None
        assert report_7d.totals.voice_member_minutes is None
        assert report_7d.coverage["business_events"].status == "complete"
        assert report_7d.coverage["messages"].status == "unavailable"
        assert report_7d.coverage["voice"].status == "unavailable"

        report_all = dashboard.ranges["all"]
        assert report_all.totals.tickets_opened == 2
        assert report_all.totals.reputation_events == 1
    finally:
        await database.close()


class _FakeAnalyticsChannel:
    def __init__(self, channel_id: int, *, error: Exception | None = None) -> None:
        self.id = channel_id
        self.error = error
        self.sent_embeds: list[discord.Embed] = []

    async def send(self, *, embed: discord.Embed) -> None:
        if self.error is not None:
            raise self.error
        self.sent_embeds.append(embed)


class _FakeAnalyticsGuild:
    def __init__(self, guild_id: int, channel: _FakeAnalyticsChannel) -> None:
        self.id = guild_id
        self._channel = channel

    def get_channel(self, channel_id: int) -> _FakeAnalyticsChannel | None:
        return self._channel if self._channel.id == channel_id else None


def _build_analytics_cog(
    database: Database,
    guilds: list[_FakeAnalyticsGuild],
    *,
    enable_background_tasks: bool = False,
    cutover_read_only: bool = False,
) -> tuple[
    AnalyticsCog,
    ResourceService,
    FeatureConfigService,
    SQLAlchemyJobStateRepository,
]:
    bot = SimpleNamespace(
        guilds=guilds,
        wait_until_ready=AsyncMock(),
        settings=SimpleNamespace(
            enable_background_tasks=enable_background_tasks,
            cutover_read_only=cutover_read_only,
        ),
    )
    analytics = AnalyticsService(database, repository=SQLAlchemyAnalyticsRepository(database))
    resources = ResourceService(SQLAlchemyResourceRepository(database))
    features = FeatureConfigService(SQLAlchemyFeatureConfigRepository(database))
    job_state = SQLAlchemyJobStateRepository(database)
    cog = AnalyticsCog(
        cast(Any, bot),
        analytics,
        resources,
        features,
        job_state,
    )
    return cog, resources, features, job_state


async def test_analytics_cog_uses_render_and_job_state_without_mutating_feature_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(AnalyticsCog, "_embed")
    monkeypatch.setattr(analytics_cog_module.discord, "TextChannel", _FakeAnalyticsChannel)

    db_path = tmp_path / "cog_job_state.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    database = Database(db_url)
    try:
        channel = _FakeAnalyticsChannel(9001)
        guild = _FakeAnalyticsGuild(1, channel)
        cog, resources, features, job_state = _build_analytics_cog(database, [guild])

        await resources.set_channel(1, ResourceKey.ANALYTICS, 9001, updated_by=99)
        await features.set_enabled(1, FeatureName.ANALYTICS, True)
        await features.update_config(1, FeatureName.ANALYTICS, {"cadence_days": 7})

        await cog._post_weekly_if_due(cast(discord.Guild, guild), now)

        assert len(channel.sent_embeds) == 1
        sent_embed = channel.sent_embeds[0]
        assert sent_embed.title == "Weekly community operations"
        field_names = {field.name for field in sent_embed.fields}
        assert "Tickets reopened" in field_names
        assert "Open ticket backlog" in field_names

        state = await job_state.get(1, WEEKLY_REPORT_JOB_KEY)
        assert state is not None
        assert state.job_key == "analytics.weekly_report"
        assert state.last_run_at == now
        assert state.last_success_at == now
        assert state.next_run_at == now + timedelta(days=7)
        assert state.status == "ok"
        assert state.last_error is None

        feature_record = await features.get(1, FeatureName.ANALYTICS)
        assert feature_record.config == {"cadence_days": 7}
        assert "last_reported_at" not in feature_record.config
    finally:
        await database.close()


async def test_analytics_cog_legacy_last_reported_at_upgrade_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(analytics_cog_module.discord, "TextChannel", _FakeAnalyticsChannel)

    db_path = tmp_path / "cog_legacy_fallback.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    two_days_ago = (now - timedelta(days=2)).isoformat()
    eight_days_ago = (now - timedelta(days=8)).isoformat()

    database = Database(db_url)
    try:
        channel_recent = _FakeAnalyticsChannel(9101)
        guild_recent = _FakeAnalyticsGuild(1, channel_recent)
        channel_stale = _FakeAnalyticsChannel(9201)
        guild_stale = _FakeAnalyticsGuild(2, channel_stale)
        cog, resources, features, job_state = _build_analytics_cog(
            database, [guild_recent, guild_stale]
        )

        await resources.set_channel(1, ResourceKey.ANALYTICS, 9101, updated_by=99)
        await features.set_enabled(1, FeatureName.ANALYTICS, True)
        await features.update_config(1, FeatureName.ANALYTICS, {"last_reported_at": two_days_ago})

        await cog._post_weekly_if_due(cast(discord.Guild, guild_recent), now)
        assert channel_recent.sent_embeds == []
        assert await job_state.get(1, WEEKLY_REPORT_JOB_KEY) is None

        await resources.set_channel(2, ResourceKey.ANALYTICS, 9201, updated_by=99)
        await features.set_enabled(2, FeatureName.ANALYTICS, True)
        await features.update_config(2, FeatureName.ANALYTICS, {"last_reported_at": eight_days_ago})

        await cog._post_weekly_if_due(cast(discord.Guild, guild_stale), now)
        assert len(channel_stale.sent_embeds) == 1

        state = await job_state.get(2, WEEKLY_REPORT_JOB_KEY)
        assert state is not None
        assert state.status == "ok"
        assert state.last_success_at == now

        stale_feature = await features.get(2, FeatureName.ANALYTICS)
        assert stale_feature.config == {"last_reported_at": eight_days_ago}
    finally:
        await database.close()


async def test_analytics_cog_weekly_cycle_isolates_failures_per_guild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(analytics_cog_module.discord, "TextChannel", _FakeAnalyticsChannel)

    db_path = tmp_path / "cog_fault_isolation.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    database = Database(db_url)
    try:
        failing_channel = _FakeAnalyticsChannel(9301, error=RuntimeError("discord send failed"))
        healthy_channel = _FakeAnalyticsChannel(9401)
        guild_1 = _FakeAnalyticsGuild(1, failing_channel)
        guild_2 = _FakeAnalyticsGuild(2, healthy_channel)
        cog, resources, features, job_state = _build_analytics_cog(database, [guild_1, guild_2])

        await resources.set_channel(1, ResourceKey.ANALYTICS, 9301, updated_by=99)
        await features.set_enabled(1, FeatureName.ANALYTICS, True)
        await resources.set_channel(2, ResourceKey.ANALYTICS, 9401, updated_by=99)
        await features.set_enabled(2, FeatureName.ANALYTICS, True)

        await cog._run_weekly_cycle(now)

        assert failing_channel.sent_embeds == []
        assert len(healthy_channel.sent_embeds) == 1

        state_1 = await job_state.get(1, WEEKLY_REPORT_JOB_KEY)
        assert state_1 is not None
        assert state_1.status == "error"
        assert state_1.last_run_at == now
        assert state_1.last_success_at is None
        assert state_1.last_error is not None
        assert "RuntimeError: discord send failed" in state_1.last_error

        state_2 = await job_state.get(2, WEEKLY_REPORT_JOB_KEY)
        assert state_2 is not None
        assert state_2.status == "ok"
        assert state_2.last_success_at == now
        assert state_2.last_error is None
    finally:
        await database.close()


async def test_analytics_cog_honors_cutover_read_only_and_renders_slash_command(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cog_cutover_and_slash.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)

    database = Database(db_url)
    try:
        cog_readonly, *_ = _build_analytics_cog(
            database, [], enable_background_tasks=True, cutover_read_only=True
        )
        assert not cog_readonly.automation_loop.is_running()

        cog_disabled, *_ = _build_analytics_cog(
            database, [], enable_background_tasks=False, cutover_read_only=False
        )
        assert not cog_disabled.automation_loop.is_running()

        cog, _resources, _features, _job_state = _build_analytics_cog(
            database, [], enable_background_tasks=True, cutover_read_only=False
        )
        try:
            assert cog.automation_loop.is_running()
        finally:
            await cog.cog_unload()

        defer = AsyncMock()
        sent_message = SimpleNamespace(id=555)
        followup_send = AsyncMock(return_value=sent_message)
        interaction = SimpleNamespace(
            guild_id=1,
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(is_done=lambda: False, defer=defer),
            followup=SimpleNamespace(send=followup_send),
        )
        await cast(Any, cog.analytics_command).callback(cog, cast(Any, interaction))
        defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        followup_send.assert_awaited_once()
        kwargs = followup_send.call_args.kwargs
        assert kwargs["ephemeral"] is True
        assert kwargs["wait"] is True
        assert isinstance(kwargs["embed"], discord.Embed)
        assert kwargs["embed"].title == "Analytics overview (7d)"
        assert kwargs["view"].message is sent_message
    finally:
        await database.close()
