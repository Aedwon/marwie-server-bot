from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from marwie_bot.config.settings import Settings
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.session import Database
from marwie_bot.runtime import BotRuntime
from marwie_bot.shared.confirmations import install_command_confirmations
from marwie_bot.shared.errors import (
    UserFacingCommandError,
    build_failure_message,
    describe_check_failure,
    new_error_reference,
)

logger = logging.getLogger(__name__)

EXTENSIONS = (
    "marwie_bot.features.system",
    "marwie_bot.features.configuration.cog",
    "marwie_bot.features.moderation.cog",
    "marwie_bot.features.moderation.compromise_trap",
    "marwie_bot.features.message_logs.cog",
    "marwie_bot.features.tickets.cog",
    "marwie_bot.features.voice.cog",
    "marwie_bot.features.announcements.cog",
    "marwie_bot.features.live_announcements.cog",
    "marwie_bot.features.reputation.cog",
    "marwie_bot.features.quizzes.cog",
    "marwie_bot.features.anonymous_questions.cog",
    "marwie_bot.features.anonymous_messages.cog",
    "marwie_bot.features.coworking.cog",
    "marwie_bot.features.ai_updates.cog",
    "marwie_bot.features.analytics.cog",
    "marwie_bot.features.showcase.cog",
    "marwie_bot.features.control_plane.cog",
)


async def send_ephemeral_error(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


class MarwieCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        settings = getattr(self.client, "settings", None)
        if isinstance(settings, Settings) and settings.cutover_read_only:
            await send_ephemeral_error(
                interaction,
                "Rob-bot is temporarily read-only while its database is being migrated. Try again after maintenance.",
            )
            return False
        return True

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        original: Exception = (
            error.original if isinstance(error, app_commands.CommandInvokeError) else error
        )
        if isinstance(original, app_commands.CheckFailure):
            await send_ephemeral_error(interaction, describe_check_failure(original))
            return

        command_name = (
            interaction.command.qualified_name if interaction.command is not None else "unknown"
        )
        error_reference = new_error_reference()
        if isinstance(original, UserFacingCommandError):
            logger.warning(
                "Application command rejected command=%s guild_id=%s user_id=%s "
                "error_reference=%s error_type=%s",
                command_name,
                interaction.guild_id,
                interaction.user.id,
                error_reference,
                type(original).__name__,
            )
        else:
            logger.error(
                "Application command failed command=%s guild_id=%s user_id=%s error_reference=%s",
                command_name,
                interaction.guild_id,
                interaction.user.id,
                error_reference,
                exc_info=(type(original), original, original.__traceback__),
            )
        await send_ephemeral_error(
            interaction,
            build_failure_message(original, error_reference),
        )


class MarwieBot(commands.Bot):
    database: Database | None
    runtime: BotRuntime | None

    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.members = False
        intents.presences = False
        intents.message_content = settings.enable_message_content
        intents.voice_states = True

        if settings.cutover_read_only:
            # Background schedulers can persist state even when nobody invokes a
            # command. Disable them for the short migration window as well.
            settings.enable_background_tasks = False

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            tree_cls=MarwieCommandTree,
        )
        self.settings = settings
        self.database = None
        self.runtime = None

    async def _sync_application_commands(self) -> None:
        try:
            if self.settings.command_guild_id is not None:
                guild = discord.Object(id=self.settings.command_guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                logger.info(
                    "Synced %s commands to guild %s",
                    len(synced),
                    self.settings.command_guild_id,
                )
            else:
                synced = await self.tree.sync()
                logger.info("Synced %s global commands", len(synced))
        except (app_commands.AppCommandError, discord.HTTPException):
            logger.exception(
                "Application command sync failed; continuing startup with the previously registered Discord command set"
            )

    async def setup_hook(self) -> None:
        logger.info("Applying database migrations")
        await upgrade_database(self.settings.database_url)
        logger.info("Database migrations are current")

        self.database = Database(
            self.settings.database_url,
            read_only=self.settings.cutover_read_only,
        )
        self.runtime = BotRuntime.create(self.database, self.settings)
        if self.settings.cutover_read_only:
            logger.warning(
                "CUTOVER_READ_ONLY is enabled: slash commands and background tasks are disabled, "
                "and SQLite application sessions are query-only"
            )

        for extension in EXTENSIONS:
            await self.load_extension(extension)
            logger.info("Loaded extension %s", extension)

        wrapped = install_command_confirmations(self.tree)
        logger.info("Installed confirmation flow for %s application commands", wrapped)

        if not self.settings.sync_commands:
            logger.info("Command sync disabled")
            return

        await self._sync_application_commands()

    async def on_ready(self) -> None:
        logger.info("Bot ready as %s", self.user)

    async def close(self) -> None:
        candidate_guild_ids = [guild.id for guild in self.guilds]
        runtime = self.runtime
        settings = self.settings
        try:
            await super().close()
        finally:
            if runtime is not None and not settings.cutover_read_only:
                active_guild_ids: list[int] = []
                for guild_id in candidate_guild_ids:
                    try:
                        snapshot = await runtime.telemetry_filter.get_or_load(guild_id)
                    except Exception:
                        logger.exception(
                            "Could not resolve passive telemetry eligibility during shutdown guild_id=%s",
                            guild_id,
                        )
                        continue
                    if snapshot.passive_active:
                        active_guild_ids.append(guild_id)
                await runtime.telemetry_collector.shutdown_flush(active_guild_ids)
            if self.database is not None:
                await self.database.close()
                self.database = None
            self.runtime = None
