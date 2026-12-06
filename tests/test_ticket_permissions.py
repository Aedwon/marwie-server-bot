from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from marwie_bot.config.resources import RESOURCE_TYPES, ResourceKey, ResourceType
from marwie_bot.features.configuration.service import ResourceService
from marwie_bot.features.tickets.cog import TicketsCog
from marwie_bot.features.tickets.permissions import (
    TicketAccessError,
    TicketPrivacy,
    is_staff,
    is_ticket_topic,
    private_overwrites,
    verify_log_access,
    verify_ticket_access,
)


def _objects() -> tuple[MagicMock, MagicMock, MagicMock, MagicMock, MagicMock]:
    guild = MagicMock(spec=discord.Guild, id=1)
    default = MagicMock(spec=discord.Role, id=1, guild=guild)
    role = MagicMock(spec=discord.Role, id=2, guild=guild)
    opener = MagicMock(spec=discord.Member, id=3, guild=guild)
    bot = MagicMock(spec=discord.Member, id=4, guild=guild)
    guild.default_role = default
    opener.guild_permissions = discord.Permissions.none()
    opener.roles = []
    role.mentionable = True
    return guild, default, role, opener, bot


def test_ticket_acl_is_explicit_and_blocks_ordinary_permission_expansion() -> None:
    guild, default, role, opener, bot = _objects()
    acl = private_overwrites(guild, role, opener.id, bot)
    by_id = {key.id: value for key, value in acl.items()}
    assert set(by_id) == {default.id, role.id, opener.id, bot.id}
    assert by_id[default.id].view_channel is False
    for subject in (role, opener):
        overwrite = by_id[subject.id]
        assert overwrite.view_channel is True
        assert overwrite.send_messages is True
        assert overwrite.read_message_history is True
        assert overwrite.create_private_threads is False
        assert overwrite.create_public_threads is False
        assert overwrite.manage_webhooks is False
        assert overwrite.manage_roles is False
    closed = private_overwrites(guild, role, opener.id, bot, closed=True)
    by_id = {key.id: value for key, value in closed.items()}
    assert by_id[opener.id].view_channel is False
    assert by_id[opener.id].send_messages is False


def test_staff_authority_is_current_role_or_administrator() -> None:
    guild, _, role, opener, _ = _objects()
    opener.guild_permissions = discord.Permissions(manage_channels=True, moderate_members=True)
    assert not is_staff(opener, role.id, guild.id)
    opener.roles = [role]
    assert is_staff(opener, role.id, guild.id)
    opener.roles = []
    opener.guild_permissions = discord.Permissions(administrator=True)
    assert is_staff(opener, role.id, guild.id)


def test_log_rejects_unrelated_grants_even_with_everyone_denied() -> None:
    guild, default, role, opener, bot = _objects()
    channel = MagicMock(spec=discord.TextChannel, guild=guild)
    channel.overwrites = {
        default: discord.PermissionOverwrite(view_channel=False),
        role: discord.PermissionOverwrite(view_channel=True, read_message_history=True),
        bot: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True
        ),
    }
    channel.permissions_for.side_effect = lambda target: (
        discord.Permissions.none() if target.id == default.id else discord.Permissions.all()
    )
    verify_log_access(channel, guild, role, bot)
    channel.overwrites[opener] = discord.PermissionOverwrite(view_channel=True)
    with pytest.raises(TicketAccessError, match="unrelated"):
        verify_log_access(channel, guild, role, bot)


def test_ticket_access_checks_opener_deny_and_foreign_role_grants() -> None:
    guild, default, role, opener, bot = _objects()
    channel = MagicMock(spec=discord.TextChannel, guild=guild)
    channel.overwrites = private_overwrites(guild, role, opener.id, bot, closed=True)
    channel.permissions_for.side_effect = lambda target: (
        discord.Permissions.none()
        if target.id in (default.id, opener.id)
        else discord.Permissions.all()
    )
    verify_ticket_access(channel, guild, role, bot, opener.id, closed=True, opener=opener)
    channel.overwrites = private_overwrites(guild, role, opener.id, bot)
    with pytest.raises(TicketAccessError, match="opener"):
        verify_ticket_access(channel, guild, role, bot, opener.id, closed=True, opener=opener)
    channel.overwrites[discord.Object(80, type=discord.Role)] = discord.PermissionOverwrite(
        view_channel=True
    )
    with pytest.raises(TicketAccessError, match="unrelated"):
        verify_ticket_access(channel, guild, role, bot, opener.id, closed=False, opener=opener)


async def test_support_role_mapping_rejects_everyone() -> None:
    assert RESOURCE_TYPES[ResourceKey.TICKET_SUPPORT_ROLE] is ResourceType.ROLE
    repository = AsyncMock()
    service = ResourceService(repository)
    with pytest.raises(ValueError, match="everyone"):
        await service.set_resource(1, ResourceKey.TICKET_SUPPORT_ROLE, ResourceType.ROLE, 1, 4)
    repository.set.assert_not_awaited()


def test_ticket_marker_is_protected_even_before_adoption() -> None:
    assert is_ticket_topic("marwie:ticket:v2:abc")
    assert is_ticket_topic("Private support ticket")
    assert not is_ticket_topic(None)
    assert not is_ticket_topic("ordinary channel")


