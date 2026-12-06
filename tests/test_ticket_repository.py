from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import func, select

from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.models import Ticket, TicketEvent
from marwie_bot.db.session import Database
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository


async def _database(tmp_path: Path) -> Database:
    url = f"sqlite+aiosqlite:///{tmp_path / 'tickets.db'}"
    await upgrade_database(url)
    return Database(url)


async def _repo(database: Database) -> SQLAlchemyTicketRepository:
    repo = SQLAlchemyTicketRepository(database)
    await repo.upsert_type(1, "general", "General", "General support")
    return repo


async def test_concurrent_reservations_across_separate_connections(tmp_path: Path) -> None:
    db = await _database(tmp_path)
    other = Database(db.url)
    try:
        repo = await _repo(db)
        results = await asyncio.gather(
            repo.reserve(1, 20, "general", 90, "Subject", "Description"),
            SQLAlchemyTicketRepository(other).reserve(1, 20, "general", 90, "Other", "Description"),
        )
        assert sum(result.created for result in results) == 1
        assert all(result.ticket is not None for result in results)
        assert results[0].ticket == results[1].ticket
        ticket = results[0].ticket
        assert ticket is not None
        assert ticket.status == "provisioning"
        assert ticket.channel_id is None
        assert ticket.operation_marker
        async with db.session() as session:
            assert (await session.scalar(select(func.count()).select_from(Ticket))) == 1
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(TicketEvent)
                    .where(TicketEvent.event == "opened")
                )
            ) == 0
    finally:
        await other.close()
        await db.close()


async def test_close_and_reopen_reserve_slot_and_preserve_events(tmp_path: Path) -> None:
    db = await _database(tmp_path)
    other = Database(db.url)
    try:
        repo = await _repo(db)
        reservation = await repo.reserve(1, 20, "general", 90, "Subject", "Description")
        ticket = reservation.ticket
        assert reservation.created
        assert ticket is not None
        attached = await repo.attach_channel(1, ticket.id, ticket.version, 100)
        assert attached is not None
        opened = await repo.finish_open(1, ticket.id, attached.version, 101)
        assert opened is not None
        assert opened.status == "open"
        claims = await asyncio.gather(
            repo.set_state(100, "claimed", 30),
            SQLAlchemyTicketRepository(other).set_state(100, "claimed", 31),
        )
        assert all(result is not None for result in claims)
        current = await repo.get_by_channel(100)
        assert current is not None
        assert current.claimed_by in {30, 31}
        assert all(
            result is not None and result.claimed_by == current.claimed_by for result in claims
        )
        pending = await repo.begin_close(1, current.id, current.version, 30, "Done")
        assert pending is not None
        assert pending.pending_action == "close"
        assert not (await repo.reserve(1, 20, "general", 90, "New", "New")).created
        assert await repo.begin_reopen(1, current.id, pending.version, 30) is None
        closed = await repo.finish_close(1, current.id, pending.version)
        assert closed is not None
        assert closed.status == "closed"
        assert await repo.finish_close(1, current.id, pending.version) is None
        # Export work must be resolved before a reopen can start.
        assert await repo.begin_reopen(1, current.id, closed.version, 30) is None
        exports = await repo.exports_for_ticket(1, current.id)
        assert len(exports) == 1
        await repo.set_export_outcome(1, exports[0].id, "failed")
        current_closed = await repo.get_by_channel(100)
        assert current_closed is not None
        results = await asyncio.gather(
            repo.begin_reopen(1, current.id, current_closed.version, 30),
            SQLAlchemyTicketRepository(other).reserve(1, 20, "general", 90, "New", "New"),
        )
        reopened, competing = results
        assert (reopened is not None) != competing.created
        if reopened is not None:
            finished = await repo.finish_reopen(1, reopened.id, reopened.version)
            assert finished is not None
            assert finished.status == "open"
            assert finished.claimed_by is None
            assert finished.closed_at is None
        async with db.session() as session:
            events = (
                await session.scalars(
                    select(TicketEvent.event)
                    .where(TicketEvent.ticket_id == ticket.id)
                    .order_by(TicketEvent.id)
                )
            ).all()
        assert events.count("opened") == 1
        assert events.count("claimed") == 1
        assert events.count("closed") == 1
    finally:
        await other.close()
        await db.close()


async def test_type_limit_is_atomic_and_disabled_types_can_be_reenabled(tmp_path: Path) -> None:
    db = await _database(tmp_path)
    other = Database(db.url)
    try:
        repo = SQLAlchemyTicketRepository(db)
        for index in range(24):
            await repo.upsert_type(1, f"type{index}", f"Type {index}", "Description")
        result = await asyncio.gather(
            repo.upsert_type(1, "last_a", "A", "Description"),
            SQLAlchemyTicketRepository(other).upsert_type(1, "last_b", "B", "Description"),
            return_exceptions=True,
        )
        assert sum(isinstance(item, ValueError) for item in result) == 1
        assert len(await repo.list_types(1)) == 25
        assert await repo.disable_type(1, "type0")
        await repo.upsert_type(1, "type0", "Type 0", "Description")
        assert len(await repo.list_types(1)) == 25
        with pytest.raises(ValueError, match="25"):
            await repo.upsert_type(1, "extra", "Extra", "Description")
    finally:
        await other.close()
        await db.close()


async def test_missing_channel_releases_only_matching_slot(tmp_path: Path) -> None:
    db = await _database(tmp_path)
    try:
        repo = await _repo(db)
        reservation = await repo.reserve(1, 20, "general", 90, "Subject", "Description")
        ticket = reservation.ticket
        assert ticket is not None
        attached = await repo.attach_channel(1, ticket.id, ticket.version, 100)
        assert attached is not None
        opened = await repo.finish_open(1, ticket.id, attached.version, 101)
        assert opened is not None
        missing = await repo.mark_deleted(100)
        assert missing is not None
        assert missing.status == "deleted"
        assert missing.closed_at is None
        second = await repo.reserve(1, 20, "general", 90, "Second", "Description")
        assert second.created
        await repo.mark_deleted(100)
        repeat = await repo.reserve(1, 20, "general", 90, "Third", "Description")
        assert not repeat.created
        assert repeat.ticket == second.ticket
    finally:
        await db.close()
