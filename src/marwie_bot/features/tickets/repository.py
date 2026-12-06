from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.models import (
    Ticket,
    TicketActiveSlot,
    TicketEvent,
    TicketExport,
    TicketGuildState,
    TicketType,
)
from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc
from marwie_bot.features.tickets.service import (
    TicketExportRecord,
    TicketGuildRecord,
    TicketRecord,
    TicketReservation,
    TicketTypeRecord,
)

_ACTIVE = ("provisioning", "open", "claimed")
_IN_FLIGHT_EXPORT = ("pending", "capturing", "sending", "ambiguous")


class SQLAlchemyTicketRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _type_record(model: TicketType) -> TicketTypeRecord:
        return TicketTypeRecord(
            model.guild_id, model.key, model.label, model.description, model.enabled
        )

    @staticmethod
    def _record(model: Ticket) -> TicketRecord:
        return TicketRecord(
            model.id,
            model.guild_id,
            model.channel_id,
            model.opener_id,
            model.type_key,
            model.status,
            model.claimed_by,
            model.closed_by,
            model.close_reason,
            ensure_utc(model.created_at),
            ensure_utc(model.closed_at) if model.closed_at is not None else None,
            model.version,
            model.header_message_id,
            model.support_role_id,
            model.operation_marker,
            model.pending_action,
            model.pending_phase,
            model.pending_actor,
            model.pending_reason,
            model.subject,
            model.description,
            model.notification_status,
        )

    @staticmethod
    def _export(model: TicketExport) -> TicketExportRecord:
        return TicketExportRecord(
            model.id,
            model.ticket_id,
            model.guild_id,
            model.closure_event_id,
            model.attempt,
            model.status,
            model.marker,
            model.destination_id,
            model.capture_boundary,
            model.message_count,
            tuple(model.part_refs or []),
            model.coverage,
            model.error,
        )

    @staticmethod
    def _guild(model: TicketGuildState) -> TicketGuildRecord:
        return TicketGuildRecord(
            model.guild_id,
            model.version,
            model.panel_channel_id,
            model.panel_message_id,
            model.panel_marker,
            model.panel_pending,
            model.approved_role_id,
            model.approved_log_id,
            model.approved_category_id,
            tuple(model.protected_log_ids or []),
        )

    @staticmethod
    async def _guard(session: AsyncSession, guild_id: int) -> TicketGuildState:
        # Write first even in Control's caller-owned explicit transaction.
        dialect = session.get_bind().dialect.name
        insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
        await session.execute(
            insert(TicketGuildState)
            .values(guild_id=guild_id)
            .on_conflict_do_nothing(index_elements=["guild_id"])
        )
        await session.execute(
            update(TicketGuildState)
            .where(TicketGuildState.guild_id == guild_id)
            .values(version=TicketGuildState.version + 1)
        )
        return (
            await session.scalars(
                select(TicketGuildState)
                .where(TicketGuildState.guild_id == guild_id)
                .execution_options(populate_existing=True)
            )
        ).one()

    @staticmethod
    async def _model(session: AsyncSession, guild_id: int, ticket_id: int) -> Ticket | None:
        return await session.scalar(
            select(Ticket).where(Ticket.guild_id == guild_id, Ticket.id == ticket_id)
        )

    @staticmethod
    async def _channel_model(session: AsyncSession, channel_id: int) -> Ticket | None:
        return await session.scalar(select(Ticket).where(Ticket.channel_id == channel_id))

    @staticmethod
    async def _event(
        session: AsyncSession,
        model: Ticket,
        event: str,
        actor: int | None,
        detail: str | None = None,
    ) -> TicketEvent:
        row = TicketEvent(
            ticket_id=model.id,
            guild_id=model.guild_id,
            actor_id=actor,
            event=event,
            detail=detail,
            created_at=datetime.now(UTC),
        )
        session.add(row)
        await session.flush()
        return row

    @staticmethod
    async def _sync_slot(
        session: AsyncSession, guild_id: int, opener_id: int
    ) -> TicketActiveSlot | None:
        # Also reconstruct a sentinel for untouched legacy duplicate rows.
        ids = list(
            (
                await session.scalars(
                    select(Ticket.id)
                    .where(
                        Ticket.guild_id == guild_id,
                        Ticket.opener_id == opener_id,
                        or_(Ticket.status.in_(_ACTIVE), Ticket.pending_action == "reopen"),
                    )
                    .order_by(Ticket.id)
                )
            ).all()
        )
        slot = await session.get(TicketActiveSlot, (guild_id, opener_id))
        if not ids:
            if slot is not None:
                await session.delete(slot)
            await session.flush()
            return None
        owner = ids[0] if len(ids) == 1 else None
        if slot is None:
            slot = TicketActiveSlot(guild_id=guild_id, opener_id=opener_id, ticket_id=owner)
            session.add(slot)
        else:
            slot.ticket_id = owner
        await session.flush()
        return slot

    async def list_types(
        self, guild_id: int, *, enabled_only: bool = True, session: AsyncSession | None = None
    ) -> list[TicketTypeRecord]:
        async with (
            self.database.read_session() if session is None else nullcontext(session)
        ) as active_session:
            statement = select(TicketType).where(TicketType.guild_id == guild_id)
            if enabled_only:
                statement = statement.where(TicketType.enabled.is_(True))
            models = (await active_session.scalars(statement.order_by(TicketType.label))).all()
            return [self._type_record(model) for model in models]

    async def upsert_type(
        self,
        guild_id: int,
        key: str,
        label: str,
        description: str,
        *,
        session: AsyncSession | None = None,
    ) -> TicketTypeRecord:
        async with (
            self.database.unit_of_work(immediate=True) if session is None else nullcontext(session)
        ) as active_session:
            await self._guard(active_session, guild_id)
            model = await active_session.scalar(
                select(TicketType).where(TicketType.guild_id == guild_id, TicketType.key == key)
            )
            if model is None or not model.enabled:
                count = await active_session.scalar(
                    select(func.count())
                    .select_from(TicketType)
                    .where(TicketType.guild_id == guild_id, TicketType.enabled.is_(True))
                )
                if count is not None and count >= 25:
                    raise ValueError("At most 25 ticket types may be enabled.")
            if model is None:
                model = TicketType(
                    guild_id=guild_id, key=key, label=label, description=description, enabled=True
                )
                active_session.add(model)
            else:
                model.label, model.description, model.enabled = label, description, True
            await active_session.flush()
            return self._type_record(model)

    async def disable_type(
        self, guild_id: int, key: str, *, session: AsyncSession | None = None
    ) -> bool:
        async with (
            self.database.unit_of_work(immediate=True) if session is None else nullcontext(session)
        ) as active_session:
            await self._guard(active_session, guild_id)
            model = await active_session.scalar(
                select(TicketType).where(TicketType.guild_id == guild_id, TicketType.key == key)
            )
            if model is None:
                return False
            model.enabled = False
            await active_session.flush()
            return True

    async def find_active_for_user(self, guild_id: int, opener_id: int) -> TicketRecord | None:
        async with self.database.read_session() as session:
            model = await session.scalar(
                select(Ticket)
                .where(
                    Ticket.guild_id == guild_id,
                    Ticket.opener_id == opener_id,
                    or_(Ticket.status.in_(_ACTIVE), Ticket.pending_action == "reopen"),
                )
                .order_by(Ticket.id.desc())
                .limit(1)
            )
            return self._record(model) if model is not None else None

    async def reserve(
        self,
        guild_id: int,
        opener_id: int,
        type_key: str,
        support_role_id: int,
        subject: str,
        description: str,
    ) -> TicketReservation:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            slot = await self._sync_slot(session, guild_id, opener_id)
            if slot is not None:
                model = (
                    None
                    if slot.ticket_id is None
                    else await self._model(session, guild_id, slot.ticket_id)
                )
                return TicketReservation(
                    False, self._record(model) if model is not None else None, model is None
                )
            type_row = await session.scalar(
                select(TicketType).where(
                    TicketType.guild_id == guild_id,
                    TicketType.key == type_key,
                    TicketType.enabled.is_(True),
                )
            )
            if type_row is None:
                raise ValueError("That ticket type is no longer available.")
            model = Ticket(
                guild_id=guild_id,
                opener_id=opener_id,
                type_key=type_key,
                status="provisioning",
                support_role_id=support_role_id,
                operation_marker=uuid4().hex,
                pending_action="create",
                pending_phase="reserved",
                pending_actor=opener_id,
                subject=subject,
                description=description,
                notification_status="pending",
                created_at=datetime.now(UTC),
            )
            session.add(model)
            await session.flush()
            session.add(
                TicketActiveSlot(guild_id=guild_id, opener_id=opener_id, ticket_id=model.id)
            )
            await session.flush()
            return TicketReservation(True, self._record(model))

    async def get(self, guild_id: int, ticket_id: int) -> TicketRecord | None:
        async with self.database.read_session() as session:
            model = await self._model(session, guild_id, ticket_id)
            return self._record(model) if model is not None else None

    async def list_tickets(self, guild_id: int) -> list[TicketRecord]:
        async with self.database.read_session() as session:
            rows = (
                await session.scalars(
                    select(Ticket).where(Ticket.guild_id == guild_id).order_by(Ticket.id)
                )
            ).all()
            return [self._record(row) for row in rows]

    async def get_by_channel(self, channel_id: int) -> TicketRecord | None:
        async with self.database.read_session() as session:
            model = await self._channel_model(session, channel_id)
            return self._record(model) if model is not None else None

    async def patch_ticket(
        self, guild_id: int, ticket_id: int, version: int, **values: Any
    ) -> TicketRecord | None:
        allowed = {
            "pending_phase",
            "header_message_id",
            "notification_status",
            "support_role_id",
            "operation_marker",
        }
        if not values.keys() <= allowed:
            raise ValueError("Invalid ticket metadata update.")
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if model is None or model.version != version or model.status == "deleted":
                return None
            for name, value in values.items():
                setattr(model, name, value)
            model.version += 1
            await session.flush()
            return self._record(model)

    async def attach_channel(
        self, guild_id: int, ticket_id: int, version: int, channel_id: int
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.status != "provisioning"
                or model.channel_id is not None
            ):
                return None
            model.channel_id, model.pending_phase = channel_id, "channel_attached"
            model.version += 1
            await session.flush()
            return self._record(model)

    async def finish_open(
        self, guild_id: int, ticket_id: int, version: int, header_id: int
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.status != "provisioning"
                or model.channel_id is None
            ):
                return None
            model.status, model.header_message_id = "open", header_id
            model.pending_action = model.pending_phase = None
            model.pending_actor = None
            model.pending_phase = "header_update"
            model.subject = model.description = None
            model.version += 1
            await self._event(session, model, "opened", model.opener_id, model.type_key)
            return self._record(model)

    async def fail_reservation(
        self, guild_id: int, ticket_id: int, version: int, *, actor_id: int | None = None
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.status != "provisioning"
                or model.channel_id is not None
                or (actor_id is not None and model.pending_phase != "reserved")
            ):
                return None
            model.status = "failed"
            model.pending_action = model.pending_phase = None
            model.pending_actor = None
            model.subject = model.description = None
            model.version += 1
            await session.flush()
            if actor_id is not None:
                await self._event(
                    session,
                    model,
                    "creation_released",
                    actor_id,
                    "Administrator verified no matching channel.",
                )
            await self._sync_slot(session, guild_id, model.opener_id)
            return self._record(model)

    async def begin_close(
        self, guild_id: int, ticket_id: int, version: int, actor_id: int, reason: str
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.status not in ("open", "claimed")
                or model.pending_action is not None
            ):
                return None
            model.pending_action, model.pending_phase = "close", "reserved"
            model.pending_actor, model.pending_reason = (
                actor_id,
                reason.strip()[:1000] or "Closed by staff.",
            )
            model.version += 1
            await session.flush()
            return self._record(model)

    async def finish_close(
        self, guild_id: int, ticket_id: int, version: int
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.pending_action != "close"
                or model.status not in ("open", "claimed")
            ):
                return None
            model.status, model.closed_at = "closed", datetime.now(UTC)
            model.closed_by, model.close_reason = model.pending_actor, model.pending_reason
            model.pending_action = model.pending_phase = model.pending_reason = None
            model.pending_actor = None
            model.pending_phase = "header_update"
            model.version += 1
            event = await self._event(session, model, "closed", model.closed_by, model.close_reason)
            session.add(
                TicketExport(
                    ticket_id=model.id,
                    guild_id=guild_id,
                    closure_event_id=event.id,
                    attempt=1,
                    status="pending",
                    marker=uuid4().hex,
                )
            )
            await session.flush()
            await self._sync_slot(session, guild_id, model.opener_id)
            return self._record(model)

    async def begin_reopen(
        self, guild_id: int, ticket_id: int, version: int, actor_id: int
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.status != "closed"
                or model.pending_action is not None
            ):
                return None
            if await self._sync_slot(session, guild_id, model.opener_id) is not None:
                return None
            pending = await session.scalar(
                select(TicketExport.id)
                .where(
                    TicketExport.ticket_id == ticket_id, TicketExport.status.in_(_IN_FLIGHT_EXPORT)
                )
                .limit(1)
            )
            if pending is not None:
                return None
            model.pending_action, model.pending_phase, model.pending_actor = (
                "reopen",
                "reserved",
                actor_id,
            )
            model.version += 1
            session.add(
                TicketActiveSlot(guild_id=guild_id, opener_id=model.opener_id, ticket_id=model.id)
            )
            await session.flush()
            return self._record(model)

    async def finish_reopen(
        self, guild_id: int, ticket_id: int, version: int
    ) -> TicketRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if (
                model is None
                or model.version != version
                or model.status != "closed"
                or model.pending_action != "reopen"
            ):
                return None
            actor = model.pending_actor
            model.status = "open"
            model.claimed_by = model.closed_by = None
            model.closed_at = model.close_reason = None
            model.pending_action = model.pending_phase = model.pending_reason = None
            model.pending_actor = None
            model.pending_phase = "header_update"
            model.version += 1
            await self._event(session, model, "reopened", actor)
            return self._record(model)

    async def exports_for_ticket(self, guild_id: int, ticket_id: int) -> list[TicketExportRecord]:
        async with self.database.read_session() as session:
            rows = (
                await session.scalars(
                    select(TicketExport)
                    .where(TicketExport.guild_id == guild_id, TicketExport.ticket_id == ticket_id)
                    .order_by(TicketExport.id)
                )
            ).all()
            return [self._export(row) for row in rows]

    async def set_export_outcome(
        self,
        guild_id: int,
        export_id: int,
        status: str,
        *,
        expected: str | None = None,
        **values: Any,
    ) -> TicketExportRecord | None:
        allowed = {
            "destination_id",
            "capture_boundary",
            "message_count",
            "part_refs",
            "coverage",
            "error",
        }
        if not values.keys() <= allowed or status not in (
            *_IN_FLIGHT_EXPORT,
            "failed",
            "delivered",
        ):
            raise ValueError("Invalid transcript outcome.")
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            row = await session.scalar(
                select(TicketExport).where(
                    TicketExport.guild_id == guild_id, TicketExport.id == export_id
                )
            )
            if (
                row is None
                or row.status not in _IN_FLIGHT_EXPORT
                or (expected is not None and row.status != expected)
            ):
                return None
            changed = row.status != status
            row.status = status
            for name, value in values.items():
                setattr(row, name, value)
            if changed and status in ("failed", "delivered", "ambiguous"):
                model = await self._model(session, guild_id, row.ticket_id)
                if (
                    model is not None
                    and model.status == "closed"
                    and model.pending_action is None
                    and model.pending_phase in (None, "header_update")
                ):
                    model.pending_phase = "header_update"
                    model.version += 1
            await session.flush()
            return self._export(row)

    async def retry_export(self, guild_id: int, ticket_id: int) -> TicketExportRecord | None:
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            model = await self._model(session, guild_id, ticket_id)
            if model is None or model.status != "closed" or model.pending_action is not None:
                return None
            previous = await session.scalar(
                select(TicketExport)
                .where(TicketExport.ticket_id == ticket_id)
                .order_by(TicketExport.id.desc())
                .limit(1)
            )
            if previous is not None and previous.status in _IN_FLIGHT_EXPORT:
                return None
            event = await session.scalar(
                select(TicketEvent)
                .where(TicketEvent.ticket_id == ticket_id, TicketEvent.event == "closed")
                .order_by(TicketEvent.id.desc())
                .limit(1)
            )
            event_id = event.id if event is not None else None
            attempt = (
                previous.attempt + 1
                if previous is not None and previous.closure_event_id == event_id
                else 1
            )
            row = TicketExport(
                ticket_id=ticket_id,
                guild_id=guild_id,
                closure_event_id=event_id,
                attempt=attempt,
                status="pending",
                marker=uuid4().hex,
            )
            session.add(row)
            if model.pending_phase in (None, "header_update"):
                model.pending_phase = "header_update"
                model.version += 1
            await session.flush()
            return self._export(row)

    async def guild_state(self, guild_id: int) -> TicketGuildRecord | None:
        async with self.database.read_session() as session:
            state = await session.get(TicketGuildState, guild_id)
            return self._guild(state) if state is not None else None

    async def begin_panel(
        self, guild_id: int, channel_id: int, marker: str, expected_version: int | None
    ) -> bool:
        async with self.database.unit_of_work(immediate=True) as session:
            state = await self._guard(session, guild_id)
            if state.version - 1 != (expected_version or 0) or state.panel_pending:
                return False
            state.panel_channel_id = channel_id
            state.panel_message_id = None
            state.panel_marker = marker
            state.panel_pending = True
            await session.flush()
            return True

    async def patch_guild(self, guild_id: int, **values: Any) -> TicketGuildRecord:
        allowed = {
            "panel_channel_id",
            "panel_message_id",
            "panel_marker",
            "panel_pending",
            "approved_role_id",
            "approved_log_id",
            "approved_category_id",
            "protected_log_ids",
        }
        if not values.keys() <= allowed:
            raise ValueError("Invalid ticket configuration metadata.")
        async with self.database.unit_of_work(immediate=True) as session:
            state = await self._guard(session, guild_id)
            for name, value in values.items():
                setattr(state, name, value)
            await session.flush()
            return self._guild(state)

    async def ticket_channel_ids(self, guild_id: int) -> frozenset[int]:
        async with self.database.read_session() as session:
            rows = (
                await session.scalars(
                    select(Ticket.channel_id).where(
                        Ticket.guild_id == guild_id, Ticket.channel_id.is_not(None)
                    )
                )
            ).all()
            return frozenset(row for row in rows if row is not None)

    async def protected_channel_ids(self, guild_id: int) -> frozenset[int]:
        async with self.database.read_session() as session:
            channels = (
                await session.scalars(
                    select(Ticket.channel_id).where(
                        Ticket.guild_id == guild_id, Ticket.channel_id.is_not(None)
                    )
                )
            ).all()
            logs = (
                await session.scalars(
                    select(TicketExport.destination_id).where(
                        TicketExport.guild_id == guild_id, TicketExport.destination_id.is_not(None)
                    )
                )
            ).all()
            state = await session.get(TicketGuildState, guild_id)
            result = {row for row in (*channels, *logs) if row is not None}
            if state is not None:
                result.update(state.protected_log_ids or [])
                if state.approved_log_id is not None:
                    result.add(state.approved_log_id)
            return frozenset(result)

    async def approve_access(
        self,
        guild_id: int,
        role_id: int,
        log_id: int,
        category_id: int,
        historical_logs: list[int],
        ticket_ids: list[int],
    ) -> TicketGuildRecord:
        async with self.database.unit_of_work(immediate=True) as session:
            state = await self._guard(session, guild_id)
            rows = (
                await session.scalars(
                    select(Ticket).where(
                        Ticket.guild_id == guild_id, Ticket.status.not_in(("deleted", "failed"))
                    )
                )
            ).all()
            if {row.id for row in rows} != set(ticket_ids) or any(
                row.pending_action is not None for row in rows
            ):
                raise ValueError("Ticket state changed during the access review. Retry.")
            for row in rows:
                row.support_role_id = role_id
                row.version += 1
            state.approved_role_id, state.approved_log_id, state.approved_category_id = (
                role_id,
                log_id,
                category_id,
            )
            state.protected_log_ids = sorted(
                set(historical_logs) | set(state.protected_log_ids or ()) | {log_id}
            )
            await session.flush()
            return self._guild(state)

    async def create(
        self, guild_id: int, channel_id: int, opener_id: int, type_key: str
    ) -> TicketRecord:
        # Compatibility for pre-V2 tests/imports. Live creation is replaced by reserve/attach/finish.
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, guild_id)
            if await self._sync_slot(session, guild_id, opener_id) is not None:
                raise ValueError("The member already has an active ticket.")
            model = Ticket(
                guild_id=guild_id,
                channel_id=channel_id,
                opener_id=opener_id,
                type_key=type_key,
                status="open",
                created_at=datetime.now(UTC),
            )
            session.add(model)
            await session.flush()
            session.add(
                TicketActiveSlot(guild_id=guild_id, opener_id=opener_id, ticket_id=model.id)
            )
            await self._event(session, model, "opened", opener_id, type_key)
            return self._record(model)

    async def set_state(
        self, channel_id: int, status: str, actor_id: int | None, detail: str | None = None
    ) -> TicketRecord | None:
        initial = await self.get_by_channel(channel_id)
        if initial is None:
            return None
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, initial.guild_id)
            model = await self._model(session, initial.guild_id, initial.id)
            if model is None or model.pending_action is not None:
                return None
            if status == "claimed":
                if model.status not in ("open", "claimed") or actor_id == model.opener_id:
                    return None
                if model.claimed_by is not None:
                    return self._record(model)
                model.claimed_by = actor_id
                if model.header_message_id is not None:
                    model.pending_phase = "header_update"
            elif status == "closed":
                if model.status not in ("open", "claimed"):
                    return None
                model.closed_by, model.close_reason, model.closed_at = (
                    actor_id,
                    detail,
                    datetime.now(UTC),
                )
            elif status == "open":
                if (
                    model.status != "closed"
                    or await self._sync_slot(session, model.guild_id, model.opener_id) is not None
                ):
                    return None
                model.closed_by = model.claimed_by = None
                model.close_reason = model.closed_at = None
            else:
                return None
            model.status = status
            model.version += 1
            await self._event(session, model, status, actor_id, detail)
            await self._sync_slot(session, model.guild_id, model.opener_id)
            return self._record(model)

    async def mark_deleted(self, channel_id: int) -> TicketRecord | None:
        initial = await self.get_by_channel(channel_id)
        if initial is None:
            return None
        async with self.database.unit_of_work(immediate=True) as session:
            await self._guard(session, initial.guild_id)
            model = await self._model(session, initial.guild_id, initial.id)
            if model is None:
                return None
            if model.status == "deleted":
                return self._record(model)
            model.status = "deleted"
            model.pending_action = model.pending_phase = model.pending_reason = None
            model.pending_actor = None
            model.subject = model.description = None
            model.version += 1
            await self._event(session, model, "deleted", None, "Discord channel was deleted.")
            exports = (
                await session.scalars(
                    select(TicketExport).where(
                        TicketExport.ticket_id == model.id,
                        TicketExport.status.in_(_IN_FLIGHT_EXPORT),
                    )
                )
            ).all()
            for export in exports:
                export.status = "failed"
                export.error = "source_missing"
            await self._sync_slot(session, model.guild_id, model.opener_id)
            return self._record(model)
