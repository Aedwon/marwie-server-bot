from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ModerationCaseRecord:
    id: int
    guild_id: int
    action: str
    target_id: int
    moderator_id: int
    reason: str
    created_at: datetime
    expires_at: datetime | None = None
    metadata: dict[str, Any] | None = None
    delivery_status: str = "applied"


@dataclass(frozen=True, slots=True)
class ModerationHistoryPage:
    cases: tuple[ModerationCaseRecord, ...]
    page_index: int
    total_pages: int
    total_cases: int
    page_size: int


class ModerationRepository(Protocol):
    async def create_case(
        self,
        guild_id: int,
        action: str,
        target_id: int,
        moderator_id: int,
        reason: str,
        expires_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
        delivery_status: str = "applied",
    ) -> ModerationCaseRecord: ...

    async def update_delivery_status(
        self,
        case_id: int,
        delivery_status: str,
        *,
        metadata_patch: dict[str, Any] | None = None,
    ) -> ModerationCaseRecord | None: ...

    async def list_history(
        self,
        guild_id: int,
        target_id: int,
        limit: int,
    ) -> list[ModerationCaseRecord]: ...

    async def count_history(
        self,
        guild_id: int,
        target_id: int,
    ) -> int: ...

    async def list_history_page(
        self,
        guild_id: int,
        target_id: int,
        *,
        limit: int,
        offset: int,
    ) -> list[ModerationCaseRecord]: ...


class ModerationService:
    def __init__(self, repository: ModerationRepository) -> None:
        self.repository = repository

    async def create_case(
        self,
        guild_id: int,
        action: str,
        target_id: int,
        moderator_id: int,
        reason: str,
        *,
        expires_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
        delivery_status: str = "applied",
    ) -> ModerationCaseRecord:
        normalized_reason = reason.strip()
        if not normalized_reason:
            raise ValueError("A moderation reason is required.")
        return await self.repository.create_case(
            guild_id,
            action,
            target_id,
            moderator_id,
            normalized_reason,
            expires_at,
            metadata,
            delivery_status,
        )

    async def finalize_case(
        self,
        case_id: int,
        delivery_status: str,
        *,
        metadata_patch: dict[str, Any] | None = None,
    ) -> ModerationCaseRecord | None:
        return await self.repository.update_delivery_status(
            case_id, delivery_status, metadata_patch=metadata_patch
        )

    async def warn(
        self, guild_id: int, target_id: int, moderator_id: int, reason: str
    ) -> ModerationCaseRecord:
        return await self.create_case(guild_id, "warn", target_id, moderator_id, reason)

    async def history(
        self,
        guild_id: int,
        target_id: int,
        limit: int = 10,
    ) -> list[ModerationCaseRecord]:
        bounded_limit = max(1, min(limit, 25))
        return await self.repository.list_history(guild_id, target_id, bounded_limit)

    async def history_page(
        self,
        guild_id: int,
        target_id: int,
        *,
        page_index: int = 0,
        page_size: int = 5,
    ) -> ModerationHistoryPage:
        """Return one clamped page of moderation history for a member."""
        if page_size < 1:
            raise ValueError("page_size must be at least 1.")
        total_cases = await self.repository.count_history(guild_id, target_id)
        total_pages = max(1, (total_cases + page_size - 1) // page_size)
        resolved_page = max(0, min(page_index, total_pages - 1))
        if total_cases == 0:
            return ModerationHistoryPage(
                cases=(),
                page_index=0,
                total_pages=1,
                total_cases=0,
                page_size=page_size,
            )
        cases = await self.repository.list_history_page(
            guild_id,
            target_id,
            limit=page_size,
            offset=resolved_page * page_size,
        )
        return ModerationHistoryPage(
            cases=tuple(cases),
            page_index=resolved_page,
            total_pages=total_pages,
            total_cases=total_cases,
            page_size=page_size,
        )
