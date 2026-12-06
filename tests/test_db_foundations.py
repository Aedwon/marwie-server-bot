from __future__ import annotations

import asyncio
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, bindparam, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError, OperationalError

from marwie_bot.db.helpers import ensure_guild
from marwie_bot.db.job_state import JobStateRecord, SQLAlchemyJobStateRepository
from marwie_bot.db.migrations import PROJECT_ROOT, upgrade_database
from marwie_bot.db.models import FeatureFlag, Guild, GuildResource, ModerationCase
from marwie_bot.db.session import Database, normalize_database_url
from marwie_bot.db.types import UTCDateTime, ensure_utc, format_rfc3339_utc, utc_now
from marwie_bot.features.analytics.service import AnalyticsService
from marwie_bot.features.control_plane.models import ControlGuildSnapshot, ControlSession
from marwie_bot.features.control_plane.repository import SQLAlchemyControlRepository

SQLITE_UTC_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$")

_PROBE_METADATA = MetaData()
_UTC_PROBE_TABLE = Table(
    "_test_utc_type_probe",
    _PROBE_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("recorded_at", UTCDateTime(), nullable=False),
    Column("label", String(32), nullable=False),
)


def test_utc_helpers_normalize_and_format() -> None:
    now = utc_now()
    assert now.tzinfo is UTC

    naive = datetime(2026, 11, 19, 10, 15, 30, 123456)  # noqa: DTZ001
    assert ensure_utc(naive) == datetime(2026, 11, 19, 10, 15, 30, 123456, tzinfo=UTC)

    manila = timezone(timedelta(hours=8))
    aware_manila = datetime(2026, 11, 19, 18, 15, 30, 654321, tzinfo=manila)
    converted = ensure_utc(aware_manila)
    assert converted == datetime(2026, 11, 19, 10, 15, 30, 654321, tzinfo=UTC)
    assert converted.tzinfo is UTC
    assert format_rfc3339_utc(aware_manila) == "2026-11-19T10:15:30.654321Z"


def test_utc_datetime_dialect_impl_and_processors() -> None:
    col_type = UTCDateTime()
    sqlite_dialect = sqlite.dialect()
    pg_dialect = postgresql.dialect()

    assert isinstance(col_type.load_dialect_impl(sqlite_dialect), String)
    assert isinstance(col_type.load_dialect_impl(pg_dialect), DateTime)

    manila = timezone(timedelta(hours=8))
    instant = datetime(2026, 11, 19, 18, 0, 5, 42, tzinfo=manila)

    assert col_type.process_bind_param(None, sqlite_dialect) is None
    assert col_type.process_bind_param(instant, sqlite_dialect) == "2026-11-19 10:00:05.000042"
    pg_bound = col_type.process_bind_param(instant, pg_dialect)
    assert isinstance(pg_bound, datetime)
    assert pg_bound == datetime(2026, 11, 19, 10, 0, 5, 42, tzinfo=UTC)

    assert col_type.process_result_value(None, sqlite_dialect) is None
    assert col_type.process_result_value("2026-11-19 10:00:05", sqlite_dialect) == datetime(
        2026, 11, 19, 10, 0, 5, 0, tzinfo=UTC
    )
    assert col_type.process_result_value("2026-11-19 10:00:05.000042", sqlite_dialect) == datetime(
        2026, 11, 19, 10, 0, 5, 42, tzinfo=UTC
    )
    assert col_type.process_result_value("2026-11-19T10:00:05.000042Z", sqlite_dialect) == datetime(
        2026, 11, 19, 10, 0, 5, 42, tzinfo=UTC
    )
    assert col_type.process_result_value(
        datetime(2026, 11, 19, 18, 0, 5, 42, tzinfo=manila), pg_dialect
    ) == datetime(2026, 11, 19, 10, 0, 5, 42, tzinfo=UTC)


async def test_utc_datetime_sqlite_storage_and_same_second_bounds(tmp_path: Path) -> None:
    db_path = tmp_path / "utc_probe.db"
    database = Database(f"sqlite:///{db_path}")
    try:
        async with database.engine.begin() as conn:
            await conn.run_sync(_PROBE_METADATA.create_all)

        exact_second = datetime(2026, 11, 19, 12, 0, 0, 0, tzinfo=UTC)
        with_micro = datetime(2026, 11, 19, 12, 0, 0, 250000, tzinfo=UTC)
        next_second = datetime(2026, 11, 19, 12, 0, 1, 0, tzinfo=UTC)

        async with database.unit_of_work() as session:
            await session.execute(
                _UTC_PROBE_TABLE.insert(),
                [
                    {"recorded_at": exact_second, "label": "exact"},
                    {"recorded_at": with_micro, "label": "micro"},
                    {"recorded_at": next_second, "label": "next"},
                ],
            )

        with sqlite3.connect(db_path) as raw_conn:
            raw_values = raw_conn.execute(
                "SELECT label, recorded_at FROM _test_utc_type_probe ORDER BY id"
            ).fetchall()

        assert raw_values == [
            ("exact", "2026-11-19 12:00:00.000000"),
            ("micro", "2026-11-19 12:00:00.250000"),
            ("next", "2026-11-19 12:00:01.000000"),
        ]
        for _, raw_ts in raw_values:
            assert SQLITE_UTC_TIMESTAMP_RE.match(raw_ts)

        async with database.read_session() as session:
            in_window = (
                await session.execute(
                    select(_UTC_PROBE_TABLE.c.label, _UTC_PROBE_TABLE.c.recorded_at)
                    .where(_UTC_PROBE_TABLE.c.recorded_at >= exact_second)
                    .where(_UTC_PROBE_TABLE.c.recorded_at < next_second)
                    .order_by(_UTC_PROBE_TABLE.c.id)
                )
            ).all()

            dt_bound_window: list[str] = list(
                (
                    await session.execute(
                        select(_UTC_PROBE_TABLE.c.label)
                        .where(
                            _UTC_PROBE_TABLE.c.recorded_at
                            >= bindparam("start_bound", exact_second, type_=DateTime(timezone=True))
                        )
                        .where(
                            _UTC_PROBE_TABLE.c.recorded_at
                            < bindparam("end_bound", next_second, type_=DateTime(timezone=True))
                        )
                        .order_by(_UTC_PROBE_TABLE.c.id)
                    )
                )
                .scalars()
                .all()
            )

        assert [row.label for row in in_window] == ["exact", "micro"]
        assert dt_bound_window == ["exact", "micro"]
        assert in_window[0].recorded_at == exact_second
        assert in_window[1].recorded_at == with_micro
        assert all(row.recorded_at.tzinfo is UTC for row in in_window)
    finally:
        await database.close()


