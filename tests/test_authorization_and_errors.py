from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from marwie_bot.bot import MarwieCommandTree
from marwie_bot.shared.authorization import (
    require_bot_permissions,
    require_live_guild_member,
    require_member_permissions,
)
from marwie_bot.shared.confirmations import (
    CommandConfirmationView,
    install_command_confirmations,
)
from marwie_bot.shared.errors import (
    DomainValidationError,
    ExternalDeliveryError,
    PermissionDeniedError,
    ResourceNotConfiguredError,
    UserFacingCommandError,
    build_failure_message,
)


def _make_interaction(
    *,
    user_id: int = 42,
    guild_id: int = 999,
    permissions: discord.Permissions | None = None,
    command_name: str = "purge",
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild_id = guild_id
    interaction.permissions = permissions or discord.Permissions.none()
    interaction.app_permissions = discord.Permissions.all()
    interaction.command = SimpleNamespace(qualified_name=command_name)
    interaction.response = SimpleNamespace(
        is_done=lambda: response_done,
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    interaction.followup = SimpleNamespace(send=AsyncMock())
    prompt_message = SimpleNamespace(edit=AsyncMock())
    interaction.original_response = AsyncMock(return_value=prompt_message)
    return interaction


async def _click_approve(
    view: CommandConfirmationView,
    interaction: discord.Interaction,
) -> None:
    callback: Any = view.approve.callback
    await callback(interaction)


async def _invoke_wrapped_command(
    command: app_commands.Command[Any, Any, Any],
    interaction: discord.Interaction,
) -> None:
    callback: Any = command.callback
    await callback(interaction)


def _make_client() -> MagicMock:
    client = MagicMock(spec=discord.Client)
    client.http = MagicMock()
    client._connection = MagicMock()
    client._connection._command_tree = None
    return client


def test_error_taxonomy_subclasses_and_attributes() -> None:
    assert issubclass(DomainValidationError, UserFacingCommandError)
    assert issubclass(PermissionDeniedError, UserFacingCommandError)
    assert issubclass(ResourceNotConfiguredError, UserFacingCommandError)
    assert issubclass(ExternalDeliveryError, UserFacingCommandError)

    retryable_err = ExternalDeliveryError(
        "Discord delivery failed.",
        stage="discord_send",
        retryable=True,
    )
    assert retryable_err.user_message == "Discord delivery failed."
    assert retryable_err.stage == "discord_send"
    assert retryable_err.retryable is True

    non_retryable_err = ExternalDeliveryError("Fetch failed.", stage="http_fetch")
    assert non_retryable_err.stage == "http_fetch"
    assert non_retryable_err.retryable is False


@pytest.mark.parametrize(
    ("error", "expected_lead"),
    [
        (DomainValidationError("Value must be positive."), "Value must be positive."),
        (PermissionDeniedError("You lack manage_guild."), "You lack manage_guild."),
        (
            ResourceNotConfiguredError("Log channel is not configured."),
            "Log channel is not configured.",
        ),
        (
            ExternalDeliveryError("Could not post message.", stage="discord_post", retryable=True),
            "Could not post message.",
        ),
    ],
)
def test_build_failure_message_preserves_user_facing_subclasses(
    error: UserFacingCommandError,
    expected_lead: str,
) -> None:
    message = build_failure_message(error, "AB12CD34")

    assert expected_lead in message
    assert "`AB12CD34`" in message


def test_build_failure_message_masks_unexpected_exception() -> None:
    error = RuntimeError("postgresql://secret-user:secret-password@db.internal/prod")

    message = build_failure_message(error, "EF56AB78")

    assert "secret-password" not in message
    assert "The command failed unexpectedly." in message
    assert "`EF56AB78`" in message


async def test_command_tree_on_error_uses_build_failure_message_and_logs_reference(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = MarwieCommandTree(_make_client())
    interaction = _make_interaction(user_id=77, guild_id=888, command_name="analytics")

    async def dummy_cb(inter: discord.Interaction) -> None:
        return None

    cmd: app_commands.Command[Any, Any, Any] = app_commands.Command(
        name="analytics",
        description="Test",
        callback=dummy_cb,
    )
    invoke_error = app_commands.CommandInvokeError(
        cmd,
        RuntimeError("internal-connection-token-should-not-leak"),
    )

    with caplog.at_level(logging.ERROR, logger="marwie_bot.bot"):
        await tree.on_error(interaction, invoke_error)

    interaction.response.send_message.assert_awaited_once()
    sent_message = interaction.response.send_message.call_args.args[0]
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    assert "internal-connection-token-should-not-leak" not in sent_message
    assert "The command failed unexpectedly." in sent_message

    ref_match = re.search(r"Error reference: `([0-9A-F]{8})`", sent_message)
    assert ref_match is not None
    error_reference = ref_match.group(1)

    matching_logs = [
        record.getMessage()
        for record in caplog.records
        if "command=analytics" in record.getMessage()
    ]
    assert matching_logs
    log_line = matching_logs[0]
    assert "guild_id=888" in log_line
    assert "user_id=77" in log_line
    assert f"error_reference={error_reference}" in log_line


@pytest.mark.parametrize(
    ("domain_error", "expected_text"),
    [
        (DomainValidationError("Thresholds must increase."), "Thresholds must increase."),
        (PermissionDeniedError("Permission revoked."), "Permission revoked."),
        (ResourceNotConfiguredError("No ticket panel set."), "No ticket panel set."),
        (
            ExternalDeliveryError("Upstream timeout.", stage="webhook", retryable=True),
            "Upstream timeout.",
        ),
    ],
)
async def test_command_tree_on_error_surfaces_user_facing_errors_safely(
    domain_error: UserFacingCommandError,
    expected_text: str,
) -> None:
    tree = MarwieCommandTree(_make_client())
    interaction = _make_interaction(command_name="setup status")

    async def dummy_cb(inter: discord.Interaction) -> None:
        return None

    cmd: app_commands.Command[Any, Any, Any] = app_commands.Command(
        name="status",
        description="Test",
        callback=dummy_cb,
    )
    invoke_error = app_commands.CommandInvokeError(cmd, domain_error)

    await tree.on_error(interaction, invoke_error)

    interaction.response.send_message.assert_awaited_once()
    sent_message = interaction.response.send_message.call_args.args[0]
    assert expected_text in sent_message
    assert re.search(r"Error reference: `[0-9A-F]{8}`", sent_message) is not None
    assert "Traceback" not in sent_message


async def test_command_tree_on_error_handles_check_failures_without_stack_traces(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = MarwieCommandTree(_make_client())

    cases: list[tuple[app_commands.AppCommandError, str]] = [
        (
            app_commands.MissingPermissions(["manage_guild"]),
            "You do not have permission to use this command.",
        ),
        (
            app_commands.BotMissingPermissions(["manage_roles"]),
            "I am missing permissions: `manage_roles`.",
        ),
        (
            app_commands.NoPrivateMessage(),
            "This command can only be used inside a server.",
        ),
        (
            app_commands.CheckFailure("custom check failed"),
            "You do not have permission to use this command.",
        ),
    ]

    with caplog.at_level(logging.ERROR, logger="marwie_bot.bot"):
        for err, expected_fragment in cases:
            interaction = _make_interaction()
            await tree.on_error(interaction, err)
            interaction.response.send_message.assert_awaited_once()
            sent = interaction.response.send_message.call_args.args[0]
            assert expected_fragment in sent
            assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True

    assert not caplog.records


async def test_approval_blocks_execution_when_has_permissions_revoked_after_invocation() -> None:
    tree = app_commands.CommandTree(_make_client())
    executed: list[int] = []

    @tree.command(name="purge", description="Purge records.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def purge(interaction: discord.Interaction) -> None:
        executed.append(interaction.user.id)

    wrapped = install_command_confirmations(tree)
    assert wrapped == 1

    command = tree.get_command("purge")
    assert isinstance(command, app_commands.Command)

    slash_interaction = _make_interaction(
        user_id=42,
        permissions=discord.Permissions(manage_guild=True),
        command_name="purge",
    )
    assert await command._check_can_run(slash_interaction) is True
    await _invoke_wrapped_command(command, slash_interaction)

    view = slash_interaction.response.send_message.call_args.kwargs["view"]
    assert isinstance(view, CommandConfirmationView)

    approve_interaction = _make_interaction(
        user_id=42,
        permissions=discord.Permissions.none(),
        command_name="purge",
    )
    await _click_approve(view, approve_interaction)

    assert executed == []
    assert view.is_finished() is True
    approve_interaction.response.send_message.assert_awaited_once()
    denied_text = approve_interaction.response.send_message.call_args.args[0]
    assert "permission" in denied_text.lower()
    assert approve_interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    prompt_edit: Any = view.message.edit if view.message is not None else None
    assert prompt_edit is not None
    prompt_edit.assert_awaited_once()
    assert prompt_edit.call_args.kwargs["view"] is None


async def test_approval_blocks_execution_when_async_check_fails_or_raises_permission_denied() -> (
    None
):
    tree = app_commands.CommandTree(_make_client())
    executed: list[str] = []
    allow_flag = True
    raise_denied = False

    async def dynamic_async_check(interaction: discord.Interaction) -> bool:
        if raise_denied:
            raise PermissionDeniedError("Live staff role is missing.")
        return allow_flag

    @tree.command(name="action", description="Run privileged action.")
    @app_commands.check(dynamic_async_check)
    async def action(interaction: discord.Interaction) -> None:
        executed.append("ran")

    install_command_confirmations(tree)
    command = tree.get_command("action")
    assert isinstance(command, app_commands.Command)

    # Case 1: async check returns False at approval time
    slash_1 = _make_interaction(user_id=10, command_name="action")
    assert await command._check_can_run(slash_1) is True
    await _invoke_wrapped_command(command, slash_1)
    view_1 = slash_1.response.send_message.call_args.kwargs["view"]
    assert isinstance(view_1, CommandConfirmationView)

    allow_flag = False
    approve_1 = _make_interaction(user_id=10, command_name="action", response_done=True)
    await _click_approve(view_1, approve_1)

    assert executed == []
    assert view_1.is_finished() is True
    approve_1.followup.send.assert_awaited_once()
    assert approve_1.followup.send.call_args.kwargs["ephemeral"] is True
    assert "permission" in approve_1.followup.send.call_args.args[0].lower()

    # Case 2: async check raises PermissionDeniedError at approval time
    allow_flag = True
    slash_2 = _make_interaction(user_id=10, command_name="action")
    assert await command._check_can_run(slash_2) is True
    await _invoke_wrapped_command(command, slash_2)
    view_2 = slash_2.response.send_message.call_args.kwargs["view"]
    assert isinstance(view_2, CommandConfirmationView)

    raise_denied = True
    approve_2 = _make_interaction(user_id=10, command_name="action")
    await _click_approve(view_2, approve_2)

    assert executed == []
    assert view_2.is_finished() is True
    approve_2.response.send_message.assert_awaited_once()
    assert "Live staff role is missing." in approve_2.response.send_message.call_args.args[0]
    assert approve_2.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_approval_blocks_when_parent_group_interaction_check_fails() -> None:
    tree = app_commands.CommandTree(_make_client())
    executed: list[str] = []
    group_allowed = True

    class GuardedGroup(app_commands.Group):
        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            return group_allowed

    group = GuardedGroup(name="admin", description="Admin tools.")

    @group.command(name="reset", description="Reset state.")
    async def reset(interaction: discord.Interaction) -> None:
        executed.append("reset")

    tree.add_command(group)
    install_command_confirmations(tree)

    command = group.get_command("reset")
    assert isinstance(command, app_commands.Command)

    slash_interaction = _make_interaction(user_id=55, command_name="admin reset")
    assert await command._check_can_run(slash_interaction) is True
    await _invoke_wrapped_command(command, slash_interaction)
    view = slash_interaction.response.send_message.call_args.kwargs["view"]
    assert isinstance(view, CommandConfirmationView)

    group_allowed = False
    approve_interaction = _make_interaction(user_id=55, command_name="admin reset")
    await _click_approve(view, approve_interaction)

    assert executed == []
    assert view.is_finished() is True
    approve_interaction.response.send_message.assert_awaited_once()
    assert approve_interaction.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_approval_executes_callback_when_checks_remain_valid() -> None:
    tree = app_commands.CommandTree(_make_client())
    executed: list[discord.Interaction] = []

    async def async_ok(interaction: discord.Interaction) -> bool:
        return interaction.user.id == 42

    @tree.command(name="deploy", description="Deploy panel.")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.check(async_ok)
    async def deploy(interaction: discord.Interaction) -> None:
        executed.append(interaction)

    install_command_confirmations(tree)
    command = tree.get_command("deploy")
    assert isinstance(command, app_commands.Command)

    slash_interaction = _make_interaction(
        user_id=42,
        permissions=discord.Permissions(manage_guild=True),
        command_name="deploy",
    )
    assert await command._check_can_run(slash_interaction) is True
    await _invoke_wrapped_command(command, slash_interaction)
    view = slash_interaction.response.send_message.call_args.kwargs["view"]
    assert isinstance(view, CommandConfirmationView)

    approve_interaction = _make_interaction(
        user_id=42,
        permissions=discord.Permissions(manage_guild=True),
        command_name="deploy",
    )
    await _click_approve(view, approve_interaction)

    assert executed == [approve_interaction]
    assert view.is_finished() is True
    prompt_edit: Any = view.message.edit if view.message is not None else None
    assert prompt_edit is not None
    prompt_edit.assert_awaited_once()
    assert "Approved `/deploy`." in prompt_edit.call_args.kwargs["content"]


def test_require_live_guild_member_present_vs_missing() -> None:
    member = MagicMock(spec=discord.Member)
    guild = MagicMock(spec=discord.Guild)
    guild.get_member.side_effect = lambda uid: member if uid == 100 else None

    assert require_live_guild_member(guild, 100) is member
    with pytest.raises(PermissionDeniedError, match="member"):
        require_live_guild_member(guild, 200)


def test_require_member_permissions_require_all_and_require_any() -> None:
    member_one_perm = MagicMock(spec=discord.Member)
    member_one_perm.guild_permissions = discord.Permissions(manage_guild=True)

    member_two_perms = MagicMock(spec=discord.Member)
    member_two_perms.guild_permissions = discord.Permissions(
        manage_guild=True,
        manage_roles=True,
    )

    member_none = MagicMock(spec=discord.Member)
    member_none.guild_permissions = discord.Permissions.none()

    with pytest.raises(ValueError, match="At least one permission"):
        require_member_permissions(member_two_perms)

    # Default require_all=True rejects 1 of 2 and passes 2 of 2
    with pytest.raises(PermissionDeniedError, match="manage_roles"):
        require_member_permissions(member_one_perm, "manage_guild", "manage_roles")
    require_member_permissions(member_two_perms, "manage_guild", "manage_roles")

    # Explicit require_all=False passes 1 of 2 and rejects 0 of 2
    require_member_permissions(
        member_one_perm,
        "manage_guild",
        "manage_roles",
        require_all=False,
    )
    with pytest.raises(PermissionDeniedError, match="manage_guild"):
        require_member_permissions(
            member_none,
            "manage_guild",
            "manage_roles",
            require_all=False,
        )


def test_require_bot_permissions_guild_and_channel() -> None:
    guild_missing_me = MagicMock(spec=discord.Guild)
    guild_missing_me.me = None
    with pytest.raises(PermissionDeniedError, match="bot member"):
        require_bot_permissions(guild_missing_me, "send_messages")

    bot_member = MagicMock(spec=discord.Member)
    bot_member.guild_permissions = discord.Permissions(
        manage_roles=True,
        send_messages=True,
    )
    guild = MagicMock(spec=discord.Guild)
    guild.me = bot_member

    # Guild-level check
    assert require_bot_permissions(guild, "manage_roles", "send_messages") is bot_member
    with pytest.raises(PermissionDeniedError, match="ban_members"):
        require_bot_permissions(guild, "manage_roles", "ban_members")

    # Channel-level check overrides guild-level permissions
    channel: Any = MagicMock(spec=discord.TextChannel)
    channel.permissions_for.return_value = discord.Permissions(send_messages=True)
    assert require_bot_permissions(guild, "send_messages", channel=channel) is bot_member
    channel.permissions_for.assert_called_with(bot_member)

    with pytest.raises(PermissionDeniedError, match="embed_links"):
        require_bot_permissions(guild, "send_messages", "embed_links", channel=channel)
