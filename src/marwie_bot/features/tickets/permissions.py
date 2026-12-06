from __future__ import annotations

from dataclasses import dataclass

import discord

from marwie_bot.config.resources import ResourceKey
from marwie_bot.features.configuration.service import ResourceService
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository
from marwie_bot.features.tickets.service import TicketGuildRecord

TICKET_TOPIC_PREFIX = "marwie:ticket:v2:"


class TicketAccessError(ValueError):
    """Safe user-facing ticket configuration or permission failure."""


def is_ticket_topic(topic: object) -> bool:
    return isinstance(topic, str) and topic.startswith(TICKET_TOPIC_PREFIX)


def is_staff(member: discord.Member, role_id: int, guild_id: int) -> bool:
    return member.guild.id == guild_id and (
        member.guild_permissions.administrator or any(role.id == role_id for role in member.roles)
    )


def private_overwrites(
    guild: discord.Guild,
    role: discord.Role,
    opener_id: int,
    bot: discord.Member,
    *,
    closed: bool = False,
    mention_role: bool = True,
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    common = dict(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        attach_files=True,
        embed_links=True,
        create_public_threads=False,
        create_private_threads=False,
        send_messages_in_threads=False,
        manage_threads=False,
        manage_channels=False,
        manage_roles=False,
        manage_webhooks=False,
        create_instant_invite=False,
        mention_everyone=False,
    )
    opener_permissions = dict(common)
    if closed:
        opener_permissions.update(
            view_channel=False, send_messages=False, read_message_history=False
        )
    return {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        role: discord.PermissionOverwrite(**common),
        discord.Object(opener_id, type=discord.Member): discord.PermissionOverwrite(
            **opener_permissions
        ),
        bot: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
            manage_channels=True,
            manage_roles=True,
            mention_everyone=mention_role,
        ),
    }


def verify_create_overwrites(
    category: discord.CategoryChannel,
    bot: discord.Member,
    overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite],
) -> None:
    required = 0
    for overwrite in overwrites.values():
        allow, deny = overwrite.pair()
        required |= allow.value | deny.value
    available = category.permissions_for(bot)
    if available.administrator:
        return
    guild_permissions = bot.guild_permissions
    if not guild_permissions.administrator and required & ~(
        available.value | guild_permissions.value
    ):
        raise TicketAccessError(
            "Rob-bot lacks permissions to set the explicit ticket channel overwrites."
        )


def _verify_acl(
    channel: discord.TextChannel,
    guild: discord.Guild,
    role: discord.Role,
    bot: discord.Member,
    opener_id: int | None = None,
) -> dict[int, discord.PermissionOverwrite]:
    if channel.guild.id != guild.id or role.guild.id != guild.id or bot.guild.id != guild.id:
        raise TicketAccessError("Ticket resources must belong to this server.")
    if role.id == guild.id:
        raise TicketAccessError("The support role cannot be @everyone.")
    allowed = {guild.id, role.id, bot.id}
    if opener_id is not None:
        allowed.add(opener_id)
    acl = {target.id: overwrite for target, overwrite in channel.overwrites.items()}
    default = acl.get(guild.id)
    if (
        default is None
        or default.view_channel is not False
        or channel.permissions_for(guild.default_role).view_channel
    ):
        raise TicketAccessError("The channel must explicitly deny @everyone access.")
    for target_id, overwrite in acl.items():
        if target_id not in allowed and overwrite.pair()[0].value:
            raise TicketAccessError(
                "The channel has unrelated permission grants. Review its access."
            )
    support_permissions = channel.permissions_for(role)
    if not (support_permissions.view_channel and support_permissions.read_message_history):
        raise TicketAccessError("The support role cannot read this channel.")
    bot_permissions = channel.permissions_for(bot)
    if not (
        bot_permissions.view_channel
        and bot_permissions.send_messages
        and bot_permissions.read_message_history
        and bot_permissions.embed_links
    ):
        raise TicketAccessError("Rob-bot cannot read and post in this channel.")
    return acl


def verify_log_access(
    channel: discord.TextChannel,
    guild: discord.Guild,
    role: discord.Role,
    bot: discord.Member,
) -> None:
    _verify_acl(channel, guild, role, bot)
    if not channel.permissions_for(bot).attach_files:
        raise TicketAccessError("Rob-bot cannot upload transcript files.")


