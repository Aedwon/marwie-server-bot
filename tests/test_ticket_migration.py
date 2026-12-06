from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.ddl.sqlite import SQLiteImpl
from sqlalchemy import Table

from marwie_bot.db.session import Database
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository

ROOT = Path(__file__).resolve().parents[1]


def _upgrade(path: Path, revision: str) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{path}")
    command.upgrade(config, revision)


async def test_populated_upgrade_keeps_legacy_duplicates_events_and_unrelated_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.db"
    await asyncio.to_thread(_upgrade, path, "20261119_0011")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO guilds (guild_id) VALUES (1)")
        conn.execute(
            "INSERT INTO ticket_types (guild_id,key,label,description,enabled) VALUES "
            "(1,'general','General','Description',1),(1,'disabled','Disabled','Description',0)"
        )
        conn.executemany(
            "INSERT INTO tickets (id,guild_id,channel_id,opener_id,type_key,status,claimed_by,"
            "closed_by,close_reason,created_at,closed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, 1, 100, 20, "general", "open", None, None, None, "2026-10-01", None),
                (2, 1, 101, 20, "general", "claimed", 30, None, None, "2026-10-02", None),
                (3, 1, 102, 21, "general", "closed", 30, 30, "done", "2026-10-03", "2026-10-04"),
                (4, 1, 103, 22, "general", "deleted", None, None, None, "2026-10-05", "2026-10-06"),
                (5, 1, 104, 23, "general", "open", None, None, None, "2026-10-07", None),
            ],
        )
        conn.execute(
            "INSERT INTO ticket_events (id,ticket_id,guild_id,actor_id,event,detail) "
            "VALUES (50,2,1,30,'claimed',NULL),(51,3,1,30,'closed','done')"
        )
        conn.execute(
            "INSERT INTO moderation_cases (guild_id,action,target_id,moderator_id,reason) "
            "VALUES (1,'warn',20,30,'synthetic')"
        )
        old_tickets = conn.execute(
            "SELECT id,guild_id,channel_id,opener_id,type_key,status,claimed_by,closed_by,"
            "close_reason,created_at,closed_at FROM tickets ORDER BY id"
        ).fetchall()
        old_events = conn.execute("SELECT * FROM ticket_events ORDER BY id").fetchall()
    await asyncio.to_thread(_upgrade, path, "head")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            conn.execute(
                "SELECT id,guild_id,channel_id,opener_id,type_key,status,claimed_by,closed_by,"
                "close_reason,created_at,closed_at FROM tickets ORDER BY id"
            ).fetchall()
            == old_tickets
        )
        assert conn.execute("SELECT * FROM ticket_events ORDER BY id").fetchall() == old_events
        assert conn.execute("SELECT count(*) FROM moderation_cases").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM ticket_types").fetchone() == (2,)
        assert conn.execute(
            "SELECT guild_id,opener_id,ticket_id FROM ticket_active_slots ORDER BY opener_id"
        ).fetchall() == [(1, 20, None), (1, 23, 5)]
        assert conn.execute(
            "SELECT count(*) FROM ticket_exports WHERE status='delivered'"
        ).fetchone() == (0,)
    db = Database(f"sqlite+aiosqlite:///{path}")
    try:
        repo = SQLAlchemyTicketRepository(db)
        conflict = await repo.reserve(1, 20, "general", 90, "New", "Description")
        assert conflict.conflict
        assert not conflict.created
        await repo.mark_deleted(100)
        assert not (await repo.reserve(1, 20, "general", 90, "New", "Description")).created
        await repo.mark_deleted(101)
        new = await repo.reserve(1, 20, "general", 90, "New", "Description")
        assert new.created
        assert new.ticket is not None
        assert new.ticket.id > 5
    finally:
        await db.close()


async def test_interrupted_parent_rebuild_preserves_events_and_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "interrupted.db"
    await asyncio.to_thread(_upgrade, path, "20261119_0011")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO tickets (id,guild_id,channel_id,opener_id,type_key,status) "
            "VALUES (7,1,100,20,'general','open')"
        )
        conn.execute(
            "INSERT INTO ticket_events (id,ticket_id,guild_id,actor_id,event) "
            "VALUES (50,7,1,20,'opened')"
        )
        tickets = conn.execute("SELECT * FROM tickets").fetchall()
        events = conn.execute("SELECT * FROM ticket_events").fetchall()
        columns = conn.execute("PRAGMA table_info(tickets)").fetchall()
        indexes = conn.execute("PRAGMA index_list(ticket_events)").fetchall()
    original = SQLiteImpl.create_table

    def fail_create(self: SQLiteImpl, table: Table, *args: Any, **kwargs: Any) -> None:
        if table.name == "ticket_active_slots":
            raise RuntimeError("synthetic migration interruption")
        original(self, table, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(SQLiteImpl, "create_table", fail_create)
        with pytest.raises(RuntimeError, match="synthetic migration interruption"):
            await asyncio.to_thread(_upgrade, path, "head")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("SELECT * FROM tickets").fetchall() == tickets
        assert conn.execute("SELECT * FROM ticket_events").fetchall() == events
        assert conn.execute("PRAGMA table_info(tickets)").fetchall() == columns
        assert conn.execute("PRAGMA index_list(ticket_events)").fetchall() == indexes
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "20261119_0011",
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
