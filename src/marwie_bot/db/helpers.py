from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.models import Guild


async def ensure_guild(session: AsyncSession, guild_id: int) -> None:
    """Idempotently ensure a Guild parent row exists inside the caller's session."""
    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""

    if dialect_name == "sqlite":
        await session.execute(
            sqlite_insert(Guild)
            .values(guild_id=guild_id)
            .on_conflict_do_nothing(index_elements=[Guild.guild_id])
        )
        return

    if dialect_name == "postgresql":
        await session.execute(
            postgresql_insert(Guild)
            .values(guild_id=guild_id)
            .on_conflict_do_nothing(index_elements=[Guild.guild_id])
        )
        return

    if await session.get(Guild, guild_id) is None:
        try:
            async with session.begin_nested():
                session.add(Guild(guild_id=guild_id))
                await session.flush()
        except IntegrityError:
            pass
