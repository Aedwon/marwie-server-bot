from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from marwie_bot.features.control_plane.executor import ActionRejected, ControlActionExecutor


async def test_control_refresh_delegates_to_shared_ticket_operation() -> None:
    callback = AsyncMock(return_value={"channel_id": 10, "message_id": 20})
    executor = cast(
        ControlActionExecutor, SimpleNamespace(ticket_panel_refresh_getter=lambda: callback)
    )
    guild = MagicMock(spec=discord.Guild, id=1)
    assert await ControlActionExecutor._refresh_ticket_panel(executor, guild) == {
        "channel_id": 10,
        "message_id": 20,
    }
    callback.assert_awaited_once_with(guild)


async def test_control_refresh_fails_closed_without_shared_operation() -> None:
    executor = cast(ControlActionExecutor, SimpleNamespace(ticket_panel_refresh_getter=None))
    with pytest.raises(ActionRejected, match="unavailable"):
        await ControlActionExecutor._refresh_ticket_panel(
            executor, cast(Any, MagicMock(spec=discord.Guild))
        )


async def test_control_authorization_does_not_reuse_cached_membership() -> None:
    guild = MagicMock(spec=discord.Guild, id=1)
    cached = MagicMock(spec=discord.Member, id=20)
    fresh = MagicMock(spec=discord.Member, id=20)
    guild.get_member.return_value = cached
    guild.fetch_member = AsyncMock(return_value=fresh)
    executor = cast(ControlActionExecutor, SimpleNamespace())
    assert await ControlActionExecutor._actor(executor, guild, 20) is fresh
    guild.fetch_member.assert_awaited_once_with(20)
