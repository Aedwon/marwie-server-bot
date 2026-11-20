from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from marwie_bot.db.models import ShowcaseSpotlight
from marwie_bot.db.session import Database
from marwie_bot.db.types import utc_now


@dataclass(frozen=True, slots=True)
class SpotlightRecord:
    id: int
    guild_id: int
    thread_id: int
    posted_message_id: int | None
    selected_by: int


class SQLAlchemyShowcaseRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def spotlighted_thread_ids(self, guild_id: int) -> set[int]:
        async with self.database.read_session() as session:
            rows = (
                (
                    await session.execute(
                        select(ShowcaseSpotlight.thread_id).where(
                            ShowcaseSpotlight.guild_id == guild_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            return {int(value) for value in rows}

    @staticmethod
    def _record(model: ShowcaseSpotlight) -> SpotlightRecord:
        return SpotlightRecord(
            model.id, model.guild_id, model.thread_id, model.posted_message_id, model.selected_by
        )

    async def reserve(
        self, guild_id: int, thread_id: int, selected_by: int
    ) -> SpotlightRecord | None:
        return await self.create(guild_id, thread_id, selected_by, None)

    async def create(
        self,
        guild_id: int,
        thread_id: int,
        selected_by: int,
        posted_message_id: int | None,
    ) -> SpotlightRecord | None:
        try:
            async with self.database.unit_of_work() as session:
                model = ShowcaseSpotlight(
                    guild_id=guild_id,
                    thread_id=thread_id,
                    selected_by=selected_by,
                    posted_message_id=posted_message_id,
                    created_at=utc_now(),
                )
                session.add(model)
                await session.flush()
                return self._record(model)
        except IntegrityError:
            if thread_id not in await self.spotlighted_thread_ids(guild_id):
                raise
            return None

    async def release_reservation(self, reservation_id: int) -> None:
        async with self.database.unit_of_work() as session:
            await session.execute(
                delete(ShowcaseSpotlight).where(
                    ShowcaseSpotlight.id == reservation_id,
                    ShowcaseSpotlight.posted_message_id.is_(None),
                )
            )

    async def attach_message(
        self, spotlight_id: int, posted_message_id: int
    ) -> SpotlightRecord | None:
        async with self.database.unit_of_work() as session:
            model = await session.get(ShowcaseSpotlight, spotlight_id)
            if model is None:
                return None
            model.posted_message_id = posted_message_id
            await session.flush()
            return self._record(model)
