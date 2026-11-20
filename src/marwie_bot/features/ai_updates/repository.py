from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.models import AIUpdateItem, AIUpdateSource
from marwie_bot.db.session import Database
from marwie_bot.db.types import utc_now
from marwie_bot.features.ai_updates.service import FeedItem

MAX_DELIVERY_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class AISourceRecord:
    id: int
    guild_id: int
    name: str
    url: str
    category: str
    enabled: bool
    last_checked_at: datetime | None
    last_error_at: datetime | None = None
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class AIItemRecord:
    id: int
    guild_id: int
    source_id: int
    title: str
    url: str
    published_at: datetime | None
    delivery_status: str = "pending"
    delivery_attempts: int = 0
    last_error: str | None = None


class SQLAlchemyAIUpdatesRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _source(model: AIUpdateSource) -> AISourceRecord:
        return AISourceRecord(
            model.id,
            model.guild_id,
            model.name,
            model.url,
            model.category,
            model.enabled,
            model.last_checked_at,
            model.last_error_at,
            model.last_error,
        )

    @staticmethod
    def _item(model: AIUpdateItem) -> AIItemRecord:
        return AIItemRecord(
            model.id,
            model.guild_id,
            model.source_id,
            model.title,
            model.url,
            model.published_at,
            model.delivery_status,
            model.delivery_attempts,
            model.last_error,
        )

    async def add_source(
        self,
        guild_id: int,
        name: str,
        url: str,
        category: str,
        *,
        session: AsyncSession | None = None,
    ) -> AISourceRecord:
        async with (
            self.database.unit_of_work() if session is None else nullcontext(session)
        ) as active_session:
            existing = (
                await active_session.execute(
                    select(AIUpdateSource).where(
                        AIUpdateSource.guild_id == guild_id,
                        AIUpdateSource.url == url,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.name = name
                existing.category = category
                existing.enabled = True
                await active_session.flush()
                return self._source(existing)
            model = AIUpdateSource(
                guild_id=guild_id,
                name=name,
                url=url,
                category=category,
                enabled=True,
            )
            active_session.add(model)
            await active_session.flush()
            return self._source(model)

    async def update_source(
        self,
        guild_id: int,
        source_id: int,
        name: str,
        url: str,
        category: str,
        *,
        session: AsyncSession | None = None,
    ) -> AISourceRecord | None:
        async with (
            self.database.unit_of_work() if session is None else nullcontext(session)
        ) as active_session:
            model = await active_session.get(AIUpdateSource, source_id)
            if model is None or model.guild_id != guild_id:
                return None
            duplicate = (
                await active_session.execute(
                    select(AIUpdateSource.id).where(
                        AIUpdateSource.guild_id == guild_id,
                        AIUpdateSource.url == url,
                        AIUpdateSource.id != source_id,
                    )
                )
            ).scalar_one_or_none()
            if duplicate is not None:
                raise ValueError("Another AI source already uses that URL.")
            model.name = name
            model.url = url
            model.category = category
            model.enabled = True
            await active_session.flush()
            return self._source(model)

    async def list_sources(
        self,
        guild_id: int | None = None,
        *,
        enabled_only: bool = False,
        session: AsyncSession | None = None,
    ) -> list[AISourceRecord]:
        async with (
            self.database.session() if session is None else nullcontext(session)
        ) as active_session:
            statement = select(AIUpdateSource)
            if guild_id is not None:
                statement = statement.where(AIUpdateSource.guild_id == guild_id)
            if enabled_only:
                statement = statement.where(AIUpdateSource.enabled.is_(True))
            statement = statement.order_by(AIUpdateSource.guild_id, AIUpdateSource.name)
            models = (await active_session.execute(statement)).scalars().all()
            return [self._source(model) for model in models]

    async def existing_dedupe_keys(
        self,
        guild_id: int,
        dedupe_keys: list[str] | tuple[str, ...],
        *,
        max_attempts: int = MAX_DELIVERY_ATTEMPTS,
    ) -> set[str]:
        if not dedupe_keys:
            return set()
        async with self.database.session() as session:
            rows = (
                await session.execute(
                    select(AIUpdateItem.dedupe_key).where(
                        AIUpdateItem.guild_id == guild_id,
                        AIUpdateItem.dedupe_key.in_(dedupe_keys),
                        or_(
                            AIUpdateItem.delivery_status.in_(
                                ("posted", "sending", "interrupted", "legacy_unposted")
                            ),
                            and_(
                                AIUpdateItem.delivery_status == "failed",
                                AIUpdateItem.delivery_attempts >= max_attempts,
                            ),
                        ),
                    )
                )
            ).scalars()
            return set(rows)

    async def disable_source(
        self, guild_id: int, source_id: int, *, session: AsyncSession | None = None
    ) -> bool:
        async with (
            self.database.unit_of_work() if session is None else nullcontext(session)
        ) as active_session:
            model = await active_session.get(AIUpdateSource, source_id)
            if model is None or model.guild_id != guild_id:
                return False
            model.enabled = False
            await active_session.flush()
            return True

    async def mark_checked(self, source_id: int, *, now: datetime | None = None) -> None:
        async with self.database.session() as session:
            model = await session.get(AIUpdateSource, source_id)
            if model is not None:
                model.last_checked_at = now or utc_now()
                model.last_error_at = None
                model.last_error = None
                await session.commit()

    async def record_fetch_error(
        self, source_id: int, error_text: str, *, now: datetime | None = None
    ) -> None:
        async with self.database.session() as session:
            model = await session.get(AIUpdateSource, source_id)
            if model is not None:
                model.last_error_at = now or utc_now()
                model.last_error = error_text.strip()[:2000] or "Feed fetch failed"
                await session.commit()

    async def store_item(
        self,
        source: AISourceRecord,
        item: FeedItem,
        *,
        max_attempts: int = MAX_DELIVERY_ATTEMPTS,
    ) -> AIItemRecord | None:
        async with self.database.session() as session:
            existing = (
                await session.execute(
                    select(AIUpdateItem).where(
                        AIUpdateItem.guild_id == source.guild_id,
                        AIUpdateItem.dedupe_key == item.dedupe_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.delivery_status == "pending" or (
                    existing.delivery_status == "failed"
                    and existing.delivery_attempts < max_attempts
                ):
                    return self._item(existing)
                return None
            model = AIUpdateItem(
                guild_id=source.guild_id,
                source_id=source.id,
                dedupe_key=item.dedupe_key,
                title=item.title,
                url=item.url,
                published_at=item.published_at,
                delivery_status="pending",
                delivery_attempts=0,
                last_error=None,
                created_at=utc_now(),
            )
            session.add(model)
            await session.commit()
            await session.refresh(model)
            return self._item(model)

    async def list_retryable_items(
        self, source_id: int, *, max_attempts: int = MAX_DELIVERY_ATTEMPTS
    ) -> list[AIItemRecord]:
        async with self.database.session() as session:
            statement = (
                select(AIUpdateItem)
                .where(
                    AIUpdateItem.source_id == source_id,
                    or_(
                        AIUpdateItem.delivery_status == "pending",
                        and_(
                            AIUpdateItem.delivery_status == "failed",
                            AIUpdateItem.delivery_attempts < max_attempts,
                        ),
                    ),
                )
                .order_by(AIUpdateItem.id)
            )
            return [self._item(model) for model in await session.scalars(statement)]

    async def claim_for_delivery(
        self, item_id: int, *, max_attempts: int = MAX_DELIVERY_ATTEMPTS
    ) -> bool:
        async with self.database.unit_of_work() as session:
            result = await session.execute(
                update(AIUpdateItem)
                .where(
                    AIUpdateItem.id == item_id,
                    AIUpdateItem.delivery_status.in_(("pending", "failed")),
                    AIUpdateItem.delivery_attempts < max_attempts,
                )
                .values(
                    delivery_status="sending",
                    delivery_attempts=AIUpdateItem.delivery_attempts + 1,
                )
            )
            return cast(CursorResult[tuple[()]], result).rowcount == 1

    async def mark_posted(self, item_id: int, message_id: int) -> None:
        async with self.database.session() as session:
            model = await session.get(AIUpdateItem, item_id)
            if model is not None:
                model.posted_message_id = message_id
                if model.delivery_status != "sending":
                    model.delivery_attempts += 1
                model.delivery_status = "posted"
                model.last_error = None
                await session.commit()

    async def mark_delivery_failed(self, item_id: int, error_text: str) -> AIItemRecord | None:
        return await self._mark_delivery_error(
            item_id, "failed", error_text.strip()[:2000] or "Delivery failed"
        )

    async def mark_delivery_interrupted(self, item_id: int, error_text: str) -> AIItemRecord | None:
        return await self._mark_delivery_error(
            item_id, "interrupted", error_text.strip()[:2000] or "Ambiguous delivery error"
        )

    async def _mark_delivery_error(
        self, item_id: int, status: str, error_text: str
    ) -> AIItemRecord | None:
        async with self.database.session() as session:
            model = await session.get(AIUpdateItem, item_id)
            if model is None:
                return None
            if model.delivery_status != "sending":
                model.delivery_attempts += 1
            model.delivery_status = status
            model.last_error = error_text
            await session.commit()
            return self._item(model)