async def test_control_shared_tables_current_timestamp_compatibility(tmp_path: Path) -> None:
    db_path = tmp_path / "control_ts.db"
    await upgrade_database(f"sqlite:///{db_path}")
    database = Database(f"sqlite:///{db_path}")
    repo = SQLAlchemyControlRepository(database)
    try:
        snapshot = await repo.upsert_snapshot(12345, {"guild": {"name": "Test"}}, "v1")
        assert snapshot.updated_at.tzinfo is UTC
        assert snapshot.updated_at.microsecond == 0

        async with database.unit_of_work() as session:
            sqlite_now_str = str(
                (await session.execute(text("SELECT CURRENT_TIMESTAMP"))).scalar_one()
            )
            sqlite_now = datetime.strptime(sqlite_now_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)

            # Pin snapshot updated_at to exact CURRENT_TIMESTAMP second to test write-gate boundary.
            model = await session.get(ControlGuildSnapshot, 12345)
            assert model is not None
            model.updated_at = sqlite_now

            session.add(
                ControlSession(
                    session_hash="s" * 64,
                    csrf_hash="c" * 64,
                    user_id=999,
                    username="tester",
                    avatar_url=None,
                    guilds_json=[],
                    expires_at=sqlite_now + timedelta(hours=8),
                )
            )
            session.add(
                ControlSession(
                    session_hash="e" * 64,
                    csrf_hash="d" * 64,
                    user_id=999,
                    username="expired",
                    avatar_url=None,
                    guilds_json=[],
                    expires_at=sqlite_now,
                )
            )

        with sqlite3.connect(db_path) as raw_conn:
            snap_row = raw_conn.execute(
                "SELECT updated_at, updated_at <= ? FROM control_guild_snapshots WHERE guild_id = 12345",
                (sqlite_now_str,),
            ).fetchone()
            assert snap_row is not None
            assert SQLITE_UTC_TIMESTAMP_RE.match(snap_row[0])
            assert snap_row[0] == sqlite_now_str
            assert snap_row[1] == 1

            active_ok = raw_conn.execute(
                "SELECT expires_at, expires_at > ? FROM control_sessions WHERE session_hash = ?",
                (sqlite_now_str, "s" * 64),
            ).fetchone()
            assert active_ok is not None
            assert SQLITE_UTC_TIMESTAMP_RE.match(active_ok[0])
            assert active_ok[1] == 1

            expired_ok = raw_conn.execute(
                "SELECT expires_at > ?, expires_at <= ? FROM control_sessions WHERE session_hash = ?",
                (sqlite_now_str, sqlite_now_str, "e" * 64),
            ).fetchone()
            assert expired_ok == (0, 1)

        loaded_snapshot = await repo.get_snapshot(12345)
        assert loaded_snapshot is not None
        assert loaded_snapshot.updated_at == sqlite_now
        assert loaded_snapshot.updated_at.tzinfo is UTC
    finally:
        await database.close()


async def test_sqlite_pragmas_foreign_keys_and_read_only_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "pragmas.db"
    await upgrade_database(f"sqlite:///{db_path}")

    writable = Database(f"sqlite:///{db_path}")
    try:
        async with writable.read_session() as session:
            fk: int = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
            busy: int = (await session.execute(text("PRAGMA busy_timeout"))).scalar_one()
            journal: str = (await session.execute(text("PRAGMA journal_mode"))).scalar_one()
            sync_mode: int = (await session.execute(text("PRAGMA synchronous"))).scalar_one()

        assert fk == 1
        assert busy == 5000
        assert str(journal).lower() == "wal"
        assert sync_mode == 1

        with pytest.raises(IntegrityError):
            async with writable.unit_of_work() as session:
                session.add(
                    ModerationCase(
                        guild_id=777777,
                        action="warn",
                        target_id=10,
                        moderator_id=20,
                        reason="missing guild fk",
                    )
                )

        async with writable.unit_of_work() as session:
            await ensure_guild(session, 777777)
            session.add(
                ModerationCase(
                    guild_id=777777,
                    action="warn",
                    target_id=10,
                    moderator_id=20,
                    reason="valid guild fk",
                )
            )
    finally:
        await writable.close()

    read_only_db = Database(f"sqlite:///{db_path}", read_only=True)
    try:
        async with read_only_db.read_session() as session:
            query_only: int = (await session.execute(text("PRAGMA query_only"))).scalar_one()
            fk = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
            busy = (await session.execute(text("PRAGMA busy_timeout"))).scalar_one()
            cases = (await session.execute(select(ModerationCase))).scalars().all()

        assert query_only == 1
        assert fk == 1
        assert busy == 5000
        assert len(cases) == 1

        with pytest.raises(OperationalError):
            async with read_only_db.unit_of_work() as session:
                await ensure_guild(session, 888888)
    finally:
        await read_only_db.close()


