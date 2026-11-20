from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from marwie_bot.config.resources import FeatureName
from marwie_bot.features.configuration.schemas import ReputationThresholds
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.reputation.render import (
    render_leaderboard_pages,
    render_profile_embed,
    render_rank_embed,
)
from marwie_bot.features.reputation.role_sync import ReputationRoleSyncService
from marwie_bot.features.reputation.service import ReputationService
from marwie_bot.runtime import require_runtime
from marwie_bot.shared.formatting import PaginatedEmbedView


class ReputationCog(commands.Cog):
    reputation_group = app_commands.Group(
        name="reputation",
        description="Manage reputation settings and awards.",
        default_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )

    def __init__(
        self,
        service: ReputationService,
        resources: ResourceService,
        features: FeatureConfigService,
        role_sync: ReputationRoleSyncService | None = None,
    ) -> None:
        self.service = service
        self.resources = resources
        self.features = features
        self.role_sync = role_sync or ReputationRoleSyncService(resources, features)

    async def _threshold_config(self, guild_id: int) -> ReputationThresholds:
        config = await self.features.get(guild_id, FeatureName.REPUTATION)
        return ReputationThresholds.from_config(config.config)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if (
            message.guild is None
            or message.author.bot
            or not isinstance(message.author, discord.Member)
        ):
            return
        if not await self.features.is_enabled(message.guild.id, FeatureName.REPUTATION):
            return
        points = await self.service.award_message(
            message.guild.id, message.author.id, f"message:{message.id}"
        )
        if points is not None:
            await self.role_sync.sync_member(message.author, points)

    @app_commands.command(name="rank", description="Show a member's reputation rank.")
    @app_commands.guild_only()
    async def rank(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        target = member or interaction.user
        if not isinstance(target, discord.Member):
            await interaction.response.send_message(
                "Could not resolve that member.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)
        profile = await self.service.profile(interaction.guild.id, target.id)
        thresholds = await self._threshold_config(interaction.guild.id)
        embed = render_rank_embed(target.mention, profile, thresholds)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="profile", description="Show a member's community profile.")
    @app_commands.guild_only()
    async def profile(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        target = member or interaction.user
        if not isinstance(target, discord.Member):
            await interaction.response.send_message(
                "Could not resolve that member.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)
        profile = await self.service.profile(interaction.guild.id, target.id)
        thresholds = await self._threshold_config(interaction.guild.id)
        quiz_correct, quiz_total = await self.service.quiz_stats(interaction.guild.id, target.id)
        embed = render_profile_embed(
            target.mention,
            profile,
            thresholds,
            quiz_correct=quiz_correct,
            quiz_total=quiz_total,
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="leaderboard", description="Show the reputation leaderboard.")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)
        entries = await self.service.ranked_leaderboard(interaction.guild_id)
        pages = render_leaderboard_pages(entries, page_size=10)
        view = PaginatedEmbedView(invoker_id=interaction.user.id, pages=pages)
        message = await interaction.followup.send(embed=view.current_embed, view=view, wait=True)
        view.message = message

    @reputation_group.command(name="award", description="Award or deduct reputation points.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def award(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        points: app_commands.Range[int, -1000, 1000],
        reason: app_commands.Range[str, 1, 200],
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        try:
            total = await self.service.award(
                interaction.guild_id,
                member.id,
                "staff_award",
                int(points),
                actor_id=interaction.user.id,
                source_ref=str(reason),
            )
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await self.role_sync.sync_member(member, total)
        await interaction.response.send_message(
            f"{member.mention} now has {total} reputation points.", ephemeral=True
        )

    @reputation_group.command(
        name="thresholds", description="Set Builder/Contributor/Mentor thresholds."
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def thresholds(
        self,
        interaction: discord.Interaction,
        builder: app_commands.Range[int, 1, 100000],
        contributor: app_commands.Range[int, 1, 100000],
        mentor: app_commands.Range[int, 1, 100000],
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        try:
            thresholds = ReputationThresholds(
                builder=int(builder),
                contributor=int(contributor),
                mentor=int(mentor),
            )
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await self.features.update_config(
            interaction.guild_id,
            FeatureName.REPUTATION,
            {"thresholds": thresholds.to_dict()},
        )
        await interaction.response.send_message("Reputation thresholds updated.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "ReputationCog")
    await bot.add_cog(
        ReputationCog(
            runtime.reputation,
            runtime.resources,
            runtime.features,
            role_sync=runtime.reputation_role_sync,
        )
    )