def verify_ticket_access(
    channel: discord.TextChannel,
    guild: discord.Guild,
    role: discord.Role,
    bot: discord.Member,
    opener_id: int,
    *,
    closed: bool,
    opener: discord.Member | None = None,
) -> None:
    acl = _verify_acl(channel, guild, role, bot, opener_id)
    member_acl = acl.get(opener_id)
    if (
        member_acl is None
        or member_acl.view_channel is not (not closed)
        or member_acl.send_messages is not (not closed)
    ):
        raise TicketAccessError("The opener permissions do not match the ticket state.")
    if not closed and member_acl.read_message_history is not True:
        raise TicketAccessError("The opener cannot read ticket history.")
    role_acl = acl.get(role.id)
    if role_acl is None or role_acl.view_channel is not True or role_acl.send_messages is not True:
        raise TicketAccessError("The support role must have explicit ticket access.")
    if not channel.permissions_for(role).send_messages:
        raise TicketAccessError("The support role cannot reply.")
    bot_permissions = channel.permissions_for(bot)
    if not (bot_permissions.manage_channels and bot_permissions.manage_roles):
        raise TicketAccessError("Rob-bot cannot manage this ticket's permissions.")
    if opener is not None and not (
        opener.guild_permissions.administrator or guild.owner_id == opener.id
    ):
        effective = channel.permissions_for(opener)
        if (
            effective.view_channel is not (not closed)
            or (closed and effective.send_messages)
            or (not closed and not effective.send_messages and not opener.is_timed_out())
        ):
            raise TicketAccessError(
                "The opener's effective permissions do not match the ticket state."
            )


@dataclass(frozen=True, slots=True)
class TicketSetup:
    category: discord.CategoryChannel
    support_role: discord.Role
    logs: discord.TextChannel
    panel: discord.TextChannel
    bot: discord.Member


@dataclass(frozen=True, slots=True)
class TicketStaffSetup:
    support_role: discord.Role
    bot: discord.Member


@dataclass(frozen=True, slots=True)
class TicketExportSetup:
    support_role: discord.Role
    bot: discord.Member
    logs: discord.TextChannel


StaffAccess = TicketSetup | TicketStaffSetup | TicketExportSetup


