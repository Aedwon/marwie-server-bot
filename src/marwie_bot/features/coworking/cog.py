from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.db.types import utc_now
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.coworking.repository import SQLAlchemyPomodoroRepository
from marwie_bot.features.coworking.service import CoworkingService
from marwie_bot.runtime import require_runtime
from marwie_bot.shared.errors import is_ambiguous_discord_http_error

logger = logging.getLogger(__name__)

_ERROR_RETRY_SECONDS = 15 * 60
_DELIVERY_RETRY_SECONDS = 30
_MAX_DELIVERY_ATTEMPTS = 3


class CoworkingCog(commands.Cog):
    pomodoro_group = app_commands.Group(
        name="pomodoro", description="Run a focused coworking timer.", guild_only=True
    )

    def __init__(
        self,
        bot: commands.Bot,
        service: CoworkingService,
        repository: SQLAlchemyPomodoroRepository,
        resources: ResourceService,
        features: FeatureConfigService,
    ) -> None:
        self.bot = bot
        self.service = service
        self.repository = repository
        self.resources = resources
        self.features = features
        self._retry_attempts: dict[int, int] = {}
        self._timer_wake = asyncio.Event()
        self._timer_task: asyncio.Task[None] | None = None
        if getattr(getattr(bot, "settings", None), "enable_background_tasks", True):
            self._timer_task = asyncio.create_task(self._timer_worker())

    async def cog_unload(self) -> None:
        if self._timer_task is None:
            return
        self._timer_task.cancel()
        with suppress(asyncio.CancelledError):
            await self._timer_task
        self._timer_task = None

    def _wake_timer(self) -> None:
        self._timer_wake.set()

    @pomodoro_group.command(name="start", description="Start a focused work timer.")
    async def pomodoro_start(
        self,
        interaction: discord.Interaction,
        minutes: app_commands.Range[int, 5, 180] = 25,
    ) -> None:
        if interaction.guild_id is None or interaction.channel_id is None:
            await interaction.response.send_message(
                "This command only works in a server channel.", ephemeral=True
            )
            return
        if not await self.features.is_enabled(interaction.guild_id, FeatureName.COWORKING):
            await interaction.response.send_message(
                "Coworking utilities are disabled here.", ephemeral=True
            )
            return
        try:
            record = await self.service.start(
                interaction.guild_id, interaction.user.id, interaction.channel_id, int(minutes)
            )
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        self._wake_timer()
        await interaction.response.send_message(
            f"Focus session started. Ends <t:{int(record.ends_at.timestamp())}:R>.", ephemeral=True
        )

    @pomodoro_group.command(name="status", description="Show your active focus timer.")
    async def pomodoro_status(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        record = await self.service.active(interaction.guild_id, interaction.user.id)
        if record is None:
            await interaction.response.send_message(
                "You do not have an active Pomodoro session.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Your focus session ends <t:{int(record.ends_at.timestamp())}:R>.", ephemeral=True
        )

    @pomodoro_group.command(name="stop", description="Stop your active focus timer.")
    async def pomodoro_stop(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        record = await self.service.stop(interaction.guild_id, interaction.user.id)
        if record is not None:
            self._wake_timer()
        await interaction.response.send_message(
            "Focus session stopped." if record else "You do not have an active Pomodoro session.",
            ephemeral=True,
        )

    @app_commands.command(name="lfg", description="Post a structured collaboration request.")
    @app_commands.guild_only()
    async def lfg(
        self,
        interaction: discord.Interaction,
        project: app_commands.Range[str, 3, 120],
        looking_for: app_commands.Range[str, 3, 500],
        link: app_commands.Range[str, 1, 500] | None = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        resource = await self.resources.get(guild.id, ResourceKey.COLLAB_LFG)
        channel = guild.get_channel(resource.discord_id) if resource else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "The collaboration channel is not configured.", ephemeral=True
            )
            return
        embed = discord.Embed(title=str(project), color=discord.Color.blurple())
        embed.add_field(name="Builder", value=interaction.user.mention, inline=True)
        embed.add_field(name="Looking for", value=str(looking_for), inline=False)
        if link:
            embed.add_field(name="Project link", value=str(link), inline=False)
        message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.send_message(
            f"Collaboration post created: {message.jump_url}", ephemeral=True
        )

    async def _complete_due_timers(self) -> None:
        due = await self.repository.due(utc_now())
        retry_ids = tuple(self._retry_attempts)
        retries = await self.repository.list_retryable_completions(retry_ids)
        for session_id in set(retry_ids).difference(record.id for record in retries):
            self._retry_attempts.pop(session_id, None)

        for record in (*due, *retries):
            try:
                guild = self.bot.get_guild(record.guild_id)
                channel = guild.get_channel(record.channel_id) if guild else None
                if record.status == "completed":
                    if not await self.repository.claim_failed_retry(record.id):
                        continue
                elif not await self.repository.claim_due(record.id, completed_at=utc_now()):
                    continue

                attempt = self._retry_attempts.pop(record.id, 0) + 1
                delivery_status = "failed"
                retry = False
                if isinstance(channel, discord.abc.Messageable):
                    try:
                        await channel.send(
                            f"<@{record.user_id}> focus session complete.",
                            nonce=f"pomo-done-{record.id}",
                        )
                    except (
                        discord.HTTPException,
                        TimeoutError,
                        aiohttp.ClientError,
                        OSError,
                    ) as error:
                        if isinstance(
                            error, discord.HTTPException
                        ) and not is_ambiguous_discord_http_error(error):
                            logger.warning(
                                "Could not post Pomodoro completion %s: %s", record.id, error
                            )
                            retry = attempt < _MAX_DELIVERY_ATTEMPTS
                        else:
                            logger.warning(
                                "Pomodoro completion delivery uncertain for timer %s: %s",
                                record.id,
                                error,
                            )
                            delivery_status = "interrupted"
                    else:
                        delivery_status = "sent"
                await self.repository.set_delivery_status(record.id, delivery_status)
                if retry:
                    self._retry_attempts[record.id] = attempt
            except Exception:
                logger.exception(
                    "Pomodoro completion failed for timer %s in guild %s",
                    record.id,
                    record.guild_id,
                )

    async def _timer_worker(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            self._timer_wake.clear()
            try:
                await self._complete_due_timers()
                next_end = await self.repository.next_active_end()
            except Exception:
                logger.exception("Pomodoro deadline worker failed")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._timer_wake.wait(), timeout=_ERROR_RETRY_SECONDS)
                continue

            if self._timer_wake.is_set():
                continue
            delay = max(0.0, (next_end - utc_now()).total_seconds()) if next_end else None
            if self._retry_attempts:
                delay = (
                    _DELIVERY_RETRY_SECONDS
                    if delay is None
                    else min(delay, _DELIVERY_RETRY_SECONDS)
                )
            if delay is None:
                await self._timer_wake.wait()
                continue

            with suppress(TimeoutError):
                await asyncio.wait_for(self._timer_wake.wait(), timeout=delay)


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "CoworkingCog")
    repository = SQLAlchemyPomodoroRepository(runtime.database)
    service = CoworkingService(repository)
    await bot.add_cog(CoworkingCog(bot, service, repository, runtime.resources, runtime.features))
