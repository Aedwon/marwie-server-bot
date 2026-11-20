"""Add guild_job_state, hot-path composite indexes, guild backfill, and SQLite UTC normalization.

Execution mode: online-only (`alembic upgrade` against a live database connection).
Offline SQL generation is rejected because foreign-key verification and SQLite timestamp
normalization inspect the connected dialect and live table state.

Rollback note: `downgrade()` drops the composite indexes and `guild_job_state`. Restoring
pre-normalization 19-character SQLite timestamps requires restoring from a pre-upgrade SQLite
backup created before running this migration.

Revision ID: 20261119_0008
Revises: 20260909_0007
Create Date: 2026-11-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from marwie_bot.db.types import UTCDateTime

revision: str = "20261119_0008"
down_revision: str | None = "20260909_0007"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_GUILD_SCOPED_TABLES: tuple[str, ...] = (
    "guild_resources",
    "feature_flags",
    "moderation_cases",
    "ticket_types",
    "tickets",
    "ticket_events",
    "temporary_voice_channels",
    "reputation_events",
    "reputation_totals",
    "quiz_questions",
    "quiz_sessions",
    "quiz_answers",
    "anonymous_questions",
    "anonymous_messages",
    "anonymous_message_panels",
    "pomodoro_sessions",
    "ai_update_sources",
    "ai_update_items",
    "showcase_spotlights",
    "compromised_account_incidents",
)

# Bot-owned feature tables only. Control shared tables (`control_sessions`, `control_actions`,
# `control_guild_snapshots`) are intentionally excluded so local Node SQLite `CURRENT_TIMESTAMP`
# comparisons remain unaffected.
_SQLITE_BOT_TIMESTAMP_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("guilds", ("created_at",)),
    ("guild_resources", ("created_at", "updated_at")),
    ("feature_flags", ("updated_at",)),
    ("moderation_cases", ("expires_at", "created_at")),
    ("tickets", ("created_at", "closed_at")),
    ("ticket_events", ("created_at",)),
    ("temporary_voice_channels", ("created_at",)),
    ("reputation_events", ("created_at",)),
    ("reputation_totals", ("updated_at",)),
    ("quiz_sessions", ("starts_at", "closes_at", "closed_at")),
    ("quiz_answers", ("answered_at",)),
    ("anonymous_questions", ("created_at",)),
    ("anonymous_messages", ("deleted_at", "created_at")),
    ("anonymous_message_panels", ("updated_at",)),
    ("pomodoro_sessions", ("ends_at", "created_at")),
    ("ai_update_sources", ("last_checked_at",)),
    ("ai_update_items", ("published_at", "created_at")),
    ("showcase_spotlights", ("created_at",)),
    (
        "compromised_account_incidents",
        ("triggered_at", "cooldown_until", "created_at", "updated_at"),
    ),
    ("guild_job_state", ("last_run_at", "last_success_at", "next_run_at", "updated_at")),
)

_COMPOSITE_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_quiz_answers_guild_answered_at", "quiz_answers", ["guild_id", "answered_at"]),
    ("ix_tickets_guild_created_at", "tickets", ["guild_id", "created_at"]),
    ("ix_tickets_guild_closed_at", "tickets", ["guild_id", "closed_at"]),
    (
        "ix_ticket_events_guild_event_created_at",
        "ticket_events",
        ["guild_id", "event", "created_at"],
    ),
    (
        "ix_reputation_events_guild_user_kind_created_at",
        "reputation_events",
        ["guild_id", "user_id", "kind", "created_at"],
    ),
    ("ix_moderation_cases_guild_created_at", "moderation_cases", ["guild_id", "created_at"]),
    (
        "ix_moderation_cases_guild_target_created_at",
        "moderation_cases",
        ["guild_id", "target_id", "created_at"],
    ),
    ("ix_control_actions_status_created_id", "control_actions", ["status", "created_at", "id"]),
)

_LEGACY_SQLITE_TS_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]"
)


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError(
            "Migration 20261119_0008 is online-only and does not support offline SQL mode."
        )

    bind = op.get_bind()

    for table_name in _GUILD_SCOPED_TABLES:
        bind.execute(
            sa.text(
                f"""
                INSERT INTO guilds (guild_id)
                SELECT DISTINCT src.guild_id
                FROM "{table_name}" AS src
                WHERE src.guild_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM guilds AS g WHERE g.guild_id = src.guild_id
                  )
                """
            )
        )

    if bind.dialect.name == "sqlite":
        fk_violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
        if fk_violations:
            details = ", ".join(
                f"table={row[0]} rowid={row[1]} parent={row[2]} fkid={row[3]}"
                for row in fk_violations
            )
            raise RuntimeError(
                f"SQLite foreign_key_check failed during migration 20261119_0008: {details}"
            )

    op.create_table(
        "guild_job_state",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("job_key", sa.String(length=100), nullable=False),
        sa.Column("last_run_at", UTCDateTime(), nullable=True),
        sa.Column("last_success_at", UTCDateTime(), nullable=True),
        sa.Column("next_run_at", UTCDateTime(), nullable=True),
        sa.Column("cursor_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            UTCDateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["guild_id"], ["guilds.guild_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("guild_id", "job_key"),
    )

    for index_name, table_name, columns in _COMPOSITE_INDEXES:
        op.create_index(index_name, table_name, columns, unique=False)

    if bind.dialect.name == "sqlite":
        for table_name, columns in _SQLITE_BOT_TIMESTAMP_COLUMNS:
            for column_name in columns:
                bind.execute(
                    sa.text(
                        f"""
                        UPDATE "{table_name}"
                        SET "{column_name}" = "{column_name}" || '.000000'
                        WHERE "{column_name}" IS NOT NULL
                          AND length("{column_name}") = 19
                          AND "{column_name}" GLOB '{_LEGACY_SQLITE_TS_GLOB}'
                        """
                    )
                )


def downgrade() -> None:
    for index_name, table_name, _columns in reversed(_COMPOSITE_INDEXES):
        op.drop_index(index_name, table_name=table_name)
    op.drop_table("guild_job_state")
