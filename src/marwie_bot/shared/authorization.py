from __future__ import annotations

import discord

from marwie_bot.shared.errors import PermissionDeniedError


def require_live_guild_member(guild: discord.Guild, user_id: int) -> discord.Member:
    """Resolve the live guild member for ``user_id`` or raise ``PermissionDeniedError``."""
    member = guild.get_member(user_id)
    if member is None:
        raise PermissionDeniedError(
            "You must be a current member of this server to perform this action."
        )
    return member


def require_member_permissions(
    member: discord.Member,
    *permissions: str,
    require_all: bool = True,
) -> None:
    """Verify ``member`` holds the required guild permissions."""
    if not permissions:
        raise ValueError("At least one permission name is required.")

    guild_permissions = member.guild_permissions
    missing = [perm for perm in permissions if not bool(getattr(guild_permissions, perm, False))]

    if require_all:
        if missing:
            missing_list = ", ".join(missing)
            raise PermissionDeniedError(f"You are missing required permissions: `{missing_list}`.")
        return

    if len(missing) == len(permissions):
        required_list = ", ".join(permissions)
        raise PermissionDeniedError(
            f"You need at least one of these permissions: `{required_list}`."
        )


def require_bot_permissions(
    guild: discord.Guild,
    *permissions: str,
    channel: discord.abc.GuildChannel | None = None,
) -> discord.Member:
    """Verify the bot member exists in ``guild`` and holds all requested permissions."""
    bot_member = guild.me
    if bot_member is None:
        raise PermissionDeniedError(
            "Could not resolve the bot member in this server to verify permissions."
        )

    resolved_permissions = (
        channel.permissions_for(bot_member) if channel is not None else bot_member.guild_permissions
    )
    missing = [perm for perm in permissions if not bool(getattr(resolved_permissions, perm, False))]
    if missing:
        missing_list = ", ".join(missing)
        raise PermissionDeniedError(f"I am missing required permissions: `{missing_list}`.")

    return bot_member
