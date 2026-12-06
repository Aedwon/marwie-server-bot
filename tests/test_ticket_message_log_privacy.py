from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from marwie_bot.config.resources import ResourceKey
from marwie_bot.features.message_logs.cache import MessageLogCache
from marwie_bot.features.message_logs.cog import MessageLogsCog


@pytest.mark.parametrize(
    "case",
    [
        "known",
        "thread",
        "marker",
        "readable-topic",
        "readable-destination",
        "readable-thread",
        "destination",
        "lookup-failed",
        "normal",
    ],
)
async def test_ticket_sources_and_destinations_fail_closed(tmp_path: Path, case: str) -> None:
    guild = MagicMock(spec=discord.Guild, id=1)
    guild.default_role = MagicMock(spec=discord.Role, id=1)
    src = MagicMock(spec=discord.TextChannel, id=10, category_id=None, topic=None, guild=guild)
    src.type = discord.ChannelType.text
    src.permissions_for.return_value = discord.Permissions(view_channel=True)
    destination = MagicMock(
        spec=discord.TextChannel, id=20, category_id=None, topic=None, guild=guild
    )
    destination.permissions_for.return_value = discord.Permissions.none()
    ids: set[int] = set()
    if case == "known":
        ids.add(10)
    elif case == "thread":
        parent = src
        src = MagicMock(spec=discord.Thread, id=11, parent_id=10, guild=guild)
        src.type = discord.ChannelType.public_thread
        src.parent = parent
        src.is_private = lambda: False
        src.permissions_for.return_value = discord.Permissions(view_channel=True)
        ids.add(10)
    elif case == "marker":
        src.topic = "marwie:ticket:v2:unadopted"
    elif case == "readable-topic":
        src.topic = "Private support ticket"
    elif case == "readable-destination":
        destination.topic = "Private support ticket"
    elif case == "readable-thread":
        parent = src
        parent.topic = "Private support ticket"
        src = MagicMock(spec=discord.Thread, id=11, parent_id=10, guild=guild)
        src.type = discord.ChannelType.public_thread
        src.parent = parent
        src.is_private = lambda: False
        src.permissions_for.return_value = discord.Permissions(view_channel=True)
    elif case == "destination":
        ids.add(20)
    guild.get_channel_or_thread.return_value = src
    guild.get_channel.return_value = destination
    resources = AsyncMock()
    resources.list_for_guild.return_value = [
        SimpleNamespace(key=ResourceKey.MESSAGE_LOG, discord_id=20)
    ]
    features = AsyncMock()
    features.get.return_value = SimpleNamespace(enabled=True, config={})
    protected = AsyncMock(return_value=frozenset(ids))
    if case == "lookup-failed":
        protected.side_effect = RuntimeError("synthetic lookup failure")
    cog = MessageLogsCog(
        MagicMock(spec=commands.Bot),
        resources,
        features,
        MessageLogCache(tmp_path / "cache"),
        protected_channels=protected,
    )
    result = await cog._destination(guild, src.id)
    assert (result is destination) == (case == "normal")
