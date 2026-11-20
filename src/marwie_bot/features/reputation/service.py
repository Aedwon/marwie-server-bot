from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class ReputationProfile:
    guild_id: int
    user_id: int
    points: int
    rank: int
    event_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class RankedEntry:
    rank: int
    user_id: int
    points: int


class ReputationRepository(Protocol):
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
    ) -> int: ...

    async def total(self, guild_id: int, user_id: int) -> int: ...

    async def leaderboard(
        self,
        guild_id: int,
        limit: int | None = None,
        *,
        offset: int = 0,
    ) -> list[tuple[int, int]]: ...

    async def count_ranked(self, guild_id: int) -> int: ...

    async def quiz_answer_stats(self, guild_id: int, user_id: int) -> tuple[int, int]: ...

    async def rank(self, guild_id: int, user_id: int) -> int: ...

    async def event_counts(self, guild_id: int, user_id: int) -> dict[str, int]: ...

    async def has_recent_event(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        since: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> bool: ...


class ReputationService:
    def __init__(self, repository: ReputationRepository) -> None:
        self.repository = repository
        self._message_locks: dict[tuple[int, int], asyncio.Lock] = {}

    async def award(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        points: int,
        *,
        actor_id: int | None = None,
        source_ref: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        if points == 0 or points < -1000 or points > 1000:
            raise ValueError("Reputation points must be between -1000 and 1000 and cannot be zero.")
        normalized_kind = kind.strip().lower().replace(" ", "_")[:50]
        if not normalized_kind:
            raise ValueError("A reputation event kind is required.")
        return await self.repository.add_event(
            guild_id,
            user_id,
            normalized_kind,
            points,
            actor_id,
            source_ref,
            session=session,
        )

    async def award_message(self, guild_id: int, user_id: int, source_ref: str) -> int | None:
        lock = self._message_locks.setdefault((guild_id, user_id), asyncio.Lock())
        async with lock:
            since = datetime.now(UTC) - timedelta(minutes=10)
            if await self.repository.has_recent_event(
                guild_id, user_id, "community_message", since
            ):
                return None
            return await self.award(
                guild_id,
                user_id,
                "community_message",
                1,
                source_ref=source_ref,
            )

    async def profile(self, guild_id: int, user_id: int) -> ReputationProfile:
        return ReputationProfile(
            guild_id=guild_id,
            user_id=user_id,
            points=await self.repository.total(guild_id, user_id),
            rank=await self.repository.rank(guild_id, user_id),
            event_counts=await self.repository.event_counts(guild_id, user_id),
        )

    async def leaderboard(self, guild_id: int, limit: int = 10) -> list[tuple[int, int]]:
        return await self.repository.leaderboard(guild_id, max(1, min(limit, 25)))

    async def ranked_leaderboard(self, guild_id: int) -> list[RankedEntry]:
        """Return the guild leaderboard with standard competition ranking (1, 1, 3 on ties)."""
        rows = await self.repository.leaderboard(guild_id, limit=None)
        entries: list[RankedEntry] = []
        current_rank = 0
        previous_points: int | None = None
        for position, (user_id, points) in enumerate(rows, start=1):
            if previous_points is None or points != previous_points:
                current_rank = position
                previous_points = points
            entries.append(RankedEntry(rank=current_rank, user_id=user_id, points=points))
        return entries

    async def quiz_stats(self, guild_id: int, user_id: int) -> tuple[int, int]:
        """Return (correct_count, total_count) of quiz answers for a guild member."""
        return await self.repository.quiz_answer_stats(guild_id, user_id)
