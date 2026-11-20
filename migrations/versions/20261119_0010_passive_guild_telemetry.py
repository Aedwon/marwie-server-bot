"""Create passive guild telemetry aggregate and coverage tables.

Revision ID: 20261119_0010
Revises: 20261119_0009
Create Date: 2026-11-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from marwie_bot.db.types import UTCDateTime

revision: str = "20261119_0010"
down_revision: str | None = "20261119_0009"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    """Create guild_activity_hourly, guild_activity_daily, and telemetry_coverage."""
    op.create_table(
        "guild_activity_hourly",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("bucket_start", UTCDateTime(), nullable=False),
        sa.Column(
            "human_messages",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "voice_member_minutes",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            UTCDateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["guild_id"], ["guilds.guild_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("guild_id", "bucket_start"),
    )

    op.create_table(
        "guild_activity_daily",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("bucket_day", UTCDateTime(), nullable=False),
        sa.Column(
            "human_messages",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "voice_member_minutes",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "hours_covered",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            UTCDateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["guild_id"], ["guilds.guild_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("guild_id", "bucket_day"),
    )

    op.create_table(
        "telemetry_coverage",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("metric_family", sa.String(length=40), nullable=False),
        sa.Column("window_start", UTCDateTime(), nullable=False),
        sa.Column("window_end", UTCDateTime(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column(
            "dropped_events",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("detail", sa.String(length=200), nullable=True),
        sa.ForeignKeyConstraint(["guild_id"], ["guilds.guild_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_telemetry_coverage_guild_family_start",
        "telemetry_coverage",
        ["guild_id", "metric_family", "window_start"],
        unique=False,
    )


def downgrade() -> None:
    """Drop passive guild telemetry tables and index."""
    op.drop_index("ix_telemetry_coverage_guild_family_start", table_name="telemetry_coverage")
    op.drop_table("telemetry_coverage")
    op.drop_table("guild_activity_daily")
    op.drop_table("guild_activity_hourly")