class TicketPrivacy:
    def __init__(self, repository: SQLAlchemyTicketRepository, resources: ResourceService) -> None:
        self.repository = repository
        self.resources = resources

    @staticmethod
    async def member(guild: discord.Guild, member_id: int) -> discord.Member | None:
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            return None
        if member.guild.id != guild.id:
            raise TicketAccessError("Member lookup returned a different server.")
        return member

    @staticmethod
    async def channel(guild: discord.Guild, channel_id: int) -> discord.TextChannel | None:
        try:
            found = await guild.fetch_channel(channel_id)
        except discord.NotFound:
            return None
        if not isinstance(found, discord.TextChannel) or found.guild.id != guild.id:
            raise TicketAccessError("Ticket channel is not a text channel in this server.")
        return found

    async def setup(self, guild: discord.Guild, *, reviewed: bool = True) -> TicketSetup:
        mappings = {
            row.key: row.discord_id for row in await self.resources.list_for_guild(guild.id)
        }
        required = (
            ResourceKey.TICKET_CATEGORY,
            ResourceKey.TICKET_SUPPORT_ROLE,
            ResourceKey.TICKET_LOGS,
            ResourceKey.TICKET_PANEL,
        )
        if any(key not in mappings for key in required):
            raise TicketAccessError(
                "Configure ticket category, panel, logs and support role first."
            )
        category_id, role_id, log_id, panel_id = (mappings[key] for key in required)
        if role_id == guild.id or len({category_id, log_id, panel_id}) != 3:
            raise TicketAccessError(
                "Ticket category, panel and log must be distinct; choose a support role."
            )
        if mappings.get(ResourceKey.MESSAGE_LOG) == log_id:
            raise TicketAccessError(
                "Ticket transcripts cannot use the general message-log channel."
            )
        state = await self.repository.guild_state(guild.id)
        if reviewed and (
            state is None
            or (state.approved_role_id, state.approved_log_id, state.approved_category_id)
            != (role_id, log_id, category_id)
        ):
            raise TicketAccessError(
                "An administrator must review ticket access with /ticket repair."
            )
        roles = {role.id: role for role in await guild.fetch_roles()}
        role = roles.get(role_id)
        if role is None or role.guild.id != guild.id:
            raise TicketAccessError("The configured support role is missing.")
        if guild.me is None:
            raise TicketAccessError("Rob-bot membership is unavailable.")
        bot = await self.member(guild, guild.me.id)
        if bot is None:
            raise TicketAccessError("Rob-bot membership is unavailable.")
        try:
            category = await guild.fetch_channel(category_id)
        except discord.NotFound as error:
            raise TicketAccessError("The configured ticket category is missing.") from error
        if not isinstance(category, discord.CategoryChannel) or category.guild.id != guild.id:
            raise TicketAccessError("Configure a valid ticket category.")
        logs = await self.channel(guild, log_id)
        panel = await self.channel(guild, panel_id)
        if logs is None or panel is None:
            raise TicketAccessError("The ticket panel or transcript log channel is missing.")
        permissions = category.permissions_for(bot)
        if not (
            permissions.manage_channels and permissions.manage_roles and permissions.view_channel
        ):
            raise TicketAccessError(
                "Rob-bot cannot create and manage channels in the ticket category."
            )
        if not (role.mentionable or permissions.mention_everyone):
            raise TicketAccessError("The support role cannot be notified.")
        verify_log_access(logs, guild, role, bot)
        protected = await self.repository.protected_channel_ids(guild.id)
        if panel.id in protected or log_id in await self.repository.ticket_channel_ids(guild.id):
            raise TicketAccessError("Ticket panel or log is mapped to a retained ticket channel.")
        return TicketSetup(category, role, logs, panel, bot)

    async def staff_setup(self, guild: discord.Guild) -> TicketStaffSetup:
        # Existing ticket access does not depend on intake or transcript availability.
        mappings = {
            row.key: row.discord_id for row in await self.resources.list_for_guild(guild.id)
        }
        role_id = mappings.get(ResourceKey.TICKET_SUPPORT_ROLE)
        state = await self.repository.guild_state(guild.id)
        if (
            role_id is None
            or role_id == guild.id
            or state is None
            or state.approved_role_id != role_id
        ):
            raise TicketAccessError("An administrator must review the ticket support role.")
        roles = {role.id: role for role in await guild.fetch_roles()}
        role = roles.get(role_id)
        if role is None or role.guild.id != guild.id:
            raise TicketAccessError("The configured support role is missing.")
        if guild.me is None:
            raise TicketAccessError("Rob-bot membership is unavailable.")
        bot = await self.member(guild, guild.me.id)
        if bot is None:
            raise TicketAccessError("Rob-bot membership is unavailable.")
        return TicketStaffSetup(role, bot)

    async def export_setup(self, guild: discord.Guild) -> TicketExportSetup:
        staff = await self.staff_setup(guild)
        mappings = {
            row.key: row.discord_id for row in await self.resources.list_for_guild(guild.id)
        }
        log_id = mappings.get(ResourceKey.TICKET_LOGS)
        state = await self.repository.guild_state(guild.id)
        if log_id is None or state is None or state.approved_log_id != log_id:
            raise TicketAccessError("The transcript destination requires administrator review.")
        if log_id in {
            mappings.get(ResourceKey.MESSAGE_LOG),
            mappings.get(ResourceKey.TICKET_PANEL),
            mappings.get(ResourceKey.TICKET_CATEGORY),
        }:
            raise TicketAccessError(
                "The transcript destination conflicts with another channel mapping."
            )
        if log_id in await self.repository.ticket_channel_ids(guild.id):
            raise TicketAccessError("The transcript destination is a retained ticket channel.")
        logs = await self.channel(guild, log_id)
        if logs is None or is_ticket_topic(logs.topic):
            raise TicketAccessError("The configured transcript log is missing or unsafe.")
        verify_log_access(logs, guild, staff.support_role, staff.bot)
        return TicketExportSetup(staff.support_role, staff.bot, logs)

    @staticmethod
    async def administrator(guild: discord.Guild, member: discord.Member) -> bool:
        if member.guild.id != guild.id:
            return False
        if member.id == guild.owner_id:
            return True
        # Member membership comes from the REST fetch. Check role permissions from REST
        # as well, not a possibly stale gateway role permission cache.
        role_ids = {role.id for role in member.roles} | {guild.id}
        return any(
            role.id in role_ids and role.permissions.administrator
            for role in await guild.fetch_roles()
        )

    async def staff(
        self, guild: discord.Guild, actor_id: int, setup: StaffAccess
    ) -> discord.Member:
        member = await self.member(guild, actor_id)
        if member is None or not (
            any(role.id == setup.support_role.id for role in member.roles)
            or await self.administrator(guild, member)
        ):
            raise TicketAccessError("The configured support role or Administrator is required.")
        return member

    async def review_access(self, guild: discord.Guild) -> TicketGuildRecord:
        setup = await self.setup(guild, reviewed=False)
        old_state = await self.repository.guild_state(guild.id)
        historical = set(old_state.protected_log_ids if old_state else ())
        historical.add(setup.logs.id)
        for channel_id in historical:
            if channel_id == setup.logs.id:
                continue
            logs = await self.channel(guild, channel_id)
            if logs is not None:
                verify_log_access(logs, guild, setup.support_role, setup.bot)
        ticket_ids: list[int] = []
        for record in await self.repository.list_tickets(guild.id):
            if record.status in ("deleted", "failed"):
                continue
            if record.channel_id is None or record.pending_action is not None:
                raise TicketAccessError(
                    "Resolve pending ticket operations before reviewing changed access."
                )
            channel = await self.channel(guild, record.channel_id)
            if channel is None:
                raise TicketAccessError(f"Ticket #{record.id} needs missing-channel repair.")
            opener = await self.member(guild, record.opener_id)
            verify_ticket_access(
                channel,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=record.status == "closed",
                opener=opener,
            )
            ticket_ids.append(record.id)
        return await self.repository.approve_access(
            guild.id,
            setup.support_role.id,
            setup.logs.id,
            setup.category.id,
            sorted(historical),
            ticket_ids,
        )
