from __future__ import annotations

import asyncio
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_TICKET_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ACTIVE = {"provisioning", "open", "claimed"}


@dataclass(frozen=True, slots=True)
class TicketTypeRecord:
    guild_id: int
    key: str
    label: str
    description: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class TicketRecord:
    id: int
    guild_id: int
    channel_id: int | None
    opener_id: int
    type_key: str
    status: str
    claimed_by: int | None
    closed_by: int | None
    close_reason: str | None
    created_at: datetime
    closed_at: datetime | None
    version: int = 0
    header_message_id: int | None = None
    support_role_id: int | None = None
    operation_marker: str | None = None
    pending_action: str | None = None
    pending_phase: str | None = None
    pending_actor: int | None = None
    pending_reason: str | None = None
    subject: str | None = None
    description: str | None = None
    notification_status: str | None = None


@dataclass(frozen=True, slots=True)
class TicketReservation:
    created: bool
    ticket: TicketRecord | None
    conflict: bool = False


@dataclass(frozen=True, slots=True)
class TicketExportRecord:
    id: int
    ticket_id: int
    guild_id: int
    closure_event_id: int | None
    attempt: int
    status: str
    marker: str
    destination_id: int | None
    capture_boundary: int | None
    message_count: int | None
    part_refs: tuple[dict[str, Any], ...]
    coverage: str | None
    error: str | None


@dataclass(frozen=True, slots=True)
class TicketGuildRecord:
    guild_id: int
    version: int
    panel_channel_id: int | None
    panel_message_id: int | None
    panel_marker: str | None
    panel_pending: bool
    approved_role_id: int | None
    approved_log_id: int | None
    approved_category_id: int | None
    protected_log_ids: tuple[int, ...]


class TicketRepository(Protocol):
    async def list_types(
        self, guild_id: int, *, enabled_only: bool = True, session: AsyncSession | None = None
    ) -> list[TicketTypeRecord]: ...

    async def upsert_type(
        self,
        guild_id: int,
        key: str,
        label: str,
        description: str,
        *,
        session: AsyncSession | None = None,
    ) -> TicketTypeRecord: ...

    async def disable_type(
        self, guild_id: int, key: str, *, session: AsyncSession | None = None
    ) -> bool: ...

    async def find_active_for_user(self, guild_id: int, opener_id: int) -> TicketRecord | None: ...

    async def create(
        self, guild_id: int, channel_id: int, opener_id: int, type_key: str
    ) -> TicketRecord: ...

    async def get_by_channel(self, channel_id: int) -> TicketRecord | None: ...

    async def set_state(
        self,
        channel_id: int,
        status: str,
        actor_id: int | None,
        detail: str | None = None,
    ) -> TicketRecord | None: ...

    async def mark_deleted(self, channel_id: int) -> TicketRecord | None: ...


class TicketService:
    def __init__(self, repository: TicketRepository) -> None:
        self.repository = repository
        self._guild_locks: dict[int, asyncio.Lock] = {}

    def guild_lock(self, guild_id: int) -> asyncio.Lock:
        return self._guild_locks.setdefault(guild_id, asyncio.Lock())

    async def list_types(
        self, guild_id: int, *, enabled_only: bool = True, session: AsyncSession | None = None
    ) -> list[TicketTypeRecord]:
        if session is not None:
            return await self.repository.list_types(
                guild_id, enabled_only=enabled_only, session=session
            )
        return await self.repository.list_types(guild_id, enabled_only=enabled_only)

    async def upsert_type(
        self,
        guild_id: int,
        key: str,
        label: str,
        description: str,
        *,
        session: AsyncSession | None = None,
    ) -> TicketTypeRecord:
        normalized_key = key.strip().lower()
        normalized_label = label.strip()
        normalized_description = description.strip()
        if not _TICKET_KEY.fullmatch(normalized_key):
            raise ValueError("Ticket type key must use lowercase letters, numbers, `_` or `-`.")
        if not normalized_label:
            raise ValueError("Ticket type label is required.")
        if not normalized_description:
            raise ValueError("Ticket type description is required.")
        async with self.guild_lock(guild_id) if session is None else nullcontext():
            return await self.repository.upsert_type(
                guild_id,
                normalized_key,
                normalized_label[:80],
                normalized_description[:200],
                session=session,
            )

    async def disable_type(
        self, guild_id: int, key: str, *, session: AsyncSession | None = None
    ) -> bool:
        async with self.guild_lock(guild_id) if session is None else nullcontext():
            return await self.repository.disable_type(
                guild_id, key.strip().lower(), session=session
            )

    async def active_for_user(self, guild_id: int, opener_id: int) -> TicketRecord | None:
        ticket = await self.repository.find_active_for_user(guild_id, opener_id)
        if ticket is not None and ticket.status in _ACTIVE:
            return ticket
        return None

    async def create(
        self, guild_id: int, channel_id: int, opener_id: int, type_key: str
    ) -> TicketRecord:
        return await self.repository.create(guild_id, channel_id, opener_id, type_key)

    async def get_by_channel(self, channel_id: int) -> TicketRecord | None:
        return await self.repository.get_by_channel(channel_id)

    async def claim(self, channel_id: int, actor_id: int) -> TicketRecord | None:
        return await self.repository.set_state(channel_id, "claimed", actor_id)

    async def close(self, channel_id: int, actor_id: int, reason: str) -> TicketRecord | None:
        normalized = reason.strip() or "Closed by staff."
        return await self.repository.set_state(channel_id, "closed", actor_id, normalized[:1000])

    async def reopen(self, channel_id: int, actor_id: int) -> TicketRecord | None:
        return await self.repository.set_state(channel_id, "open", actor_id)

    async def mark_deleted(self, channel_id: int) -> TicketRecord | None:
        return await self.repository.mark_deleted(channel_id)
