from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.tickets.operations import TicketOperations
from marwie_bot.features.tickets.permissions import TicketAccessError, TicketPrivacy
from marwie_bot.features.tickets.service import TicketService, TicketTypeRecord
from marwie_bot.features.tickets.views import (
    StaffCloseModal,
    StaffContinueView,
    TicketContinueView,
    TicketControlsView,
    TicketIntakeModal,
    TicketPanelView,
    TicketPersistentPanel,
    TicketStaffView,
    ticket_item_type,
)
from marwie_bot.runtime import require_runtime

logger = logging.getLogger(__name__)


class TicketsCog(commands.Cog):
    ticket_type_group = app_commands.Group(
        name="ticket-type",
        description="Manage support topics.",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )
    ticket_panel_group = app_commands.Group(
        name="ticket-panel",
        description="Manage the support panel.",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    ticket_group = app_commands.Group(
        name="ticket",
        description="Repair tickets.",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    def __init__(
        self,
        bot: commands.Bot,
        tickets: TicketService,
        resources: ResourceService,
        features: FeatureConfigService,
        operations: TicketOperations | None = None,
    ) -> None:
        self.bot = bot
        self.tickets = tickets
        self.resources = resources
        self.features = features
        self.operations = operations
        self._recovery_lock = asyncio.Lock()
        self._export_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._read_only = bool(getattr(getattr(bot, "settings", None), "cutover_read_only", False))

    async def _maintenance_blocked(self, interaction: discord.Interaction) -> bool:
        if not self._read_only:
            return False
        await interaction.response.send_message(
            "Rob-bot is in read-only maintenance.", ephemeral=True
        )
        return True

    @ticket_type_group.command(name="add", description="Add or update a support topic.")
    @app_commands.checks.has_permissions(administrator=True)
    async def ticket_type_add(
        self,
        interaction: discord.Interaction,
        key: app_commands.Range[str, 1, 32],
        label: app_commands.Range[str, 1, 80],
        description: app_commands.Range[str, 1, 200],
    ) -> None:
        if await self._maintenance_blocked(interaction):
            return
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        try:
            record = await self.tickets.upsert_type(
                interaction.guild_id, str(key), str(label), str(description)
            )
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Topic `{record.key}` saved. Run `/ticket-panel post` to refresh.", ephemeral=True
        )

    @ticket_type_group.command(name="disable", description="Disable a support topic.")
    @app_commands.checks.has_permissions(administrator=True)
    async def ticket_type_disable(
        self, interaction: discord.Interaction, key: app_commands.Range[str, 1, 32]
    ) -> None:
        if await self._maintenance_blocked(interaction):
            return
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        changed = await self.tickets.disable_type(interaction.guild_id, str(key))
        message = (
            f"Topic `{key}` disabled. Run `/ticket-panel post` to refresh."
            if changed
            else f"No topic `{key}` found."
        )
        await interaction.response.send_message(message, ephemeral=True)

    @ticket_type_group.command(name="list", description="List enabled support topics.")
    @app_commands.checks.has_permissions(administrator=True)
    async def ticket_type_list(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        items = await self.tickets.list_types(interaction.guild_id)
        text = "\n".join(f"**{item.label}** (`{item.key}`): {item.description}" for item in items)
        await interaction.response.send_message(text or "No enabled topics.", ephemeral=True)

    @ticket_panel_group.command(name="post", description="Post or refresh the support panel.")
    @app_commands.checks.has_permissions(administrator=True)
    async def post_panel(self, interaction: discord.Interaction) -> None:
        if await self._maintenance_blocked(interaction):
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return
        if self.operations is None:
            await interaction.response.send_message(
                "Ticket service is unavailable.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await self.operations.refresh_panel(guild)
        except TicketAccessError as error:
            await interaction.followup.send(str(error), ephemeral=True)
        except discord.HTTPException:
            await interaction.followup.send(
                "Could not verify the panel. Use `/ticket repair`.", ephemeral=True
            )
        else:
            await interaction.followup.send(
                f"Ticket panel ready: <#{result['channel_id']}>.", ephemeral=True
            )

    @ticket_group.command(name="repair", description="Review access or repair tickets.")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Review access", value="review-access"),
            app_commands.Choice(name="Use existing panel", value="adopt-panel"),
            app_commands.Choice(name="Use existing header", value="adopt-header"),
            app_commands.Choice(name="Retry ticket or panel", value="retry"),
            app_commands.Choice(name="Release unused reservation", value="release-creation"),
        ]
    )
    async def ticket_repair(
        self,
        interaction: discord.Interaction,
        action: str,
        ticket: str | None = None,
        message: str | None = None,
    ) -> None:
        if await self._maintenance_blocked(interaction):
            return
        guild = interaction.guild
        ops = self.operations
        if guild is None or ops is None:
            await interaction.response.send_message("Ticket repair is unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            actor = await ops.privacy.member(guild, interaction.user.id)
            if actor is None or not await ops.privacy.administrator(guild, actor):
                raise TicketAccessError("Administrator permission is required.")
            ticket_id = int(ticket) if ticket and ticket.isdecimal() else None
            message_id = int(message) if message and message.isdecimal() else None
            if (
                ticket is not None and (ticket_id is None or ticket_id <= 0 or ticket_id >= 2**63)
            ) or (
                message is not None
                and (message_id is None or message_id <= 0 or message_id >= 2**64)
            ):
                raise TicketAccessError("Enter positive numeric ticket and message IDs.")
            if action == "review-access" and ticket is None and message is None:
                async with self.tickets.guild_lock(guild.id):
                    await ops.privacy.review_access(guild)
                reply = "Ticket access verified. Run `/ticket-panel post`."
            elif action == "adopt-panel" and ticket is None and message_id is not None:
                result = await ops.adopt_panel(guild, message_id)
                reply = f"Panel adopted ({result['message_id']}). Remove any other panels."
            elif action == "adopt-header" and ticket_id is not None and message_id is not None:
                await ops.adopt_header(guild, ticket_id, message_id)
                reply = f"Header adopted for ticket #{ticket_id}."
            elif action == "release-creation" and message is None and ticket_id is not None:
                await ops.release_creation(guild, ticket_id, interaction.user.id)
                reply = f"Ticket #{ticket_id} reservation released. No channel found."
            elif action == "retry" and message is None and ticket_id is not None:
                await ops.repair_ticket(guild, ticket_id, interaction.user.id)
                reply = f"Ticket #{ticket_id} repaired."
                repaired = await ops.repo.get(guild.id, ticket_id)
                if repaired is not None and repaired.status == "closed":
                    exports = await ops.repo.exports_for_ticket(guild.id, ticket_id)
                    if exports and exports[-1].status in (
                        "pending",
                        "capturing",
                        "sending",
                        "ambiguous",
                    ):
                        reply += " " + await ops.process_export(guild, ticket_id)
            elif action == "retry" and message is None and ticket_id is None:
                await ops.refresh_panel(guild, retry_missing=True)
                reply = "Panel repaired."
            else:
                raise TicketAccessError(
                    "Invalid action or IDs. Supply only the IDs required by the selected action."
                )
        except TicketAccessError as error:
            reply = str(error)
        except discord.HTTPException:
            reply = "Could not confirm the Discord change. Inspect it before retrying."
        except Exception as error:
            logger.error("Ticket repair failed in guild %s (%s)", guild.id, type(error).__name__)
            reply = "Could not confirm the repair. Contact an administrator."
        await interaction.followup.send(reply, ephemeral=True)

    async def legacy_panel(self, interaction: discord.Interaction) -> None:
        if await self._maintenance_blocked(interaction):
            return
        ops = self.operations
        if ops is None or interaction.guild_id is None:
            await self._disabled_control(interaction)
            return
        await interaction.response.defer(ephemeral=True)
        state = await ops.repo.guild_state(interaction.guild_id)
        if state and state.panel_channel_id and state.panel_message_id and not state.panel_pending:
            text = f"Use the [current ticket panel](https://discord.com/channels/{interaction.guild_id}/{state.panel_channel_id}/{state.panel_message_id})."
        else:
            text = "Tickets are temporarily unavailable. Contact staff."
        await interaction.followup.send(text, ephemeral=True)

    async def select_topic(self, interaction: discord.Interaction, type_key: str) -> None:
        ops = self.operations
        if (
            ops is None
            or interaction.guild_id is None
            or interaction.channel_id is None
            or interaction.message is None
        ):
            await self._disabled_control(interaction)
            return
        if ops.read_only:
            await self._disabled_control(interaction)
            return
        modal = TicketIntakeModal(
            interaction.user.id,
            interaction.guild_id,
            interaction.channel_id,
            interaction.message.id,
            type_key,
            self.submit_intake,
        )
        try:
            await asyncio.wait_for(
                ops.validate_selection(
                    interaction.guild_id, interaction.channel_id, interaction.message.id, type_key
                ),
                timeout=0.5,
            )
        except TimeoutError:
            await interaction.response.send_message(
                "Ready to open your ticket.", view=TicketContinueView(modal), ephemeral=True
            )
        except TicketAccessError as error:
            await interaction.response.send_message(error.member_message, ephemeral=True)
        else:
            await interaction.response.send_modal(modal)

    async def submit_intake(
        self,
        interaction: discord.Interaction,
        panel_channel_id: int,
        panel_message_id: int,
        type_key: str,
        subject: str,
        description: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        ops = self.operations
        guild = interaction.guild
        if ops is None or guild is None:
            await interaction.followup.send(
                "Tickets are temporarily unavailable. Contact staff.", ephemeral=True
            )
            return
        try:
            reply = await ops.open_ticket(
                guild,
                interaction.user.id,
                panel_channel_id,
                panel_message_id,
                type_key,
                subject,
                description,
            )
        except TicketAccessError as error:
            reply = error.member_message
        except discord.HTTPException:
            reply = "Could not confirm your ticket. Contact staff before retrying."
        except Exception as error:
            logger.error(
                "Ticket intake failed in guild %s" + " (%s)", guild.id, type(error).__name__
            )
            reply = "Could not confirm your ticket. Contact staff before retrying."
        await interaction.followup.send(
            reply, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def staff_control(self, interaction: discord.Interaction, action: str) -> None:
        await interaction.response.defer(ephemeral=True)
        ops, guild, message, channel_id = (
            self.operations,
            interaction.guild,
            interaction.message,
            interaction.channel_id,
        )
        if ops is None or guild is None or channel_id is None or message is None:
            await interaction.followup.send(
                "Ticket controls are unavailable. Contact staff.", ephemeral=True
            )
            return
        try:
            if action == "close":
                record = await ops.staff_record(guild, interaction.user.id, channel_id, message.id)
                if record.status not in ("open", "claimed"):
                    raise TicketAccessError("This ticket is not open.")
                modal = StaffCloseModal(
                    interaction.user.id,
                    guild.id,
                    channel_id,
                    message.id,
                    record.version,
                    self.submit_close,
                )
                await interaction.followup.send(
                    "Close this ticket?", view=StaffContinueView(modal), ephemeral=True
                )
                return
            if action == "retry":
                reply = await ops.retry_transcript(
                    guild, interaction.user.id, channel_id, message.id
                )
            else:
                reply = await ops.staff_action(
                    guild, interaction.user.id, channel_id, message.id, action
                )
        except TicketAccessError as error:
            reply = str(error)
        except discord.HTTPException:
            reply = "Could not confirm the change. Ask an administrator to repair it."
        except Exception as error:
            logger.error(
                "Ticket staff action failed in guild %s" + " (%s)", guild.id, type(error).__name__
            )
            reply = "Could not confirm the change. Ask an administrator to repair it."
        await interaction.followup.send(
            reply, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def submit_close(
        self,
        interaction: discord.Interaction,
        channel_id: int,
        header_id: int,
        version: int,
        reason: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        ops, guild = self.operations, interaction.guild
        if ops is None or guild is None or interaction.channel_id != channel_id:
            await interaction.followup.send(
                "Ticket controls are unavailable. Contact staff.", ephemeral=True
            )
            return
        try:
            reply = await ops.staff_action(
                guild,
                interaction.user.id,
                channel_id,
                header_id,
                "close",
                reason=reason,
                version=version,
            )
        except TicketAccessError as error:
            reply = str(error)
        except discord.HTTPException:
            reply = "Could not confirm closure. Ask an administrator to repair it."
        except Exception as error:
            logger.error(
                "Ticket close failed in guild %s" + " (%s)", guild.id, type(error).__name__
            )
            reply = "Could not confirm closure. Ask an administrator to repair it."
        await interaction.followup.send(
            reply, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
        if reply.startswith("Ticket closed.") and ops.background_enabled and not ops.read_only:
            record = await ops.repo.get_by_channel(channel_id)
            if record is not None and record.guild_id == guild.id and record.status == "closed":
                self._queue_export(guild, record.id)

    def _queue_export(self, guild: discord.Guild, ticket_id: int) -> None:
        ops = self.operations
        key = (guild.id, ticket_id)
        if ops is None or ops.read_only or not ops.background_enabled or key in self._export_tasks:
            return

        async def worker() -> None:
            try:
                await ops.process_export(guild, ticket_id)
            except (TicketAccessError, discord.HTTPException):
                logger.warning("Ticket %s export needs repair in guild %s", ticket_id, guild.id)
            except Exception as error:
                logger.error(
                    "Ticket %s export failed in guild %s" + " (%s)",
                    ticket_id,
                    guild.id,
                    type(error).__name__,
                )
            finally:
                self._export_tasks.pop(key, None)

        self._export_tasks[key] = asyncio.create_task(worker())

    async def cog_unload(self) -> None:
        tasks = list(self._export_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _disabled_control(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            "Ticket controls are unavailable. Contact staff.", ephemeral=True
        )

    async def _disabled_close(self, interaction: discord.Interaction, reason: str) -> None:
        await self._disabled_control(interaction)

    async def _recover(self) -> None:
        ops = self.operations
        if (
            ops is None
            or ops.read_only
            or not ops.background_enabled
            or self._recovery_lock.locked()
        ):
            return
        async with self._recovery_lock:
            for guild in self.bot.guilds:
                try:
                    await ops.recover_missing(guild)
                    pending = [
                        row
                        for row in await ops.repo.list_tickets(guild.id)
                        if row.status == "provisioning"
                        or row.pending_action
                        or row.pending_phase == "header_update"
                    ][:50]
                    for record in pending:
                        try:
                            await ops.repair_ticket(guild, record.id)
                        except (TicketAccessError, discord.HTTPException):
                            logger.warning(
                                "Pending ticket %s needs repair in guild %s", record.id, guild.id
                            )
                    queued = 0
                    for closed in [
                        row
                        for row in await ops.repo.list_tickets(guild.id)
                        if row.status == "closed"
                    ]:
                        exports = await ops.repo.exports_for_ticket(guild.id, closed.id)
                        if exports and exports[-1].status in (
                            "pending",
                            "capturing",
                            "sending",
                            "ambiguous",
                        ):
                            self._queue_export(guild, closed.id)
                            queued += 1
                            if queued >= 50:
                                break
                    state = await ops.repo.guild_state(guild.id)
                    if state is not None and state.panel_pending:
                        await ops.refresh_panel(guild)
                except (TicketAccessError, discord.HTTPException):
                    logger.warning("Ticket recovery requires repair in guild %s", guild.id)
                except Exception as error:
                    logger.error(
                        "Ticket recovery failed in guild %s" + " (%s)",
                        guild.id,
                        type(error).__name__,
                    )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self._recover()

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        await self._recover()

    async def show_ticket_types(self, interaction: discord.Interaction) -> None:
        await self.legacy_panel(interaction)

    async def create_ticket(self, interaction: discord.Interaction, type_key: str) -> None:
        # V1 selects cannot supply the required intake form or current panel identity.
        await self.legacy_panel(interaction)

    async def claim_ticket(self, interaction: discord.Interaction) -> None:
        await self.legacy_header(interaction)

    async def close_ticket(self, interaction: discord.Interaction, reason: str) -> None:
        await self.legacy_header(interaction)

    async def reopen_ticket(self, interaction: discord.Interaction) -> None:
        await self.legacy_header(interaction)

    async def legacy_header(self, interaction: discord.Interaction) -> None:
        if await self._maintenance_blocked(interaction):
            return
        await interaction.response.send_message(
            "This control is outdated. Use the current header or ask an administrator to adopt it.",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if self._read_only:
            return
        if self.operations is not None:
            await self.operations.channel_deleted(channel.guild.id, channel.id)
            return


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "TicketsCog")
    operations = TicketOperations(
        runtime.tickets,
        runtime.ticket_repository,
        runtime.resources,
        runtime.features,
        TicketPrivacy(runtime.ticket_repository, runtime.resources),
        read_only=runtime.settings.cutover_read_only,
        background_enabled=runtime.settings.enable_background_tasks,
    )
    cog = TicketsCog(bot, runtime.tickets, runtime.resources, runtime.features, operations)
    item_type = ticket_item_type(cog.select_topic, cog.staff_control)
    bot.add_dynamic_items(item_type)
    operations.panel_view = lambda types, marker: TicketPersistentPanel(
        types, cog.select_topic, marker=marker, item_type=item_type
    )
    operations.staff_view = lambda record: TicketStaffView(
        record, cog.staff_control, item_type=item_type
    )
    operations.message_content = (
        runtime.settings.enable_message_content and bot.intents.message_content
    )
    bot.add_view(TicketStaffView(None, cog.staff_control))
    runtime.ticket_panel_opener = cog.legacy_panel
    runtime.ticket_panel_refresh = operations.refresh_panel
    bot.add_view(TicketPanelView(on_open=cog.legacy_panel))
    bot.add_view(
        TicketPersistentPanel(
            [TicketTypeRecord(0, "unavailable", "Unavailable", "Refresh the panel", True)],
            cog.select_topic,
        )
    )
    bot.add_view(
        TicketControlsView(
            on_claim=cog.legacy_header,
            on_close=cog.close_ticket,
            on_reopen=cog.legacy_header,
        )
    )
    await bot.add_cog(cog)
