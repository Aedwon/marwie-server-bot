from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import pytest

from marwie_bot.features.reputation.service import ReputationService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class FakeReputation:
    def __init__(self) -> None:
        self.points = 0
        self.recent = False

    async def add_event(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        points: int,
        actor_id: int | None,
        source_ref: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        del guild_id, user_id, kind, actor_id, source_ref, session
        self.points += points
        return self.points

    async def total(self, guild_id: int, user_id: int) -> int:
        return self.points

    async def leaderboard(
        self,
        guild_id: int,
        limit: int | None = None,
        *,
        offset: int = 0,
    ) -> list[tuple[int, int]]:
        rows = [(2, self.points)] if self.points else []
        sliced = rows[offset:] if offset > 0 else rows
        return sliced[:limit] if limit is not None else sliced

    async def count_ranked(self, guild_id: int) -> int:
        return 1 if self.points else 0

    async def quiz_answer_stats(self, guild_id: int, user_id: int) -> tuple[int, int]:
        return (0, 0)

    async def rank(self, guild_id: int, user_id: int) -> int:
        return 1

    async def event_counts(self, guild_id: int, user_id: int) -> dict[str, int]:
        return {}

    async def has_recent_event(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        since: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        del guild_id, user_id, kind, since, session
        return self.recent


async def test_award_rejects_zero() -> None:
    service = ReputationService(FakeReputation())
    with pytest.raises(ValueError, match="cannot be zero"):
        await service.award(1, 2, "staff", 0)


async def test_message_award_is_rate_limited() -> None:
    repo = FakeReputation()
    service = ReputationService(repo)
    assert await service.award_message(1, 2, "message:1") == 1
    repo.recent = True
    assert await service.award_message(1, 2, "message:2") is None
