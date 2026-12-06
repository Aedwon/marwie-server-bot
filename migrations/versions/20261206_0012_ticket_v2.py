"""Durable ticket reservation, operations, panel and transcript references.

Revision ID: 20261206_0012
Revises: 20261119_0011
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision: str = "20261206_0012"
down_revision: str | None = "20261119_0011"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def _change_channel_nullable(bind: Connection, nullable: bool) -> None:
    if bind.dialect.name != "sqlite":
        op.alter_column("tickets", "channel_id", existing_type=sa.BigInteger(), nullable=nullable)
        return
    # SQLite's FK enforcement would cascade-delete child events on a normal
    # parent batch rebuild. Start a physical transaction before any DDL,
    # preserve the entire child table, then recreate its original schema.
    # The migration connection commits the revision only on success.
    bind.exec_driver_sql("UPDATE tickets SET id = id WHERE 0 = 1")
    with bind.begin_nested():
        child = sa.Table("ticket_events", sa.MetaData(), autoload_with=bind)
        bind.exec_driver_sql(
            "CREATE TEMP TABLE ticket_v2_event_backup AS SELECT * FROM ticket_events"
        )
        child.drop(bind)
        with op.batch_alter_table("tickets") as batch:
            batch.alter_column("channel_id", existing_type=sa.BigInteger(), nullable=nullable)
        child.create(bind)
        columns = ", ".join(bind.dialect.identifier_preparer.quote(c.name) for c in child.columns)
        bind.exec_driver_sql(
            f"INSERT INTO ticket_events ({columns}) SELECT {columns} FROM ticket_v2_event_backup"
        )
        bind.exec_driver_sql("DROP TABLE ticket_v2_event_backup")
        if bind.exec_driver_sql("PRAGMA foreign_key_check").fetchone() is not None:
            raise RuntimeError("Ticket migration foreign-key check failed.")


def upgrade() -> None:
    bind = op.get_bind()
    _change_channel_nullable(bind, True)
    for column in (
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("header_message_id", sa.BigInteger(), nullable=True),
        sa.Column("support_role_id", sa.BigInteger(), nullable=True),
        sa.Column("operation_marker", sa.String(64), nullable=True),
        sa.Column("pending_action", sa.String(24), nullable=True),
        sa.Column("pending_phase", sa.String(32), nullable=True),
        sa.Column("pending_actor", sa.BigInteger(), nullable=True),
        sa.Column("pending_reason", sa.Text(), nullable=True),
        sa.Column("subject", sa.String(100), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("notification_status", sa.String(24), nullable=True),
    ):
        op.add_column("tickets", column)
    op.create_table(
        "ticket_active_slots",
        sa.Column("guild_id", sa.BigInteger(), primary_key=True),
        sa.Column("opener_id", sa.BigInteger(), primary_key=True),
        sa.Column("ticket_id", sa.Integer(), sa.ForeignKey("tickets.id"), nullable=True),
    )
    op.create_table(
        "ticket_guild_state",
        sa.Column("guild_id", sa.BigInteger(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("panel_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("panel_message_id", sa.BigInteger(), nullable=True),
        sa.Column("panel_marker", sa.String(64), nullable=True),
        sa.Column("panel_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("approved_role_id", sa.BigInteger(), nullable=True),
        sa.Column("approved_log_id", sa.BigInteger(), nullable=True),
        sa.Column("approved_category_id", sa.BigInteger(), nullable=True),
        sa.Column("protected_log_ids", sa.JSON(), nullable=True),
    )
    op.create_table(
        "ticket_exports",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ticket_id", sa.Integer(), sa.ForeignKey("tickets.id"), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "closure_event_id", sa.Integer(), sa.ForeignKey("ticket_events.id"), nullable=True
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("marker", sa.String(64), nullable=False),
        sa.Column("destination_id", sa.BigInteger(), nullable=True),
        sa.Column("capture_boundary", sa.BigInteger(), nullable=True),
        sa.Column("message_count", sa.Integer(), nullable=True),
        sa.Column("part_refs", sa.JSON(), nullable=True),
        sa.Column("coverage", sa.String(24), nullable=True),
        sa.Column("error", sa.String(100), nullable=True),
        sa.UniqueConstraint(
            "closure_event_id", "attempt", name="uq_ticket_exports_closure_attempt"
        ),
    )
    op.create_index("ix_ticket_exports_ticket_id", "ticket_exports", ["ticket_id"])
    op.execute(
        sa.text("""
        INSERT INTO ticket_active_slots (guild_id, opener_id, ticket_id)
        SELECT guild_id, opener_id, CASE WHEN count(*) = 1 THEN min(id) ELSE NULL END
        FROM tickets WHERE status IN ('open', 'claimed')
        GROUP BY guild_id, opener_id
    """)
    )
    # Historical destinations stay protected even after a resource remap.
    states = sa.table(
        "ticket_guild_state",
        sa.column("guild_id", sa.BigInteger()),
        sa.column("protected_log_ids", sa.JSON()),
    )
    rows = bind.execute(
        sa.text("SELECT guild_id, discord_id FROM guild_resources WHERE key = 'ticket_logs'")
    ).all()
    for guild_id, discord_id in rows:
        bind.execute(states.insert().values(guild_id=guild_id, protected_log_ids=[discord_id]))
    if (
        bind.dialect.name == "sqlite"
        and bind.exec_driver_sql("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise RuntimeError("Ticket migration foreign-key check failed.")


def downgrade() -> None:
    bind = op.get_bind()
    # Downgrade only before V2 operation data has been recorded.
    changed = bind.execute(
        sa.text(
            "SELECT count(*) FROM tickets WHERE version != 0 OR channel_id IS NULL "
            "OR operation_marker IS NOT NULL"
        )
    ).scalar_one()
    exports = bind.execute(sa.text("SELECT count(*) FROM ticket_exports")).scalar_one()
    configured = bind.execute(
        sa.text(
            "SELECT count(*) FROM ticket_guild_state WHERE panel_message_id IS NOT NULL "
            "OR panel_pending OR approved_role_id IS NOT NULL"
        )
    ).scalar_one()
    if changed or exports or configured:
        raise RuntimeError("V2 has durable work; restore a verified backup instead of downgrading.")
    if bind.dialect.name == "sqlite":
        bind.exec_driver_sql("UPDATE tickets SET id = id WHERE 0 = 1")
    op.drop_index("ix_ticket_exports_ticket_id", table_name="ticket_exports")
    op.drop_table("ticket_exports")
    op.drop_table("ticket_active_slots")
    op.drop_table("ticket_guild_state")
    for name in (
        "version",
        "header_message_id",
        "support_role_id",
        "operation_marker",
        "pending_action",
        "pending_phase",
        "pending_actor",
        "pending_reason",
        "subject",
        "description",
        "notification_status",
    ):
        op.drop_column("tickets", name)
    _change_channel_nullable(bind, False)