async def test_mapping_change_uses_same_guild_lock_as_ticket_workflow() -> None:
    lock = asyncio.Lock()
    repository = AsyncMock()
    resources = ResourceService(repository, ticket_lock=lambda guild_id: lock)
    async with lock:
        task = asyncio.create_task(
            resources.set_resource(1, ResourceKey.TICKET_SUPPORT_ROLE, ResourceType.ROLE, 2, 3)
        )
        await asyncio.sleep(0)
        repository.set.assert_not_awaited()
    await task
    repository.set.assert_awaited_once()


async def test_read_only_blocks_legacy_intake_and_staff_controls_before_io() -> None:
    bot = MagicMock(spec=commands.Bot)
    bot.settings = SimpleNamespace(cutover_read_only=True)
    tickets, resources, features = AsyncMock(), AsyncMock(), AsyncMock()
    cog = TicketsCog(bot, tickets, resources, features)
    action = MagicMock(spec=discord.Interaction)
    action.response.send_message = AsyncMock()
    await cog.create_ticket(action, "general")
    await cog.claim_ticket(action)
    await cog.close_ticket(action, "done")
    await cog.reopen_ticket(action)
    assert action.response.send_message.await_count == 4
    assert tickets.mock_calls == []
    assert resources.mock_calls == []
    assert features.mock_calls == []


async def test_administrator_recheck_uses_current_role_permissions() -> None:
    guild = MagicMock(spec=discord.Guild, id=1, owner_id=99)
    member = MagicMock(spec=discord.Member, id=2, guild=guild)
    member.roles = [MagicMock(spec=discord.Role, id=5)]
    member.guild_permissions = discord.Permissions.all()
    role = MagicMock(spec=discord.Role, id=5, permissions=discord.Permissions.none())
    guild.fetch_roles = AsyncMock(return_value=[role])
    assert not await TicketPrivacy.administrator(guild, member)
    role.permissions = discord.Permissions(administrator=True)
    assert await TicketPrivacy.administrator(guild, member)


def test_timed_out_opener_does_not_block_verification_of_open_ticket() -> None:
    guild, default, role, opener, bot = _objects()
    opener.is_timed_out.return_value = True
    channel = MagicMock(spec=discord.TextChannel, guild=guild)
    channel.overwrites = private_overwrites(guild, role, opener.id, bot)
    channel.permissions_for.side_effect = lambda target: (
        discord.Permissions.none()
        if target.id == default.id
        else discord.Permissions(view_channel=True, read_message_history=True)
        if target.id == opener.id
        else discord.Permissions.all()
    )
    verify_ticket_access(channel, guild, role, bot, opener.id, closed=False, opener=opener)
    opener.is_timed_out.return_value = False
    with pytest.raises(TicketAccessError, match="effective"):
        verify_ticket_access(channel, guild, role, bot, opener.id, closed=False, opener=opener)


def test_creation_preflight_checks_explicit_overwrite_bits() -> None:
    from marwie_bot.features.tickets.permissions import verify_create_overwrites

    guild, _, role, opener, bot = _objects()
    category = MagicMock(spec=discord.CategoryChannel, guild=guild)
    bot.guild_permissions = discord.Permissions.none()
    category.permissions_for.return_value = discord.Permissions(
        manage_channels=True, manage_roles=True, view_channel=True
    )
    with pytest.raises(TicketAccessError, match="overwrites"):
        verify_create_overwrites(category, bot, private_overwrites(guild, role, opener.id, bot))
    category.permissions_for.return_value = discord.Permissions.all()
    verify_create_overwrites(category, bot, private_overwrites(guild, role, opener.id, bot))


async def test_repair_failure_does_not_expose_private_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = MagicMock(spec=commands.Bot)
    bot.settings = SimpleNamespace(cutover_read_only=False)
    ops = MagicMock()
    ops.privacy.member = AsyncMock(return_value=MagicMock(spec=discord.Member))
    ops.privacy.administrator = AsyncMock(return_value=True)
    ops.repair_ticket = AsyncMock(side_effect=RuntimeError("PRIVATE-SYNTHETIC-CLOSE-REASON"))
    cog = TicketsCog(bot, AsyncMock(), AsyncMock(), AsyncMock(), ops)
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = MagicMock(spec=discord.Guild, id=1)
    interaction.user.id = 21
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    callback = cast(Any, TicketsCog.ticket_repair.callback)
    await callback(cog, interaction, "retry", "1", None)
    assert "PRIVATE-SYNTHETIC-CLOSE-REASON" not in caplog.text
    assert "PRIVATE-SYNTHETIC-CLOSE-REASON" not in str(interaction.followup.send.call_args)
    assert "RuntimeError" in caplog.text


async def test_startup_recovery_filters_pending_exports_before_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = MagicMock(spec=discord.Guild, id=1)
    bot = MagicMock(spec=commands.Bot)
    bot.settings = SimpleNamespace(cutover_read_only=False)
    bot.guilds = [guild]
    ops = MagicMock()
    ops.read_only, ops.background_enabled = False, True
    ops.recover_missing = AsyncMock()
    ops.repo.list_tickets = AsyncMock(
        return_value=[
            SimpleNamespace(id=i, status="closed", pending_action=None, pending_phase=None)
            for i in range(1, 52)
        ]
    )
    ops.repo.exports_for_ticket = AsyncMock(
        side_effect=lambda g, i: [SimpleNamespace(status="pending" if i == 51 else "delivered")]
    )
    ops.repo.guild_state = AsyncMock(return_value=None)
    cog = TicketsCog(bot, AsyncMock(), AsyncMock(), AsyncMock(), ops)
    queue = MagicMock()
    monkeypatch.setattr(cog, "_queue_export", queue)
    await cog._recover()
    queue.assert_called_once_with(guild, 51)