async def test_unit_of_work_atomicity_savepoints_and_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "uow.db"
    await upgrade_database(f"sqlite:///{db_path}")
    database = Database(f"sqlite:///{db_path}")
    try:
        # 1. Atomic multi-table commit + caught savepoint rollback.
        async with database.unit_of_work() as session:
            assert not hasattr(database, "_ambient_session")
            await ensure_guild(session, 1001)
            session.add(
                FeatureFlag(
                    guild_id=1001,
                    feature="moderation",
                    enabled=True,
                    config_json={"ok": True},
                )
            )

            async def _abort_inner_savepoint() -> None:
                async with session.begin_nested():
                    session.add(
                        GuildResource(
                            guild_id=1001,
                            key="moderation_log",
                            resource_type="channel",
                            discord_id=501,
                            updated_by=1,
                        )
                    )
                    raise RuntimeError("inner savepoint abort")

            with pytest.raises(RuntimeError, match="inner savepoint abort"):
                await _abort_inner_savepoint()

            session.add(
                GuildResource(
                    guild_id=1001,
                    key="bot_log",
                    resource_type="channel",
                    discord_id=502,
                    updated_by=1,
                )
            )

        async with database.read_session() as session:
            assert not hasattr(database, "_ambient_session")
            flags = (await session.execute(select(FeatureFlag))).scalars().all()
            resources = (await session.execute(select(GuildResource))).scalars().all()
        assert len(flags) == 1
        assert [res.key for res in resources] == ["bot_log"]

        # 2. Uncaught exception inside nested savepoint rolls back entire unit_of_work cleanly.
        async def _abort_outer_uow() -> None:
            async with database.unit_of_work() as session:
                await ensure_guild(session, 2002)
                async with session.begin_nested():
                    session.add(
                        FeatureFlag(
                            guild_id=2002,
                            feature="tickets",
                            enabled=True,
                            config_json={},
                        )
                    )
                    raise RuntimeError("outer abort")

        with pytest.raises(RuntimeError, match="outer abort"):
            await _abort_outer_uow()

        async with database.read_session() as session:
            guild_2002 = await session.get(Guild, 2002)
            flags_2002 = (
                (await session.execute(select(FeatureFlag).where(FeatureFlag.guild_id == 2002)))
                .scalars()
                .all()
            )
        assert guild_2002 is None
        assert flags_2002 == []

        # 3. Concurrent read_session and unit_of_work tasks do not share AsyncSession instances.
        seen_sessions: list[int] = []

        async def _reader() -> None:
            async with database.read_session() as session:
                seen_sessions.append(id(session))
                await session.execute(select(Guild))
                await asyncio.sleep(0.01)

        async def _writer(guild_id: int) -> None:
            async with database.unit_of_work() as session:
                seen_sessions.append(id(session))
                await ensure_guild(session, guild_id)

        await asyncio.gather(_reader(), _reader(), _writer(3003))
        assert len(seen_sessions) == 3
        assert len(set(seen_sessions)) == 3
    finally:
        await database.close()


async def test_ensure_guild_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "ensure_guild.db"
    await upgrade_database(f"sqlite:///{db_path}")
    database = Database(f"sqlite:///{db_path}")
    try:
        async with database.unit_of_work() as session:
            await ensure_guild(session, 4242)
            await ensure_guild(session, 4242)

        async with database.unit_of_work() as session:
            await ensure_guild(session, 4242)

        async with database.read_session() as session:
            guilds = (
                (await session.execute(select(Guild).where(Guild.guild_id == 4242))).scalars().all()
            )
        assert len(guilds) == 1
    finally:
        await database.close()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="TEST_POSTGRES_URL is not configured",
)
async def test_postgres_parity_utc_ensure_guild_and_rollback() -> None:
    pg_url = os.environ["TEST_POSTGRES_URL"]
    await upgrade_database(pg_url)
    database = Database(pg_url)
    test_guild_id = 9_999_888_777
    try:
        async with database.unit_of_work() as session:
            await ensure_guild(session, test_guild_id)
            await ensure_guild(session, test_guild_id)

        async def _abort_pg_uow() -> None:
            async with database.unit_of_work() as session:
                session.add(
                    FeatureFlag(
                        guild_id=test_guild_id,
                        feature="pg_probe",
                        enabled=True,
                        config_json={},
                    )
                )
                raise RuntimeError("pg rollback")

        with pytest.raises(RuntimeError, match="pg rollback"):
            await _abort_pg_uow()

        async with database.read_session() as session:
            flag = (
                await session.execute(
                    select(FeatureFlag).where(
                        FeatureFlag.guild_id == test_guild_id,
                        FeatureFlag.feature == "pg_probe",
                    )
                )
            ).scalar_one_or_none()
            guild = await session.get(Guild, test_guild_id)

        assert flag is None
        assert guild is not None
        assert guild.created_at.tzinfo is UTC
    finally:
        await database.close()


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


_EXPECTED_COMPOSITE_INDEXES = {
    "ix_quiz_answers_guild_answered_at",
    "ix_tickets_guild_created_at",
    "ix_tickets_guild_closed_at",
    "ix_ticket_events_guild_event_created_at",
    "ix_reputation_events_guild_user_kind_created_at",
    "ix_moderation_cases_guild_created_at",
    "ix_moderation_cases_guild_target_created_at",
    "ix_control_actions_status_created_id",
}


