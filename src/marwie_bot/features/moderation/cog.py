from __future__ import annotations

import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.moderation.render import (
    render_moderation_audit_embed,
    render_moderation_dm_embed,
    render_moderation_history_page,
)
from marwie_bot.features.moderation.service import (
    ModerationCaseRecord,
    ModerationHistoryPage,
    ModerationService,
)
from marwie_bot.runtime import require_runtime
from marwie_bot.shared.authorization import (
    require_bot_permissions,
    require_member_permissions,
)
from marwie_bot.shared.errors import PermissionDeniedError
from marwie_bot.shared.permissions import (
    ModerationHierarchy,
    ModerationTargetError,
    validate_moderation_target,
)

logger = logging.getLogger(__name__)


class ModerationHistoryView(discord.ui.View):
    """Invoker-bound on-demand pagination view for member moderation history."""

    def __init__(
        self,
        *,
        invoker_id: int,
        guild_id: int,
        member_id: int,
        member_name: str,
        moderation: ModerationService,
        initial_page: ModerationHistoryPage,
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self.guild_id = guild_id
        self.member_id = member_id
        self.member_name = member_name
        self.moderation = moderation
        self.current_page = initial_page
        self.message: discord.Message | None = None
        self._sync_controls()

    def _sync_controls(self) -> None:
        self.previous_button.disabled = self.current_page.page_index <= 0
        self.page_indicator.label = (
            f"Page {self.current_page.page_index + 1} of {self.current_page.total_pages}"
        )
        self.page_indicator.disabled = True
        self.next_button.disabled = (
            self.current_page.page_index >= self.current_page.total_pages - 1
        )

    async def _load_page(self, interaction: discord.Interaction, target_page: int) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()
        page = await self.moderation.history_page(
            self.guild_id,
            self.member_id,
            page_index=target_page,
            page_size=self.current_page.page_size,
        )
        self.current_page = page
        self._sync_controls()
        embed = render_moderation_history_page(
            self.member_name,
            page.cases,
            page_index=page.page_index,
            total_pages=page.total_pages,
            total_cases=page.total_cases,
        )
        await interaction.edit_original_response(embed=embed, view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.invoker_id:
            return True
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "Only the member who ran this command can use these controls.",
                ephemeral=True,
            )
        return False

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[ModerationHistoryView],
    ) -> None:
        await self._load_page(interaction, self.current_page.page_index - 1)

    @discord.ui.button(label="Page 1 of 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_indicator(
        self,
        _interaction: discord.Interaction,
        _button: discord.ui.Button[ModerationHistoryView],
    ) -> None:
        return

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[ModerationHistoryView],
    ) -> None:
        await self._load_page(interaction, self.current_page.page_index + 1)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button | discord.ui.Select):
                child.disabled = True
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)


class ModerationCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        moderation: ModerationService,
        resources: ResourceService,
        features: FeatureConfigService,
    ) -> None:
        self.bot = bot
        self.moderation = moderation
        self.resources = resources
        self.features = features

    @staticmethod
    async def _live_moderator(guild: discord.Guild, user_id: int) -> discord.Member:
        member = guild.get_member(user_id)
        if member is not None:
            return member
        message = "You must be a current member of this server to perform this action."
        if hasattr(guild, "fetch_member"):
            try:
                return await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                raise PermissionDeniedError(message) from error
        raise PermissionDeniedError(message)

    async def _ready_member_action(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        required_permission: str,
    ) -> tuple[discord.Guild, discord.Member, discord.Member] | None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return None
        if not await self.features.is_enabled(guild.id, FeatureName.MODERATION):
            await interaction.response.send_message(
                "Moderation commands are disabled here.", ephemeral=True
            )
            return None
        live_moderator = await self._live_moderator(guild, interaction.user.id)
        require_member_permissions(live_moderator, required_permission)
        bot_member = require_bot_permissions(guild, required_permission)
        owner_id = guild.owner_id
        if owner_id is None:
            await interaction.response.send_message(
                "I could not resolve the server owner. Try again shortly.", ephemeral=True
            )
            return None
        if callable(getattr(guild, "fetch_member", None)):
            try:
                live_target = await guild.fetch_member(member.id)
            except discord.NotFound:
                await interaction.response.send_message(
                    "This member is no longer in the server.", ephemeral=True
                )
                return None
            except discord.HTTPException:
                await interaction.response.send_message(
                    "I could not verify the member's current roles. Try again shortly.",
                    ephemeral=True,
                )
                return None
        else:
            live_target = guild.get_member(member.id) or member

        try:
            validate_moderation_target(
                ModerationHierarchy(
                    caller_id=live_moderator.id,
                    target_id=live_target.id,
                    guild_owner_id=owner_id,
                    caller_top_role_position=live_moderator.top_role.position,
                    target_top_role_position=live_target.top_role.position,
                    bot_top_role_position=bot_member.top_role.position,
                )
            )
        except ModerationTargetError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return None
        return guild, live_moderator, bot_member

    async def _apply_member_action(
        self,
        guild: discord.Guild,
        action: str,
        target_id: int,
        moderator_id: int,
        reason: str,
        mutate: Callable[[], Awaitable[object]],
        *,
        expires_at: datetime | None = None,
        notify_before: discord.Member | None = None,
    ) -> ModerationCaseRecord:
        case = await self.moderation.create_case(
            guild.id,
            action,
            target_id,
            moderator_id,
            reason,
            expires_at=expires_at,
            delivery_status="pending",
        )
        try:
            if notify_before is not None:
                await self._notify_member(notify_before, guild.name, case)
            await mutate()
        except Exception as error:
            try:
                await self.moderation.finalize_case(
                    case.id, "failed", metadata_patch={"error": str(error)[:500]}
                )
            except Exception:
                logger.exception(
                    "Could not mark moderation case %s in guild %s as failed", case.id, guild.id
                )
            raise

        try:
            finalized = await self.moderation.finalize_case(case.id, "applied")
            if finalized is not None:
                case = finalized
        except Exception:
            logger.critical(
                "MODERATION_AUDIT_FINALIZE_FAILED case_id=%s guild_id=%s action=%s "
                "target_id=%s moderator_id=%s",
                case.id,
                guild.id,
                case.action,
                case.target_id,
                case.moderator_id,
                exc_info=True,
            )
            raise
        await self._post_audit_log(guild, case)
        return case

    @app_commands.command(name="warn", description="Record a formal warning for a member.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def warn(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: app_commands.Range[str, 1, 1000],
    ) -> None:
        context = await self._ready_member_action(interaction, member, "moderate_members")
        if context is None:
            return
        guild, moderator, _ = context
        await interaction.response.defer(ephemeral=True)
        case = await self.moderation.warn(guild.id, member.id, moderator.id, str(reason))
        await self._post_audit_log(guild, case)
        dm_sent = await self._notify_member(member, guild.name, case)
        suffix = "DM sent." if dm_sent else "DM unavailable."
        await interaction.followup.send(
            f"Warning recorded as case `#{case.id}`. {suffix}", ephemeral=True
        )

    @app_commands.command(name="timeout", description="Temporarily timeout a member.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def timeout(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        minutes: app_commands.Range[int, 1, 40320],
        reason: app_commands.Range[str, 1, 1000],
    ) -> None:
        context = await self._ready_member_action(interaction, member, "moderate_members")
        if context is None:
            return
        guild, moderator, _ = context
        await interaction.response.defer(ephemeral=True)
        until = datetime.now(UTC) + timedelta(minutes=int(minutes))
        case = await self._apply_member_action(
            guild,
            "timeout",
            member.id,
            moderator.id,
            str(reason),
            lambda: member.timeout(until, reason=str(reason)),
            expires_at=until,
        )
        await self._notify_member(member, guild.name, case)
        await interaction.followup.send(f"Timeout applied. Case `#{case.id}`.", ephemeral=True)

    @app_commands.command(name="kick", description="Kick a member from the server.")
    @app_commands.default_permissions(kick_members=True)
    @app_commands.checks.has_permissions(kick_members=True)
    @app_commands.guild_only()
    async def kick(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: app_commands.Range[str, 1, 1000],
    ) -> None:
        context = await self._ready_member_action(interaction, member, "kick_members")
        if context is None:
            return
        guild, moderator, _ = context
        await interaction.response.defer(ephemeral=True)
        case = await self._apply_member_action(
            guild,
            "kick",
            member.id,
            moderator.id,
            str(reason),
            lambda: member.kick(reason=str(reason)),
            notify_before=member,
        )
        await interaction.followup.send(f"Member kicked. Case `#{case.id}`.", ephemeral=True)

    @app_commands.command(name="ban", description="Ban a member from the server.")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.guild_only()
    async def ban(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: app_commands.Range[str, 1, 1000],
        delete_message_seconds: app_commands.Range[int, 0, 604800] = 0,
    ) -> None:
        context = await self._ready_member_action(interaction, member, "ban_members")
        if context is None:
            return
        guild, moderator, _ = context
        await interaction.response.defer(ephemeral=True)
        case = await self._apply_member_action(
            guild,
            "ban",
            member.id,
            moderator.id,
            str(reason),
            lambda: guild.ban(
                member, reason=str(reason), delete_message_seconds=int(delete_message_seconds)
            ),
            notify_before=member,
        )
        await interaction.followup.send(f"Member banned. Case `#{case.id}`.", ephemeral=True)

    @app_commands.command(name="unban", description="Unban a user by Discord user ID.")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.guild_only()
    async def unban(
        self,
        interaction: discord.Interaction,
        user_id: str,
        reason: app_commands.Range[str, 1, 1000],
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        if not await self.features.is_enabled(guild.id, FeatureName.MODERATION):
            await interaction.response.send_message(
                "Moderation commands are disabled here.", ephemeral=True
            )
            return
        live_moderator = await self._live_moderator(guild, interaction.user.id)
        require_member_permissions(live_moderator, "ban_members")
        require_bot_permissions(guild, "ban_members")
        try:
            target_id = int(user_id)
        except ValueError:
            await interaction.response.send_message(
                "`user_id` must be a Discord numeric user ID.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        user = await self.bot.fetch_user(target_id)
        case = await self._apply_member_action(
            guild,
            "unban",
            target_id,
            live_moderator.id,
            str(reason),
            lambda: guild.unban(user, reason=str(reason)),
        )
        await interaction.followup.send(f"User unbanned. Case `#{case.id}`.", ephemeral=True)

    @app_commands.command(name="history", description="View a member's moderation history.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def history(self, interaction: discord.Interaction, member: discord.Member) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        page = await self.moderation.history_page(
            guild.id,
            member.id,
            page_index=0,
            page_size=5,
        )
        if page.total_cases == 0:
            await interaction.followup.send(
                f"No moderation cases found for {member.mention}.",
                ephemeral=True,
            )
            return
        embed = render_moderation_history_page(
            member.display_name,
            page.cases,
            page_index=page.page_index,
            total_pages=page.total_pages,
            total_cases=page.total_cases,
        )
        view = ModerationHistoryView(
            invoker_id=interaction.user.id,
            guild_id=guild.id,
            member_id=member.id,
            member_name=member.display_name,
            moderation=self.moderation,
            initial_page=page,
        )
        message = await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.message = message

    async def _notify_member(
        self, member: discord.Member, guild_name: str, case: ModerationCaseRecord
    ) -> bool:
        embed = render_moderation_dm_embed(guild_name, case)
        try:
            await member.send(embed=embed)
        except discord.Forbidden:
            return False
        except discord.HTTPException as error:
            logger.warning("Could not DM moderated member %s: %s", member.id, error)
            return False
        return True

    async def _post_audit_log(self, guild: discord.Guild, case: ModerationCaseRecord) -> bool:
        resource = await self.resources.get(guild.id, ResourceKey.MODERATION_LOG)
        if resource is None:
            return False
        channel = guild.get_channel(resource.discord_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        embed = render_moderation_audit_embed(case)
        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException) as error:
            logger.warning("Could not post moderation case %s: %s", case.id, error)
            return False
        return True


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "ModerationCog")
    await bot.add_cog(ModerationCog(bot, runtime.moderation, runtime.resources, runtime.features))
