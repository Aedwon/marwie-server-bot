"""Add feature durability columns, legacy backfills, and showcase spotlight uniqueness.

Revision ID: 20261119_0011
Revises: 20261119_0010
Create Date: 2026-11-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from marwie_bot.db.types import UTCDateTime

revision: str = "20261119_0011"
down_revision: str | None = "20261119_0010"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


_SHOWCASE_UNIQUE = "uq_showcase_spotlights_guild_thread"


def _has_column(table: str, name: str) -> bool:
    return name in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _add_column(table: str, column: sa.Column) -> None:
    if not _has_column(table, column.name):
        op.add_column(table, column)


def _drop_column(table: str, name: str) -> None:
    if _has_column(table, name):
        op.drop_column(table, name)


def _has_showcase_unique() -> bool:
    constraints = sa.inspect(op.get_bind()).get_unique_constraints("showcase_spotlights")
    return any(constraint["name"] == _SHOWCASE_UNIQUE for constraint in constraints)


def upgrade() -> None:
    """Add durability columns, backfill legacy rows, and enforce showcase uniqueness."""
    _add_column("quiz_sessions", sa.Column("result_posted_at", UTCDateTime(), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE quiz_sessions
            SET result_posted_at = COALESCE(closed_at, closes_at)
            WHERE status != 'open' AND result_posted_at IS NULL
            """
        )
    )

    _add_column(
        "ai_update_items",
        sa.Column(
            "delivery_status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
    )
    _add_column(
        "ai_update_items",
        sa.Column(
            "delivery_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    _add_column("ai_update_items", sa.Column("last_error", sa.Text(), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE ai_update_items
            SET delivery_status = 'posted'
            WHERE delivery_status = 'pending' AND posted_message_id IS NOT NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE ai_update_items
            SET delivery_status = 'legacy_unposted'
            WHERE delivery_status = 'pending' AND posted_message_id IS NULL
            """
        )
    )

    _add_column("ai_update_sources", sa.Column("last_error_at", UTCDateTime(), nullable=True))
    _add_column("ai_update_sources", sa.Column("last_error", sa.Text(), nullable=True))

    _add_column("pomodoro_sessions", sa.Column("completed_at", UTCDateTime(), nullable=True))
    _add_column(
        "pomodoro_sessions",
        sa.Column("delivery_status", sa.String(length=24), nullable=True),
    )

    _add_column(
        "moderation_cases",
        sa.Column(
            "delivery_status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'applied'"),
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE moderation_cases
            SET delivery_status = 'applied'
            WHERE delivery_status IS NULL OR delivery_status = ''
            """
        )
    )

    op.execute(
        sa.text(
            """
            DELETE FROM showcase_spotlights
            WHERE EXISTS (
                SELECT 1
                FROM showcase_spotlights AS keeper
                WHERE keeper.guild_id = showcase_spotlights.guild_id
                  AND keeper.thread_id = showcase_spotlights.thread_id
                  AND (
                      (
                          keeper.posted_message_id IS NOT NULL
                          AND showcase_spotlights.posted_message_id IS NULL
                      )
                      OR (
                          (
                              (
                                  keeper.posted_message_id IS NOT NULL
                                  AND showcase_spotlights.posted_message_id IS NOT NULL
                              )
                              OR (
                                  keeper.posted_message_id IS NULL
                                  AND showcase_spotlights.posted_message_id IS NULL
                              )
                          )
                          AND keeper.id < showcase_spotlights.id
                      )
                  )
            )
            """
        )
    )
    if not _has_showcase_unique():
        with op.batch_alter_table("showcase_spotlights") as batch_op:
            batch_op.create_unique_constraint(_SHOWCASE_UNIQUE, ["guild_id", "thread_id"])


def downgrade() -> None:
    """Drop feature durability columns and showcase uniqueness without batching parent tables."""
    if _has_showcase_unique():
        with op.batch_alter_table("showcase_spotlights") as batch_op:
            batch_op.drop_constraint(_SHOWCASE_UNIQUE, type_="unique")

    _drop_column("moderation_cases", "delivery_status")
    _drop_column("pomodoro_sessions", "delivery_status")
    _drop_column("pomodoro_sessions", "completed_at")
    _drop_column("ai_update_sources", "last_error")
    _drop_column("ai_update_sources", "last_error_at")
    _drop_column("ai_update_items", "last_error")
    _drop_column("ai_update_items", "delivery_attempts")
    _drop_column("ai_update_items", "delivery_status")
    _drop_column("quiz_sessions", "result_posted_at")