def _seed_legacy_0007_db(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        # Legacy orphan guild_ids (not yet in guilds) in FK-constrained and guild-scoped tables.
        conn.execute(
            """
            INSERT INTO moderation_cases
                (guild_id, action, target_id, moderator_id, reason, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                91001,
                "timeout",
                5001,
                6001,
                "legacy warn",
                "2026-08-28 12:00:00.123456",
                "2026-08-28 12:00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO feature_flags (guild_id, feature, enabled, config_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (91002, "reputation", 1, "{}", "2026-08-28 12:00:00"),
        )
        conn.execute(
            """
            INSERT INTO tickets
                (guild_id, channel_id, opener_id, type_key, status, created_at, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                91003,
                7001,
                8001,
                "support",
                "closed",
                "2026-08-28 12:00:00",
                "2026-08-28 12:00:00.123456",
            ),
        )
        ticket_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO ticket_events (ticket_id, guild_id, actor_id, event, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ticket_id, 91003, 8001, "opened", None, "2026-08-28 12:00:00"),
        )
        conn.execute(
            """
            INSERT INTO reputation_events (guild_id, user_id, kind, points, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (91004, 8002, "community_message", 5, "2026-08-28 12:00:00"),
        )
        conn.execute(
            """
            INSERT INTO quiz_questions
                (guild_id, category, prompt, option_a, option_b, option_c, option_d, correct_index, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (91004, "python", "Q?", "A", "B", "C", "D", 0, 1),
        )
        question_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO quiz_sessions
                (guild_id, channel_id, message_id, question_id, status, starts_at, closes_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                91004,
                7002,
                7003,
                question_id,
                "closed",
                "2026-08-28 12:00:00",
                "2026-08-28 13:00:00",
            ),
        )
        session_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """
            INSERT INTO quiz_answers
                (session_id, guild_id, user_id, answer_index, is_correct, answered_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, 91004, 8002, 0, 1, "2026-08-28 12:00:00"),
        )
        # Control shared tables with 19-char UTC timestamps that must remain untouched.
        conn.execute(
            """
            INSERT INTO control_guild_snapshots (guild_id, snapshot_json, worker_version, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (91001, '{"guild":{"name":"Legacy"}}', "v0", "2026-08-28 12:00:00"),
        )
        conn.execute(
            """
            INSERT INTO control_sessions
                (session_hash, csrf_hash, user_id, username, avatar_url, guilds_json, created_at, last_seen_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a" * 64,
                "b" * 64,
                111,
                "legacy-admin",
                None,
                "[]",
                "2026-08-28 12:00:00",
                "2026-08-28 12:00:00",
                "2099-08-28 12:00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO control_actions
                (id, guild_id, actor_id, action_type, payload_json, idempotency_key, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "act1",
                91001,
                111,
                "toggle_feature",
                "{}",
                "idem-1",
                "queued",
                "2026-08-28 12:00:00",
            ),
        )
        conn.commit()


async def test_migration_0008_backfills_guilds_indexes_and_normalizes_bot_timestamps(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_0007.db"
    db_url = f"sqlite:///{db_path}"

    await _run_alembic(db_url, "upgrade", "20260909_0007")
    _seed_legacy_0007_db(db_path)

    await _run_alembic(db_url, "upgrade", "head")

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        guild_ids = {int(row[0]) for row in conn.execute("SELECT guild_id FROM guilds").fetchall()}
        assert {91001, 91002, 91003, 91004}.issubset(guild_ids)

        index_names = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert index_names >= _EXPECTED_COMPOSITE_INDEXES

        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "guild_job_state" in tables

        mod_row = conn.execute(
            "SELECT created_at, expires_at FROM moderation_cases WHERE guild_id = 91001"
        ).fetchone()
        assert mod_row == ("2026-08-28 12:00:00.000000", "2026-08-28 12:00:00.123456")

        flag_updated = conn.execute(
            "SELECT updated_at FROM feature_flags WHERE guild_id = 91002"
        ).fetchone()
        assert flag_updated == ("2026-08-28 12:00:00.000000",)

        ticket_row = conn.execute(
            "SELECT created_at, closed_at FROM tickets WHERE guild_id = 91003"
        ).fetchone()
        assert ticket_row == ("2026-08-28 12:00:00.000000", "2026-08-28 12:00:00.123456")

        event_created = conn.execute(
            "SELECT created_at FROM ticket_events WHERE guild_id = 91003 AND event = 'opened'"
        ).fetchone()
        assert event_created == ("2026-08-28 12:00:00.000000",)

        rep_created = conn.execute(
            "SELECT created_at FROM reputation_events WHERE guild_id = 91004"
        ).fetchone()
        assert rep_created == ("2026-08-28 12:00:00.000000",)

        quiz_answered = conn.execute(
            "SELECT answered_at FROM quiz_answers WHERE guild_id = 91004"
        ).fetchone()
        assert quiz_answered == ("2026-08-28 12:00:00.000000",)

        # Control shared tables MUST keep 19-char precision untouched.
        snap_updated = conn.execute(
            "SELECT updated_at FROM control_guild_snapshots WHERE guild_id = 91001"
        ).fetchone()
        assert snap_updated == ("2026-08-28 12:00:00",)

        sess_row = conn.execute(
            "SELECT created_at, last_seen_at, expires_at FROM control_sessions WHERE session_hash = ?",
            ("a" * 64,),
        ).fetchone()
        assert sess_row == ("2026-08-28 12:00:00", "2026-08-28 12:00:00", "2099-08-28 12:00:00")

        action_created = conn.execute(
            "SELECT created_at FROM control_actions WHERE id = 'act1'"
        ).fetchone()
        assert action_created == ("2026-08-28 12:00:00",)

        # Node SQLite CURRENT_TIMESTAMP comparisons pass.
        assert conn.execute(
            "SELECT updated_at <= CURRENT_TIMESTAMP FROM control_guild_snapshots WHERE guild_id = 91001"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT expires_at > CURRENT_TIMESTAMP FROM control_sessions WHERE session_hash = ?",
            ("a" * 64,),
        ).fetchone() == (1,)

    # Same-second >= queries match migrated legacy rows via UTCDateTime / DateTime bounds.
    database = Database(db_url)
    try:
        async with database.read_session() as session:
            start_bound = datetime(2026, 8, 28, 12, 0, 0, tzinfo=UTC)
            end_bound = datetime(2026, 8, 28, 12, 0, 1, tzinfo=UTC)
            matched = (
                (
                    await session.execute(
                        select(ModerationCase.id)
                        .where(ModerationCase.guild_id == 91001)
                        .where(
                            ModerationCase.created_at
                            >= bindparam("start_bound", start_bound, type_=DateTime(timezone=True))
                        )
                        .where(
                            ModerationCase.created_at
                            < bindparam("end_bound", end_bound, type_=DateTime(timezone=True))
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(matched) == 1
    finally:
        await database.close()

    # Downgrade to 20260909_0007 and re-upgrade to head cleanly.
    await _run_alembic(db_url, "downgrade", "20260909_0007")
    with sqlite3.connect(db_path) as conn:
        index_names_after_down = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert _EXPECTED_COMPOSITE_INDEXES.isdisjoint(index_names_after_down)
        tables_after_down = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "guild_job_state" not in tables_after_down

    await _run_alembic(db_url, "upgrade", "head")
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        index_names_reup = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert index_names_reup >= _EXPECTED_COMPOSITE_INDEXES
        mod_created_reup = conn.execute(
            "SELECT created_at FROM moderation_cases WHERE guild_id = 91001"
        ).fetchone()
        assert mod_created_reup == ("2026-08-28 12:00:00.000000",)


async def test_migration_0008_consistent_backup_rehearsal(tmp_path: Path) -> None:
    source_db = tmp_path / "source_0007.db"
    backup_db = tmp_path / "backup_rehearsal.db"

    await _run_alembic(f"sqlite:///{source_db}", "upgrade", "20260909_0007")
    _seed_legacy_0007_db(source_db)

    with sqlite3.connect(source_db) as src_conn, sqlite3.connect(backup_db) as dst_conn:
        src_conn.backup(dst_conn)

    await _run_alembic(f"sqlite:///{backup_db}", "upgrade", "head")

    with sqlite3.connect(backup_db) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        assert integrity == ("ok",)


async def test_job_state_repository_standalone_and_unit_of_work_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "job_state.db"
    await upgrade_database(f"sqlite:///{db_path}")
    database = Database(f"sqlite:///{db_path}")
    repo = SQLAlchemyJobStateRepository(database)
    try:
        assert await repo.get(55501, "weekly_analytics") is None

        t1 = datetime(2026, 11, 19, 10, 0, 0, tzinfo=UTC)
        t2 = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)
        created = await repo.upsert(
            55501,
            "weekly_analytics",
            last_run_at=t1,
            last_success_at=t1,
            next_run_at=t2,
            cursor={"last_bucket": "2026-11-19T09:00:00Z"},
            status="ok",
            last_error=None,
        )
        assert isinstance(created, JobStateRecord)
        assert created.guild_id == 55501
        assert created.job_key == "weekly_analytics"
        assert created.last_run_at == t1
        assert created.last_success_at == t1
        assert created.next_run_at == t2
        assert created.cursor == {"last_bucket": "2026-11-19T09:00:00Z"}
        assert created.status == "ok"
        assert created.last_error is None
        assert created.updated_at.tzinfo is UTC

        loaded = await repo.get(55501, "weekly_analytics")
        assert loaded == created

        # Partial update on failure preserves last_success_at and cursor while updating error/status.
        t_fail = datetime(2026, 11, 19, 11, 0, 0, tzinfo=UTC)
        failed = await repo.upsert(
            55501,
            "weekly_analytics",
            last_run_at=t_fail,
            status="failed",
            last_error="discord 503",
        )
        assert failed.last_run_at == t_fail
        assert failed.last_success_at == t1
        assert failed.next_run_at == t2
        assert failed.cursor == {"last_bucket": "2026-11-19T09:00:00Z"}
        assert failed.status == "failed"
        assert failed.last_error == "discord 503"

        # Inside unit_of_work: committed update persists, rolled-back update is discarded.
        t3 = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
        async with database.unit_of_work() as session:
            in_tx = await repo.upsert(
                55501,
                "weekly_analytics",
                last_run_at=t3,
                last_success_at=t3,
                status="ok",
                last_error=None,
                session=session,
            )
            assert in_tx.status == "ok"
            fetched_in_tx = await repo.get(55501, "weekly_analytics", session=session)
            assert fetched_in_tx == in_tx

        after_commit = await repo.get(55501, "weekly_analytics")
        assert after_commit is not None
        assert after_commit.last_run_at == t3
        assert after_commit.status == "ok"
        assert after_commit.last_error is None

        async def _aborted_uow() -> None:
            async with database.unit_of_work() as session:
                await repo.upsert(
                    55501,
                    "weekly_analytics",
                    status="failed",
                    last_error="should rollback",
                    cursor={"corrupted": True},
                    session=session,
                )
                await repo.upsert(
                    55502,
                    "quiz_scheduler",
                    status="ok",
                    session=session,
                )
                raise RuntimeError("abort job state uow")

        with pytest.raises(RuntimeError, match="abort job state uow"):
            await _aborted_uow()

        after_abort = await repo.get(55501, "weekly_analytics")
        assert after_abort == after_commit
        assert await repo.get(55502, "quiz_scheduler") is None
    finally:
        await database.close()


def _legacy_sqlite_timestamp(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(sep=" ")


def _seed_stage6_quizzes(conn: sqlite3.Connection, fixed_now: datetime) -> None:
    conn.executemany(
        """
        INSERT INTO quiz_questions
            (id, guild_id, category, prompt, option_a, option_b, option_c, option_d, correct_index, active)
        VALUES (?, ?, 'python', 'Which is a tuple?', '(1,)', '[1]', '{1}', '1', 0, 1)
        """,
        [(11, 101), (12, 102)],
    )
    recent = fixed_now - timedelta(hours=4)
    older = fixed_now - timedelta(days=5)
    second_guild = fixed_now - timedelta(days=20)
    conn.executemany(
        """
        INSERT INTO quiz_sessions
            (id, guild_id, channel_id, question_id, status, starts_at, closes_at, closed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                21,
                101,
                501,
                11,
                "closed",
                _legacy_sqlite_timestamp(older),
                _legacy_sqlite_timestamp(older + timedelta(minutes=10)),
                None,
            ),
            (
                22,
                101,
                501,
                11,
                "open",
                _legacy_sqlite_timestamp(recent),
                _legacy_sqlite_timestamp(fixed_now + timedelta(hours=1)),
                None,
            ),
            (
                23,
                102,
                502,
                12,
                "closed",
                _legacy_sqlite_timestamp(second_guild),
                _legacy_sqlite_timestamp(second_guild + timedelta(minutes=10)),
                _legacy_sqlite_timestamp(second_guild + timedelta(minutes=11, microseconds=123456)),
            ),
        ],
    )
    conn.executemany(
        """
        INSERT INTO quiz_answers
            (id, session_id, guild_id, user_id, answer_index, is_correct, answered_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (31, 21, 101, 801, 0, 1, _legacy_sqlite_timestamp(older + timedelta(minutes=1))),
            (32, 22, 101, 801, 0, 1, _legacy_sqlite_timestamp(recent + timedelta(minutes=1))),
            (33, 22, 101, 802, 1, 0, _legacy_sqlite_timestamp(recent + timedelta(minutes=2))),
            (34, 23, 102, 801, 2, 0, _legacy_sqlite_timestamp(second_guild + timedelta(minutes=1))),
        ],
    )


def _assert_stage6_revision(conn: sqlite3.Connection, revision: str) -> None:
    conn.execute("PRAGMA foreign_keys = ON")
    assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(revision,)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == [], revision


async def test_stage6_downgrade_reupgrade_preserves_quiz_answers(tmp_path: Path) -> None:
    db_path = tmp_path / "stage6_roundtrip.db"
    url = f"sqlite:///{db_path}"
    await _run_alembic(url, "upgrade", "20260909_0007")
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("INSERT INTO guilds (guild_id) VALUES (101), (102)")
        _seed_stage6_quizzes(conn, datetime(2026, 11, 19, 12, tzinfo=UTC))
        answers_query = """
            SELECT id, session_id, guild_id, user_id, answer_index, is_correct, answered_at
            FROM quiz_answers ORDER BY id
        """
        original = conn.execute(answers_query).fetchall()
        assert [row[0] for row in original] == [31, 32, 33, 34]

    normalized = [(*row[:-1], f"{row[-1]}.000000") for row in original]
    for action, target, revision in (
        ("upgrade", "head", "20261206_0012"),
        ("downgrade", "20261119_0011", "20261119_0011"),
        ("downgrade", "20261119_0010", "20261119_0010"),
        ("downgrade", "20261119_0009", "20261119_0009"),
        ("downgrade", "20261119_0008", "20261119_0008"),
        ("downgrade", "20260909_0007", "20260909_0007"),
        ("upgrade", "head", "20261206_0012"),
    ):
        await _run_alembic(url, action, target)
        with closing(sqlite3.connect(db_path)) as conn:
            _assert_stage6_revision(conn, revision)
            assert conn.execute(answers_query).fetchall() == normalized, (action, revision)


async def test_stage6_multi_guild_upgrade_and_analytics_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "stage6_upgrade.db"
    url = f"sqlite:///{db_path}"
    fixed_now = datetime(2026, 11, 19, 12, tzinfo=UTC)
    await _run_alembic(url, "upgrade", "20260909_0007")

    recent = _legacy_sqlite_timestamp(fixed_now - timedelta(hours=2))
    closed = recent + ".123456"
    three_days = _legacy_sqlite_timestamp(fixed_now - timedelta(days=2))
    two_weeks = _legacy_sqlite_timestamp(fixed_now - timedelta(days=10))
    all_time = _legacy_sqlite_timestamp(fixed_now - timedelta(days=40))
    control_time = _legacy_sqlite_timestamp(fixed_now - timedelta(days=365))
    spotlight_insert = """
        INSERT INTO showcase_spotlights
            (id, guild_id, thread_id, posted_message_id, selected_by, created_at)
        VALUES (?, 101, 601, ?, 801, ?)
    """
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO guilds (guild_id, created_at) VALUES (101, ?), (102, ?)", (recent, recent)
        )
        _seed_stage6_quizzes(conn, fixed_now)
        conn.executemany(
            """
            INSERT INTO tickets
                (id, guild_id, channel_id, opener_id, type_key, status, created_at,
                 closed_at, closed_by, close_reason)
            VALUES (?, ?, ?, 801, 'support', ?, ?, ?, ?, ?)
            """,
            [
                (1, 101, 501, "open", all_time, None, None, None),
                (2, 101, 502, "closed", two_weeks, closed, 802, "resolved"),
                (3, 101, 503, "open", three_days, None, None, None),
                (4, 102, 504, "open", recent, None, None, None),
            ],
        )
        conn.executemany(
            """
            INSERT INTO ticket_events (ticket_id, guild_id, actor_id, event, detail, created_at)
            VALUES (3, 101, ?, ?, ?, ?)
            """,
            [
                (801, "opened", "support", three_days),
                (802, "closed", "resolved", three_days + ".234567"),
                (801, "reopened", "follow-up", recent),
            ],
        )
        conn.executemany(
            """
            INSERT INTO moderation_cases (guild_id, action, target_id, moderator_id, reason, created_at)
            VALUES (?, 'warn', 801, 802, ?, ?)
            """,
            [
                (101, "recent warning", recent),
                (101, "prior warning", two_weeks),
                (102, "other guild warning", all_time),
            ],
        )
        conn.executemany(
            """
            INSERT INTO reputation_totals (guild_id, user_id, total_points, updated_at)
            VALUES (?, 801, ?, ?)
            """,
            [(101, 5, recent), (102, 7, three_days)],
        )
        conn.executemany(
            """
            INSERT INTO reputation_events (guild_id, user_id, kind, points, created_at)
            VALUES (?, 801, 'staff_award', ?, ?)
            """,
            [(101, 2, recent), (101, 3, all_time), (102, 7, three_days)],
        )
        conn.execute(
            """
            INSERT INTO ai_update_sources (id, guild_id, name, url, category, enabled, last_checked_at)
            VALUES (41, 101, 'Feed', 'https://example.test/feed', 'ai', 1, ?)
            """,
            (recent,),
        )
        conn.executemany(
            """
            INSERT INTO ai_update_items
                (guild_id, source_id, dedupe_key, title, url, posted_message_id, created_at)
            VALUES (101, 41, ?, ?, ?, ?, ?)
            """,
            [
                ("first", "Posted", "https://example.test/1", 701, recent),
                ("second", "Unposted", "https://example.test/2", None, closed),
            ],
        )
        conn.executemany(spotlight_insert, [(51, None, recent), (52, 702, closed)])
        conn.execute(
            """
            INSERT INTO control_guild_snapshots (guild_id, snapshot_json, worker_version, updated_at)
            VALUES (101, '{"features":[]}', 'legacy', ?)
            """,
            (control_time,),
        )
        conn.execute(
            """
            INSERT INTO control_sessions
                (session_hash, csrf_hash, user_id, username, guilds_json, created_at, last_seen_at, expires_at)
            VALUES ('session', 'csrf', 801, 'admin', '[]', ?, ?, '2099-11-19 12:00:00')
            """,
            (control_time, control_time),
        )
        conn.execute(
            """
            INSERT INTO control_actions
                (id, guild_id, actor_id, action_type, payload_json, idempotency_key, status, created_at)
            VALUES ('stage6-action', 101, 801, 'set_feature', '{}', 'stage6-key', 'queued', ?)
            """,
            (control_time,),
        )

    # The legacy writer could persist guild-scoped rows before registering the guild.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            """
            INSERT INTO feature_flags (guild_id, feature, enabled, config_json, updated_at)
            VALUES (103, 'reputation', 1, '{}', ?)
            """,
            (recent,),
        )
        assert conn.execute("SELECT guild_id FROM guilds ORDER BY guild_id").fetchall() == [
            (101,),
            (102,),
        ]

    await _run_alembic(url, "upgrade", "head")
    with closing(sqlite3.connect(db_path)) as conn:
        _assert_stage6_revision(conn, "20261206_0012")
        assert conn.execute("SELECT guild_id FROM guilds ORDER BY guild_id").fetchall() == [
            (101,),
            (102,),
            (103,),
        ]
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert indexes >= _EXPECTED_COMPOSITE_INDEXES
        assert conn.execute("SELECT * FROM guild_job_state").fetchall() == []
        assert conn.execute(
            "SELECT created_at FROM guilds WHERE guild_id IN (101, 102) ORDER BY guild_id"
        ).fetchall() == [(recent + ".000000",), (recent + ".000000",)]
        assert conn.execute(
            "SELECT feature, enabled, config_json, updated_at FROM feature_flags WHERE guild_id = 103"
        ).fetchall() == [("reputation", 1, "{}", recent + ".000000")]
        assert conn.execute(
            "SELECT id, guild_id, status, created_at, closed_at, closed_by, close_reason "
            "FROM tickets ORDER BY id"
        ).fetchall() == [
            (1, 101, "open", all_time + ".000000", None, None, None),
            (2, 101, "closed", two_weeks + ".000000", closed, 802, "resolved"),
            (3, 101, "open", three_days + ".000000", None, None, None),
            (4, 102, "open", recent + ".000000", None, None, None),
        ]
        assert conn.execute(
            "SELECT ticket_id, guild_id, actor_id, event, detail, created_at "
            "FROM ticket_events ORDER BY ticket_id, created_at"
        ).fetchall() == [
            (1, 101, 801, "opened", "support", all_time + ".000000"),
            (2, 101, 801, "opened", "support", two_weeks + ".000000"),
            (2, 101, 802, "closed", "resolved", closed),
            (3, 101, 801, "opened", "support", three_days + ".000000"),
            (3, 101, 802, "closed", "resolved", three_days + ".234567"),
            (3, 101, 801, "reopened", "follow-up", recent + ".000000"),
            (4, 102, 801, "opened", "support", recent + ".000000"),
        ]
        assert conn.execute(
            "SELECT id, status, result_posted_at FROM quiz_sessions ORDER BY id"
        ).fetchall() == [
            (21, "closed", "2026-11-14 12:10:00.000000"),
            (22, "open", None),
            (23, "closed", "2026-10-30 12:11:00.123456"),
        ]
        assert conn.execute(
            "SELECT id, guild_id, prompt FROM quiz_questions ORDER BY id"
        ).fetchall() == [(11, 101, "Which is a tuple?"), (12, 102, "Which is a tuple?")]
        assert conn.execute(
            "SELECT id, session_id, answer_index, is_correct, answered_at FROM quiz_answers "
            "ORDER BY id"
        ).fetchall() == [
            (31, 21, 0, 1, "2026-11-14 12:01:00.000000"),
            (32, 22, 0, 1, "2026-11-19 08:01:00.000000"),
            (33, 22, 1, 0, "2026-11-19 08:02:00.000000"),
            (34, 23, 2, 0, "2026-10-30 12:01:00.000000"),
        ]
        assert conn.execute(
            "SELECT guild_id, reason, delivery_status, created_at FROM moderation_cases ORDER BY id"
        ).fetchall() == [
            (101, "recent warning", "applied", recent + ".000000"),
            (101, "prior warning", "applied", two_weeks + ".000000"),
            (102, "other guild warning", "applied", all_time + ".000000"),
        ]
        assert conn.execute(
            "SELECT guild_id, user_id, total_points, updated_at FROM reputation_totals ORDER BY guild_id"
        ).fetchall() == [(101, 801, 5, recent + ".000000"), (102, 801, 7, three_days + ".000000")]
        assert conn.execute(
            "SELECT guild_id, user_id, points, created_at FROM reputation_events ORDER BY id"
        ).fetchall() == [
            (101, 801, 2, recent + ".000000"),
            (101, 801, 3, all_time + ".000000"),
            (102, 801, 7, three_days + ".000000"),
        ]
        assert conn.execute(
            "SELECT id, guild_id, name, url, enabled, last_checked_at FROM ai_update_sources"
        ).fetchall() == [(41, 101, "Feed", "https://example.test/feed", 1, recent + ".000000")]
        assert conn.execute(
            "SELECT source_id, dedupe_key, title, posted_message_id, delivery_status, created_at "
            "FROM ai_update_items ORDER BY dedupe_key"
        ).fetchall() == [
            (41, "first", "Posted", 701, "posted", recent + ".000000"),
            (41, "second", "Unposted", None, "legacy_unposted", closed),
        ]
        assert conn.execute(
            "SELECT id, guild_id, thread_id, posted_message_id, created_at FROM showcase_spotlights"
        ).fetchall() == [(52, 101, 601, 702, closed)]
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            conn.execute(spotlight_insert, (53, 703, recent))
        assert conn.execute(
            "SELECT username, created_at, last_seen_at, expires_at, "
            "expires_at > CURRENT_TIMESTAMP AND last_seen_at <= CURRENT_TIMESTAMP "
            "FROM control_sessions"
        ).fetchall() == [("admin", control_time, control_time, "2099-11-19 12:00:00", 1)]
        assert conn.execute(
            "SELECT id, status, created_at, created_at <= CURRENT_TIMESTAMP FROM control_actions"
        ).fetchall() == [("stage6-action", "queued", control_time, 1)]
        assert conn.execute(
            "SELECT snapshot_json, worker_version, updated_at, updated_at <= CURRENT_TIMESTAMP "
            "FROM control_guild_snapshots"
        ).fetchall() == [('{"features":[]}', "legacy", control_time, 1)]

    # Columns match the snapshot metrics below, in range order from 1d through all.
    expected: dict[int, list[tuple[int | float | None, ...]]] = {
        101: [
            (0, 1, 1, 1, 2, 1, 2, 1, 0.5, 1),
            (1, 2, 1, 2, 2, 1, 2, 1, 0.5, 1),
            (1, 2, 1, 2, 2, 1, 3, 2, 2 / 3, 1),
            (2, 2, 1, 2, 2, 2, 3, 2, 2 / 3, 1),
            (2, 2, 1, 2, 2, 2, 3, 2, 2 / 3, 1),
            (3, 2, 1, 2, 2, 2, 3, 2, 2 / 3, 2),
        ],
        102: [
            (1, 0, 0, 0, 1, 0, 0, 0, None, 0),
            (1, 0, 0, 0, 1, 0, 0, 0, None, 1),
            (1, 0, 0, 0, 1, 0, 0, 0, None, 1),
            (1, 0, 0, 0, 1, 0, 0, 0, None, 1),
            (1, 0, 0, 0, 1, 0, 1, 0, 0.0, 1),
            (1, 0, 0, 0, 1, 1, 1, 0, 0.0, 1),
        ],
    }
    metrics = (
        "tickets_opened",
        "tickets_closed",
        "tickets_reopened",
        "tickets_closed_distinct",
        "open_ticket_backlog",
        "moderation_cases",
        "quiz_answers",
        "quiz_correct",
        "quiz_accuracy",
        "reputation_events",
    )
    range_days = (1, 3, 7, 14, 30, 40)
    database = Database(url)
    try:
        for guild_id, expected_ranges in expected.items():
            dashboard = await AnalyticsService(database).dashboard(guild_id, now=fixed_now)
            assert tuple(dashboard.ranges) == ("1d", "3d", "7d", "2w", "1m", "all")
            for (key, report), values, days in zip(
                dashboard.ranges.items(), expected_ranges, range_days, strict=True
            ):
                assert report.period_start == fixed_now - timedelta(days=days), (guild_id, key)
                assert report.period_end == fixed_now, (guild_id, key)
                snapshot = report.to_dict()
                assert {metric: snapshot[metric] for metric in metrics} == dict(
                    zip(metrics, values, strict=True)
                ), (guild_id, key)
    finally:
        await database.close()
