"""Idempotently backfill baseline opened and closed ticket_events for legacy tickets.

Revision ID: 20261119_0009
Revises: 20261119_0008
Create Date: 2026-11-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261119_0009"
down_revision: str | None = "20261119_0008"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    """Insert missing baseline opened and closed events without duplicating existing rows."""
    op.execute(
        sa.text(
            """
            INSERT INTO ticket_events (ticket_id, guild_id, actor_id, event, detail, created_at)
            SELECT t.id, t.guild_id, t.opener_id, 'opened', t.type_key, t.created_at
            FROM tickets AS t
            WHERE NOT EXISTS (
                SELECT 1
                FROM ticket_events AS te
                WHERE te.ticket_id = t.id
                  AND te.event = 'opened'
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO ticket_events (ticket_id, guild_id, actor_id, event, detail, created_at)
            SELECT t.id, t.guild_id, t.closed_by, 'closed', t.close_reason, t.closed_at
            FROM tickets AS t
            WHERE t.closed_at IS NOT NULL
              AND t.status != 'deleted'
              AND NOT EXISTS (
                  SELECT 1
                  FROM ticket_events AS te
                  WHERE te.ticket_id = t.id
                    AND te.event = 'closed'
              )
            """
        )
    )


def downgrade() -> None:
    """Preserve backfilled historical ticket events on downgrade; re-upgrading is idempotent."""
