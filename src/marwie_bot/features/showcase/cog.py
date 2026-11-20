from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.db.job_state import JobStateRepository
from marwie_bot.db.types import ensure_utc, utc_now
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.showcase.repository import SQLAlchemyShowcaseRepository
from marwie_bot.runtime import require_runtime
from marwie_bot.shared.errors import is_ambiguous_discord_http_error

logger = logging.getLogger(__name__)
_WEEKLY_JOB = "showcase.weekly_spotlight"


class ShowcaseCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        repository: SQLAlchemyShowcaseRepository,
        resources: ResourceService,
        features: FeatureConfigService,
        job_state: JobStateRepository | None = None,
    ) -> None:
        self.bot = bot
        self.repository = repository
        self.resources = resources
        self.features = features
        self.job_state = job_state
        if getattr(getattr(bot, "settings", None), "enable_background_tasks", True):
            self.weekly_loop.start()

    async def cog_unload(self) -> None:
        self.weekly_loop.cancel()

    async def _resources(
        self, guild: discord.Guild
    ) -> tuple[discord.ForumChannel, discord.TextChannel] | None:
        forum_resource = await self.resources.get(guild.id, ResourceKey.SHOWCASE_FORUM)
        destination_resource = await self.resources.get(guild.id, ResourceKey.APP_OF_WEEK)
        forum = guild.get_channel(forum_resource.discord_id) if forum_resource else None
        destination = (
            guild.get_channel(destination_resource.discord_id) if destination_resource else None
        )
        if not isinstance(forum, discord.ForumChannel) or not isinstance(
            destination, discord.TextChannel
        ):
            return None
        return forum, destination

    async def _post_spotlight(
        self,
        guild: discord.Guild,
        thread: discord.Thread,
        selected_by: int,
    ) -> discord.Message | None:
        resolved = await self._resources(guild)
        if resolved is None:
            return None
        forum, destination = resolved
        if thread.parent_id != forum.id:
            return None
        reservation = await self.repository.reserve(guild.id, thread.id, selected_by)
        if reservation is None:
            return None
        embed = discord.Embed(
            title="App of the Week",
            description=f"{thread.mention}\n\n**{thread.name}**",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Discussion activity", value=str(thread.message_count or 0))
        try:
            identity = f"{guild.id}:{thread.id}".encode()
            nonce = f"show-{hashlib.blake2s(identity, digest_size=9).hexdigest()}"
            message = await destination.send(embed=embed, nonce=nonce)
        except (discord.HTTPException, TimeoutError, aiohttp.ClientError, OSError) as error:
            if isinstance(error, discord.HTTPException) and not is_ambiguous_discord_http_error(
                error
            ):
                await self.repository.release_reservation(reservation.id)
                raise
            logger.warning(
                "Showcase delivery uncertain guild_id=%s thread_id=%s reservation_id=%s",
                guild.id,
                thread.id,
                reservation.id,
            )
            raise
        await self.repository.attach_message(reservation.id, message.id)
        return message

    @app_commands.command(
        name="app-of-week", description="Spotlight a showcase thread as App of the Week."
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def app_of_week(self, interaction: discord.Interaction, thread: discord.Thread) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        message = await self._post_spotlight(guild, thread, interaction.user.id)
        if message is None:
            await interaction.response.send_message(
                "Could not spotlight that thread. Check showcase configuration or whether it was already selected.",
                ephemeral=True,
            )
            return
        await self._record_checkpoint(guild.id, utc_now())
        await interaction.response.send_message(
            f"App of the Week posted: {message.jump_url}", ephemeral=True
        )

    async def _record_checkpoint(self, guild_id: int, now: datetime) -> None:
        if self.job_state is None:
            await self.features.update_config(
                guild_id, FeatureName.SHOWCASE, {"last_posted_at": now.isoformat()}
            )
            return
        await self.job_state.upsert(
            guild_id,
            _WEEKLY_JOB,
            last_run_at=now,
            last_success_at=now,
            next_run_at=now + timedelta(days=7),
            status="ok",
        )

    @tasks.loop(hours=12)
    async def weekly_loop(self) -> None:
        now = utc_now()
        for guild in self.bot.guilds:
            try:
                await self._weekly_spotlight(guild, now)
            except Exception:
                logger.exception("Weekly showcase spotlight failed for guild %s", guild.id)

    async def _weekly_spotlight(self, guild: discord.Guild, now: datetime) -> None:
        config = await self.features.get(guild.id, FeatureName.SHOWCASE)
        if not config.enabled:
            return
        job = await self.job_state.get(guild.id, _WEEKLY_JOB) if self.job_state else None
        if job is not None:
            last = job.last_success_at
        else:
            legacy = config.config.get("last_posted_at")
            last = ensure_utc(datetime.fromisoformat(str(legacy))) if legacy else None
        if last is not None and now - last < timedelta(days=7):
            return
        resolved = await self._resources(guild)
        if resolved is None:
            return
        forum, _ = resolved
        spotlighted = await self.repository.spotlighted_thread_ids(guild.id)
        candidates = [thread for thread in forum.threads if thread.id not in spotlighted]
        if not candidates:
            return
        candidate = max(candidates, key=lambda thread: thread.message_count or 0)
        message = await self._post_spotlight(
            guild, candidate, self.bot.user.id if self.bot.user else 0
        )
        if message is not None:
            await self._record_checkpoint(guild.id, now)

    @weekly_loop.before_loop
    async def before_weekly_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "ShowcaseCog")
    repository = SQLAlchemyShowcaseRepository(runtime.database)
    await bot.add_cog(
        ShowcaseCog(
            bot, repository, runtime.resources, runtime.features, job_state=runtime.job_state
        )
    )
