from __future__ import annotations

import asyncio
import io
import logging
from base64 import urlsafe_b64encode
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from uuid import uuid4

import discord

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.tickets.permissions import (
    TICKET_TOPIC_PREFIX,
    StaffAccess,
    TicketAccessError,
    TicketExportSetup,
    TicketPrivacy,
    TicketSetup,
    TicketStaffSetup,
    is_ticket_topic,
    private_overwrites,
    verify_create_overwrites,
    verify_ticket_access,
)
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository
from marwie_bot.features.tickets.service import (
    TicketExportRecord,
    TicketRecord,
    TicketService,
    TicketTypeRecord,
)
from marwie_bot.features.tickets.transcript import (
    TranscriptCaptureError,
    capture_boundary,
    capture_transcript,
    manifest,
)

logger = logging.getLogger(__name__)
PANEL_PREFIX = "marwie:ticket-panel:v2:"
PANEL_COMPACT_PREFIX = "Panel: "
HEADER_PREFIX = "marwie:ticket-header:v2:"
NO_MENTIONS = discord.AllowedMentions.none()
PANEL_HISTORY_LIMIT = 500


def message_marker(message: discord.Message, marker: str) -> bool:
    return any(embed.footer.text == marker for embed in message.embeds)


def panel_footer(marker: str) -> str:
    # Preserve every bit of the durable UUID and the exact legacy format for
    # noncanonical markers. No shortened hashes or persisted-state changes.
    try:
        raw = bytes.fromhex(marker)
    except ValueError:
        return PANEL_PREFIX + marker
    if len(raw) != 16 or raw.hex() != marker:
        return PANEL_PREFIX + marker
    return PANEL_COMPACT_PREFIX + urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def panel_marker_matches(message: discord.Message, marker: str) -> bool:
    return message_marker(message, panel_footer(marker)) or message_marker(
        message, PANEL_PREFIX + marker
    )


def has_control(message: discord.Message, *ids: str) -> bool:
    return any(
        getattr(child, "custom_id", None) in ids
        for row in message.components
        for child in getattr(row, "children", ())
    )


class TicketOperations:
    """Serialize external ticket operations outside database transactions."""

    def __init__(
        self,
        tickets: TicketService,
        repo: SQLAlchemyTicketRepository,
        resources: ResourceService,
        features: FeatureConfigService,
        privacy: TicketPrivacy,
        *,
        read_only: bool = False,
        background_enabled: bool = True,
        panel_view: Callable[[list[TicketTypeRecord]], discord.ui.View] | None = None,
    ) -> None:
        self.tickets = tickets
        self.repo = repo
        self.resources = resources
        self.features = features
        self.privacy = privacy
        self.read_only = read_only
        self.background_enabled = background_enabled
        self.panel_view = panel_view
        self.message_content = False
        self._export_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._export_limit = asyncio.Semaphore(2)
        self.staff_view: Callable[[TicketRecord], discord.ui.View] | None = None

    def writable(self) -> None:
        if self.read_only:
            raise TicketAccessError("Rob-bot is in read-only maintenance.")

    @staticmethod
    def _author(guild: discord.Guild, message: discord.Message) -> bool:
        return guild.me is not None and message.author.id == guild.me.id

    async def _panel_channel(self, guild: discord.Guild) -> discord.TextChannel:
        mappings = {
            row.key: row.discord_id for row in await self.resources.list_for_guild(guild.id)
        }
        panel_id = mappings.get(ResourceKey.TICKET_PANEL)
        if panel_id is None:
            raise TicketAccessError("Configure the ticket panel channel first.")
        if panel_id in await self.repo.protected_channel_ids(guild.id):
            raise TicketAccessError(
                "The panel cannot be posted in a ticket or historical transcript log."
            )
        if any(
            panel_id == mappings.get(key)
            for key in (
                ResourceKey.TICKET_LOGS,
                ResourceKey.MESSAGE_LOG,
                ResourceKey.TICKET_CATEGORY,
            )
        ):
            raise TicketAccessError(
                "The panel cannot share a sensitive ticket or general log destination."
            )
        channel = await self.privacy.channel(guild, panel_id)
        if channel is None or is_ticket_topic(channel.topic):
            raise TicketAccessError("The configured panel channel is missing or unsafe.")
        if guild.me is None:
            raise TicketAccessError("Rob-bot membership is unavailable.")
        permissions = channel.permissions_for(guild.me)
        if not (
            permissions.view_channel
            and permissions.send_messages
            and permissions.embed_links
            and permissions.read_message_history
        ):
            raise TicketAccessError("Rob-bot cannot read and post in the panel channel.")
        return channel

    async def _render_panel(
        self, guild: discord.Guild, marker: str
    ) -> tuple[discord.Embed, discord.ui.View | None]:
        types = await self.tickets.list_types(guild.id)
        enabled = (await self.features.get(guild.id, FeatureName.TICKETS, fresh=True)).enabled
        reason = "Ticket intake is temporarily unavailable. Contact server staff."
        view = None
        if enabled and 0 < len(types) <= 25 and self.panel_view is not None:
            try:
                await self.privacy.setup(guild)
            except (TicketAccessError, discord.HTTPException):
                pass
            else:
                view = self.panel_view(types)
                reason = "Choose a topic to open a private support ticket. All configured support staff and server administrators may have access."
        embed = discord.Embed(
            title="Support tickets", description=reason, color=discord.Color.blurple()
        )
        embed.set_footer(text=panel_footer(marker))
        return embed, view

    async def _scan_panel(
        self, guild: discord.Guild, channel: discord.TextChannel, marker: str | None
    ) -> tuple[list[discord.Message], list[discord.Message]]:
        matching: list[discord.Message] = []
        other: list[discord.Message] = []
        count = 0
        async for message in channel.history(limit=PANEL_HISTORY_LIMIT + 1):
            count += 1
            if count > PANEL_HISTORY_LIMIT:
                raise TicketAccessError(
                    "Panel history is too large to prove absence. Use /ticket repair adopt-panel with the message ID."
                )
            if not self._author(guild, message):
                continue
            if marker is not None and panel_marker_matches(message, marker):
                matching.append(message)
            elif has_control(message, "marwie:ticket:open", "marwie:ticket:type:v2") or any(
                (embed.footer.text or "").startswith((PANEL_PREFIX, PANEL_COMPACT_PREFIX))
                for embed in message.embeds
            ):
                other.append(message)
        return matching, other

    async def _fetch_message(
        self, channel: discord.TextChannel, message_id: int
    ) -> discord.Message | None:
        try:
            return await channel.fetch_message(message_id)
        except discord.NotFound:
            return None

    async def _edit_panel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        message: discord.Message,
        marker: str,
    ) -> dict[str, int]:
        embed, view = await self._render_panel(guild, marker)
        await message.edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
        return {"channel_id": channel.id, "message_id": message.id}

    async def refresh_panel(
        self, guild: discord.Guild, *, retry_missing: bool = False
    ) -> dict[str, int]:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            channel = await self._panel_channel(guild)
            state = await self.repo.guild_state(guild.id)
            marker: str | None = None
            if state is not None and state.panel_channel_id not in (None, channel.id):
                if state.panel_pending:
                    raise TicketAccessError(
                        "A pending panel exists in the old channel. Repair it before remapping."
                    )
                assert state.panel_channel_id is not None
                old = await self.privacy.channel(guild, state.panel_channel_id)
                if old is not None and state.panel_message_id is not None:
                    previous = await self._fetch_message(old, state.panel_message_id)
                    if previous is not None:
                        raise TicketAccessError(
                            f"The old panel still exists ({previous.id}). Retire it manually before posting in the new channel."
                        )
            if state is not None and state.panel_channel_id == channel.id:
                if state.panel_message_id is not None:
                    message = await self._fetch_message(channel, state.panel_message_id)
                    if message is not None:
                        if not self._author(guild, message) or not state.panel_marker:
                            raise TicketAccessError(
                                "The stored panel identity cannot be verified. Use administrator repair."
                            )
                        marked = panel_marker_matches(message, state.panel_marker)
                        if not marked and not (
                            state.panel_pending
                            and has_control(message, "marwie:ticket:open", "marwie:ticket:type:v2")
                        ):
                            raise TicketAccessError(
                                "The stored panel identity cannot be verified. Use administrator repair."
                            )
                        result = await self._edit_panel(guild, channel, message, state.panel_marker)
                        if state.panel_pending:
                            await self.repo.patch_guild(
                                guild.id, panel_message_id=message.id, panel_pending=False
                            )
                        return result
                if state.panel_pending and state.panel_marker:
                    matches, others = await self._scan_panel(guild, channel, state.panel_marker)
                    if len(matches) > 1 or (matches and others):
                        raise TicketAccessError(
                            "Multiple panels found. Inspect and retire duplicates before repair."
                        )
                    if not matches:
                        if not retry_missing or others:
                            raise TicketAccessError(
                                "Panel publication is pending or ambiguous. Inspect the channel before repair."
                            )
                        # An administrator explicitly retried after inspection. Old controls
                        # remain unusable unless their exact message becomes canonical.
                        marker = state.panel_marker
                    else:
                        message = matches[0]
                        result = await self._edit_panel(guild, channel, message, state.panel_marker)
                        await self.repo.patch_guild(
                            guild.id, panel_message_id=message.id, panel_pending=False
                        )
                        return result
            if marker is None:
                matches, others = await self._scan_panel(guild, channel, None)
                if matches or others:
                    ids = ", ".join(str(m.id) for m in matches + others)
                    raise TicketAccessError(
                        f"Existing panels found ({ids[:500]}). Use /ticket repair adopt-panel."
                    )
                marker = uuid4().hex
                if not await self.repo.begin_panel(
                    guild.id, channel.id, marker, state.version if state else None
                ):
                    raise TicketAccessError("Panel state changed. Retry refresh.")
            embed, view = await self._render_panel(guild, marker)
            try:
                if view is None:
                    message = await channel.send(
                        embed=embed, allowed_mentions=NO_MENTIONS, nonce=marker[:25]
                    )
                else:
                    message = await channel.send(
                        embed=embed, view=view, allowed_mentions=NO_MENTIONS, nonce=marker[:25]
                    )
            except (discord.Forbidden, discord.NotFound) as error:
                await self.repo.patch_guild(guild.id, panel_pending=False)
                raise TicketAccessError(
                    "Discord rejected panel publication. Fix channel permissions and retry."
                ) from error
            if not self._author(guild, message) or not panel_marker_matches(message, marker):
                raise TicketAccessError(
                    "Panel publication could not be verified. Use administrator repair."
                )
            await self.repo.patch_guild(guild.id, panel_message_id=message.id, panel_pending=False)
            return {"channel_id": channel.id, "message_id": message.id}

    async def adopt_panel(self, guild: discord.Guild, message_id: int) -> dict[str, int]:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            channel = await self._panel_channel(guild)
            message = await self._fetch_message(channel, message_id)
            if message is None or not self._author(guild, message):
                raise TicketAccessError(
                    "The selected panel is not a Rob-bot message in the configured channel."
                )
            state = await self.repo.guild_state(guild.id)
            pending_here = bool(
                state and state.panel_pending and state.panel_channel_id == channel.id
            )
            matching = bool(
                state
                and state.panel_marker
                and state.panel_channel_id == channel.id
                and panel_marker_matches(message, state.panel_marker)
            )
            recognized = has_control(message, "marwie:ticket:open", "marwie:ticket:type:v2")
            if (
                state is not None
                and state.panel_pending
                and not (
                    pending_here
                    and (
                        (state.panel_message_id == message.id and (matching or recognized))
                        or (state.panel_message_id is None and matching)
                    )
                )
            ):
                raise TicketAccessError(
                    "The pending panel must be reconciled before adopting another message."
                )
            if not matching and not recognized:
                raise TicketAccessError(
                    "The selected message has no recognized ticket panel control."
                )
            marker = state.panel_marker if state and (matching or pending_here) else uuid4().hex
            assert marker is not None
            # Persist intent before editing, so a lost response is recoverable.
            await self.repo.patch_guild(
                guild.id,
                panel_channel_id=channel.id,
                panel_message_id=message.id,
                panel_marker=marker,
                panel_pending=True,
            )
            result = await self._edit_panel(guild, channel, message, marker)
            await self.repo.patch_guild(guild.id, panel_message_id=message.id, panel_pending=False)
            return result

    async def adopt_header(self, guild: discord.Guild, ticket_id: int, message_id: int) -> None:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            setup = await self.privacy.staff_setup(guild)
            record = await self.repo.get(guild.id, ticket_id)
            if (
                record is None
                or record.channel_id is None
                or record.status not in ("open", "claimed", "closed")
                or record.pending_action
            ):
                raise TicketAccessError("This ticket is not eligible for header adoption.")
            channel = await self.privacy.channel(guild, record.channel_id)
            if channel is None:
                raise TicketAccessError("The ticket channel is missing.")
            opener = await self.privacy.member(guild, record.opener_id)
            verify_ticket_access(
                channel,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=record.status == "closed",
                opener=opener,
            )
            message = await self._fetch_message(channel, message_id)
            if (
                message is None
                or not self._author(guild, message)
                or not message.embeds
                or not (
                    has_control(
                        message,
                        "marwie:ticket:claim",
                        "marwie:ticket:close",
                        "marwie:ticket:reopen",
                    )
                    or (
                        record.operation_marker
                        and message_marker(message, HEADER_PREFIX + record.operation_marker)
                    )
                )
            ):
                raise TicketAccessError("Select a Rob-bot ticket header from this ticket channel.")
            marker = record.operation_marker or uuid4().hex
            pending = await self.repo.patch_ticket(
                guild.id,
                record.id,
                record.version,
                operation_marker=marker,
                pending_phase="header_adoption",
            )
            if pending is None:
                raise TicketAccessError("Ticket state changed; retry repair.")
            embed = message.embeds[0].copy()
            embed.set_footer(text=HEADER_PREFIX + marker)
            await message.edit(
                embed=embed,
                view=self.staff_view(record) if self.staff_view else None,
                allowed_mentions=NO_MENTIONS,
            )
            if (
                await self.repo.patch_ticket(
                    guild.id,
                    record.id,
                    pending.version,
                    header_message_id=message.id,
                    pending_phase=None,
                )
                is None
            ):
                raise TicketAccessError("Header adoption is pending verification.")

    async def is_current_panel(self, guild_id: int, channel_id: int, message_id: int) -> bool:
        state = await self.repo.guild_state(guild_id)
        return bool(
            state
            and not state.panel_pending
            and state.panel_channel_id == channel_id
            and state.panel_message_id == message_id
        )

    async def validate_selection(
        self, guild_id: int, channel_id: int, message_id: int, type_key: str
    ) -> None:
        self.writable()
        if not await self.is_current_panel(guild_id, channel_id, message_id):
            raise TicketAccessError(
                "This ticket panel is no longer current. Use the current panel."
            )
        resource = await self.resources.get(guild_id, ResourceKey.TICKET_PANEL)
        if resource is None or resource.discord_id != channel_id:
            raise TicketAccessError("The ticket panel changed. Ask staff to refresh it.")
        if not (await self.features.get(guild_id, FeatureName.TICKETS, fresh=True)).enabled:
            raise TicketAccessError("Ticket intake is paused. Contact server staff.")
        types = await self.tickets.list_types(guild_id)
        if len(types) > 25 or not any(item.key == type_key for item in types):
            raise TicketAccessError("This topic is unavailable. Ask staff to refresh the panel.")

    async def _patch(self, record: TicketRecord, **values: Any) -> TicketRecord:
        updated = await self.repo.patch_ticket(record.guild_id, record.id, record.version, **values)
        if updated is None:
            raise TicketAccessError(
                f"Ticket #{record.id} changed. Retry or ask an administrator to repair it."
            )
        return updated

    async def _marked_channels(
        self, guild: discord.Guild, record: TicketRecord
    ) -> list[discord.TextChannel]:
        if not record.operation_marker:
            raise TicketAccessError("Ticket operation marker is missing.")
        marker = TICKET_TOPIC_PREFIX + record.operation_marker
        return [
            channel
            for channel in await guild.fetch_channels()
            if isinstance(channel, discord.TextChannel)
            and channel.guild.id == guild.id
            and channel.topic == marker
        ]

    async def _header_matches(
        self, guild: discord.Guild, channel: discord.TextChannel, marker: str
    ) -> list[discord.Message]:
        matches = []
        count = 0
        async for message in channel.history(limit=PANEL_HISTORY_LIMIT + 1):
            count += 1
            if count > PANEL_HISTORY_LIMIT:
                raise TicketAccessError(
                    "Header search is incomplete. Use administrator repair with the exact message ID."
                )
            if self._author(guild, message) and message_marker(message, HEADER_PREFIX + marker):
                matches.append(message)
        return matches

    @staticmethod
    def _opening_embed(record: TicketRecord, topic: TicketTypeRecord) -> discord.Embed:
        if not record.operation_marker or record.subject is None or record.description is None:
            raise TicketAccessError("The ticket intake record is incomplete.")

        def safe(value: str) -> str:
            return discord.utils.escape_mentions(discord.utils.escape_markdown(value))

        embed = discord.Embed(
            title=f"Ticket #{record.id}: {safe(topic.label)}"[:256],
            description=f"**Subject:** {safe(record.subject)}\n\n{safe(record.description)}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Opened by", value=f"<@{record.opener_id}>", inline=True)
        embed.add_field(name="Status", value="Open · unclaimed", inline=True)
        embed.set_footer(text=HEADER_PREFIX + record.operation_marker)
        return embed

    async def _fresh_open_channel(
        self, guild: discord.Guild, record: TicketRecord, setup: TicketSetup, channel_id: int
    ) -> discord.TextChannel:
        channel = await self.privacy.channel(guild, channel_id)
        if (
            channel is None
            or channel.category_id != setup.category.id
            or channel.topic != TICKET_TOPIC_PREFIX + str(record.operation_marker)
        ):
            raise TicketAccessError(f"Ticket #{record.id} channel identity or category changed.")
        opener = await self.privacy.member(guild, record.opener_id)
        if opener is None:
            raise TicketAccessError("Ticket opener membership changed.")
        verify_ticket_access(
            channel,
            guild,
            setup.support_role,
            setup.bot,
            record.opener_id,
            closed=False,
            opener=opener,
        )
        return channel

    async def _resume_create_locked(
        self,
        guild: discord.Guild,
        record: TicketRecord,
        setup: TicketSetup,
        opener: discord.Member,
        topic: TicketTypeRecord,
        *,
        retry_header: bool = False,
    ) -> TicketRecord:
        if record.status != "provisioning" or record.support_role_id != setup.support_role.id:
            raise TicketAccessError(f"Ticket #{record.id} requires an access review.")
        marker = record.operation_marker
        if not marker:
            raise TicketAccessError(f"Ticket #{record.id} has no recovery marker.")
        matches = await self._marked_channels(guild, record)
        if len(matches) > 1:
            raise TicketAccessError(
                f"Multiple channels match ticket #{record.id}. Preserve their contents and ask an administrator to repair it."
            )
        if record.channel_id is None:
            if not matches:
                if record.pending_phase != "reserved":
                    raise TicketAccessError(
                        f"Ticket #{record.id} creation is pending or ambiguous. Ask an administrator to inspect it."
                    )
                overwrites = private_overwrites(
                    guild,
                    setup.support_role,
                    record.opener_id,
                    setup.bot,
                    mention_role=setup.category.permissions_for(setup.bot).mention_everyone,
                )
                verify_create_overwrites(setup.category, setup.bot, overwrites)
                record = await self._patch(record, pending_phase="creating")
                try:
                    await guild.create_text_channel(
                        f"ticket-{record.id}",
                        category=setup.category,
                        topic=TICKET_TOPIC_PREFIX + marker,
                        overwrites=overwrites,
                        reason=f"Support ticket #{record.id}",
                    )
                except (discord.Forbidden, discord.NotFound) as error:
                    if not await self._marked_channels(guild, record):
                        await self.repo.fail_reservation(guild.id, record.id, record.version)
                        raise TicketAccessError(
                            "Discord rejected ticket creation. Contact server staff."
                        ) from error
                    raise TicketAccessError(f"Ticket #{record.id} requires repair.") from error
                matches = await self._marked_channels(guild, record)
                if len(matches) != 1:
                    raise TicketAccessError(
                        f"Ticket #{record.id} channel creation could not be uniquely verified. Ask an administrator to repair it."
                    )
            channel = await self.privacy.channel(guild, matches[0].id)
            if (
                channel is None
                or channel.topic != TICKET_TOPIC_PREFIX + marker
                or channel.category_id != setup.category.id
            ):
                raise TicketAccessError(f"Ticket #{record.id} channel cannot be verified.")
            verify_ticket_access(
                channel,
                guild,
                setup.support_role,
                setup.bot,
                opener.id,
                closed=False,
                opener=opener,
            )
            attached = await self.repo.attach_channel(
                guild.id, record.id, record.version, channel.id
            )
            if attached is None:
                raise TicketAccessError(
                    f"Ticket #{record.id} channel attachment is pending repair."
                )
            record = attached
        else:
            if not matches or matches[0].id != record.channel_id:
                raise TicketAccessError(f"Ticket #{record.id} channel marker requires repair.")
            channel = await self.privacy.channel(guild, record.channel_id)
            if channel is None:
                await self.repo.mark_deleted(record.channel_id)
                raise TicketAccessError(
                    "The pending ticket channel was deleted. Open a new ticket."
                )
        if (
            channel.category_id != setup.category.id
            or channel.topic != TICKET_TOPIC_PREFIX + marker
        ):
            raise TicketAccessError(f"Ticket #{record.id} is no longer in its approved category.")
        verify_ticket_access(
            channel, guild, setup.support_role, setup.bot, opener.id, closed=False, opener=opener
        )
        headers = await self._header_matches(guild, channel, marker)
        if len(headers) > 1:
            raise TicketAccessError(
                f"Ticket #{record.id} has multiple headers. Ask an administrator to repair it."
            )
        if headers:
            header = headers[0]
        elif record.pending_phase == "channel_attached" or (
            retry_header and record.pending_phase == "header_sending"
        ):
            repeated_publication = record.pending_phase == "header_sending"
            record = await self._patch(
                record, pending_phase="header_sending", notification_status="pending"
            )
            embed = self._opening_embed(record, topic)
            kwargs: dict[str, Any] = dict(
                content=None if repeated_publication else f"<@&{setup.support_role.id}>",
                embed=embed,
                allowed_mentions=NO_MENTIONS
                if repeated_publication
                else discord.AllowedMentions(
                    everyone=False, users=False, roles=[setup.support_role], replied_user=False
                ),
                nonce=marker[:25],
            )
            channel = await self._fresh_open_channel(guild, record, setup, channel.id)
            try:
                header = await channel.send(**kwargs)
            except (discord.Forbidden, discord.NotFound) as error:
                if not repeated_publication:
                    await self._patch(
                        record, pending_phase="channel_attached", notification_status="failed"
                    )
                raise TicketAccessError(
                    f"Ticket #{record.id} exists but its opening notification failed. Contact staff for repair."
                ) from error
        else:
            raise TicketAccessError(
                f"Ticket #{record.id} header publication is ambiguous. Ask an administrator to inspect it."
            )
        if not self._author(guild, header) or not message_marker(header, HEADER_PREFIX + marker):
            raise TicketAccessError(f"Ticket #{record.id} header could not be verified.")
        channel = await self._fresh_open_channel(guild, record, setup, channel.id)
        notification = (
            "sent"
            if setup.support_role.id in {role.id for role in header.role_mentions}
            else "ambiguous"
        )
        record = await self._patch(
            record, header_message_id=header.id, notification_status=notification
        )
        opened = await self.repo.finish_open(guild.id, record.id, record.version, header.id)
        if opened is None:
            raise TicketAccessError(f"Ticket #{record.id} opening is pending repair.")
        if self.staff_view is not None:
            await self._update_header_locked(guild, opened, setup, channel)
        return opened

    async def open_ticket(
        self,
        guild: discord.Guild,
        actor_id: int,
        panel_channel_id: int,
        panel_message_id: int,
        type_key: str,
        subject: str,
        description: str,
    ) -> str:
        self.writable()
        subject, description = subject.strip(), description.strip()
        if not 1 <= len(subject) <= 100 or not 1 <= len(description) <= 1000:
            raise TicketAccessError(
                "Enter a subject of 1-100 and a description of 1-1,000 characters."
            )
        async with self.tickets.guild_lock(guild.id):
            await self.validate_selection(guild.id, panel_channel_id, panel_message_id, type_key)
            setup = await self.privacy.setup(guild)
            if setup.panel.id != panel_channel_id:
                raise TicketAccessError("The configured ticket panel changed.")
            opener = await self.privacy.member(guild, actor_id)
            if opener is None:
                raise TicketAccessError("Your server membership could not be verified.")
            topic = next(
                (item for item in await self.tickets.list_types(guild.id) if item.key == type_key),
                None,
            )
            if topic is None:
                raise TicketAccessError("This topic is no longer enabled.")
            for _ in range(2):
                reservation = await self.repo.reserve(
                    guild.id, actor_id, type_key, setup.support_role.id, subject, description
                )
                record = reservation.ticket
                if reservation.conflict or record is None:
                    raise TicketAccessError(
                        "Multiple existing tickets require administrator repair before opening another."
                    )
                if reservation.created:
                    try:
                        opened = await self._resume_create_locked(
                            guild, record, setup, opener, topic
                        )
                    except discord.HTTPException:
                        raise TicketAccessError(
                            f"Ticket #{record.id} creation is pending verification. Contact staff with this reference."
                        ) from None
                    suffix = (
                        ""
                        if opened.notification_status == "sent"
                        else " Staff notification could not be verified; contact staff if needed."
                    )
                    return f"Created <#{opened.channel_id}>.{suffix}"
                if record.channel_id is None:
                    return f"Ticket #{record.id} is already pending. Contact staff with this reference."
                channel = await self.privacy.channel(guild, record.channel_id)
                if channel is None:
                    await self.repo.mark_deleted(record.channel_id)
                    continue
                if record.status not in ("open", "claimed") or record.pending_action:
                    return f"Ticket #{record.id} has a pending operation. Contact staff with this reference."
                verify_ticket_access(
                    channel,
                    guild,
                    setup.support_role,
                    setup.bot,
                    actor_id,
                    closed=False,
                    opener=opener,
                )
                return f"You already have an active ticket: <#{channel.id}>."
            raise TicketAccessError("Ticket state changed. Please retry.")

    async def release_creation(self, guild: discord.Guild, ticket_id: int, actor_id: int) -> None:
        """Explicit administrator repair after inspecting Discord for an unadopted channel."""
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            actor = await self.privacy.member(guild, actor_id)
            if actor is None or not await self.privacy.administrator(guild, actor):
                raise TicketAccessError("Administrator permission is required.")
            record = await self.repo.get(guild.id, ticket_id)
            if (
                record is None
                or record.status != "provisioning"
                or record.channel_id is not None
                or not record.operation_marker
                or record.pending_action != "create"
                or record.pending_phase not in ("reserved", "creating")
            ):
                raise TicketAccessError(
                    "Only a pending creation with no attached channel can be released."
                )
            if record.pending_phase != "reserved":
                raise TicketAccessError(
                    "Creation may already have reached Discord. Keep the uncertain reservation and reconcile any matching channel."
                )
            # A cache miss, Forbidden, or a partial search is never proof of absence.
            marker = TICKET_TOPIC_PREFIX + record.operation_marker
            channels = await guild.fetch_channels()
            if any(
                channel.name == f"ticket-{record.id}" or getattr(channel, "topic", None) == marker
                for channel in channels
            ):
                raise TicketAccessError(
                    "A possible ticket channel exists. Preserve it and reconcile creation."
                )
            if (
                await self.repo.fail_reservation(
                    guild.id, record.id, record.version, actor_id=actor_id
                )
                is None
            ):
                raise TicketAccessError("Ticket state changed. Retry administrator repair.")

    async def recover_creation(
        self, guild: discord.Guild, ticket_id: int, *, actor_id: int | None = None
    ) -> None:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            if actor_id is not None:
                actor = await self.privacy.member(guild, actor_id)
                if actor is None or not await self.privacy.administrator(guild, actor):
                    raise TicketAccessError("Administrator permission is required.")
            record = await self.repo.get(guild.id, ticket_id)
            if record is None or record.status != "provisioning":
                raise TicketAccessError("No pending ticket creation was found.")
            setup = await self.privacy.setup(guild)
            opener = await self.privacy.member(guild, record.opener_id)
            if opener is None:
                raise TicketAccessError(
                    "The ticket opener is no longer a member. Review the reservation manually."
                )
            topic = next(
                (
                    item
                    for item in await self.tickets.list_types(guild.id)
                    if item.key == record.type_key
                ),
                None,
            )
            if (
                topic is None
                or not (await self.features.get(guild.id, FeatureName.TICKETS, fresh=True)).enabled
            ):
                raise TicketAccessError(
                    "Intake or this topic is paused. The pending ticket is preserved."
                )
            await self._resume_create_locked(
                guild, record, setup, opener, topic, retry_header=actor_id is not None
            )

    async def _staff_context(
        self,
        guild: discord.Guild,
        actor_id: int,
        channel_id: int,
        header_id: int,
    ) -> tuple[
        TicketRecord, TicketStaffSetup, discord.TextChannel, discord.Member | None, discord.Message
    ]:
        setup = await self.privacy.staff_setup(guild)
        await self.privacy.staff(guild, actor_id, setup)
        record = await self.repo.get_by_channel(channel_id)
        if (
            record is None
            or record.guild_id != guild.id
            or record.status not in ("open", "claimed", "closed")
        ):
            raise TicketAccessError("This is not an available ticket.")
        if record.support_role_id != setup.support_role.id:
            raise TicketAccessError("Ticket access requires administrator review.")
        if record.pending_action:
            raise TicketAccessError(
                f"Ticket #{record.id} has a pending operation. Ask an administrator to repair it."
            )
        if record.header_message_id != header_id or not record.operation_marker:
            raise TicketAccessError(
                "This ticket header is not current. Use the canonical header or administrator repair."
            )
        channel = await self.privacy.channel(guild, channel_id)
        if channel is None:
            await self.repo.mark_deleted(channel_id)
            raise TicketAccessError("The ticket channel no longer exists.")
        opener = await self.privacy.member(guild, record.opener_id)
        verify_ticket_access(
            channel,
            guild,
            setup.support_role,
            setup.bot,
            record.opener_id,
            closed=record.status == "closed",
            opener=opener,
        )
        header = await self._fetch_message(channel, header_id)
        if (
            header is None
            or not self._author(guild, header)
            or not message_marker(header, HEADER_PREFIX + record.operation_marker)
        ):
            raise TicketAccessError(
                "The ticket header cannot be verified. Ask an administrator to repair it."
            )
        return record, setup, channel, opener, header

    async def staff_record(
        self, guild: discord.Guild, actor_id: int, channel_id: int, header_id: int
    ) -> TicketRecord:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            record, _, _, _, _ = await self._staff_context(guild, actor_id, channel_id, header_id)
            return record

    async def _change_access_locked(
        self,
        guild: discord.Guild,
        record: TicketRecord,
        setup: StaffAccess,
        channel: discord.TextChannel,
        opener: discord.Member | None,
        *,
        closed: bool,
    ) -> discord.TextChannel:
        if not closed and opener is None:
            raise TicketAccessError(
                "The opener is no longer a server member. Reopen cannot proceed."
            )
        try:
            verify_ticket_access(
                channel,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=closed,
                opener=opener,
            )
        except TicketAccessError:
            # Only the exact prior ACL is eligible for mutation. Never repair unrelated grants.
            verify_ticket_access(
                channel,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=not closed,
                opener=opener,
            )
            target = discord.Object(record.opener_id, type=discord.Member)
            replacement = next(
                value
                for key, value in private_overwrites(
                    guild, setup.support_role, record.opener_id, setup.bot, closed=closed
                ).items()
                if key.id == record.opener_id
            )
            overwrites = {
                key: value
                for key, value in channel.overwrites.items()
                if key.id != record.opener_id
            }
            overwrites[target] = replacement
            # A response can be lost after Discord applied the overwrite.
            with suppress(discord.HTTPException):
                await channel.edit(
                    overwrites=overwrites,
                    sync_permissions=False,
                    reason=f"Ticket #{record.id} access transition",
                )
        fresh = await self.privacy.channel(guild, channel.id)
        if fresh is None:
            await self.repo.mark_deleted(channel.id)
            raise TicketAccessError("The ticket channel no longer exists.")
        current_opener = await self.privacy.member(guild, record.opener_id)
        if not closed and current_opener is None:
            raise TicketAccessError(
                f"Ticket #{record.id} reopen remains pending; opener membership changed."
            )
        try:
            verify_ticket_access(
                fresh,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=closed,
                opener=current_opener,
            )
        except TicketAccessError as error:
            raise TicketAccessError(
                f"Ticket #{record.id} access change remains pending. Ask an administrator to repair it."
            ) from error
        return fresh

    async def _update_header_locked(
        self,
        guild: discord.Guild,
        record: TicketRecord,
        setup: StaffAccess,
        channel: discord.TextChannel,
    ) -> bool:
        if not record.operation_marker or record.header_message_id is None:
            return False
        try:
            fresh = await self.privacy.channel(guild, channel.id)
            if fresh is None:
                return False
            opener = await self.privacy.member(guild, record.opener_id)
            verify_ticket_access(
                fresh,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=record.status == "closed",
                opener=opener,
            )
            channel = fresh
            header = await self._fetch_message(channel, record.header_message_id)
            if (
                header is None
                or not self._author(guild, header)
                or not message_marker(header, HEADER_PREFIX + record.operation_marker)
            ):
                return False
            embed = next(
                item.copy()
                for item in header.embeds
                if item.footer.text == HEADER_PREFIX + record.operation_marker
            )
            for index in range(len(embed.fields) - 1, -1, -1):
                if embed.fields[index].name in ("Status", "Transcript"):
                    embed.remove_field(index)
            status = record.status.capitalize()
            if record.claimed_by and record.status != "closed":
                status += f" · assigned to <@{record.claimed_by}>"
            if record.pending_action:
                status += f" · {record.pending_action} pending"
            embed.add_field(name="Status", value=status, inline=True)
            if record.status == "closed":
                exports = await self.repo.exports_for_ticket(guild.id, record.id)
                latest = exports[-1] if exports else None
                state = latest.status if latest else "pending"
                if state == "delivered" and latest and latest.coverage == "complete":
                    label = f"Transcript delivered · export #{latest.id}. Compare current history and preserve attachments before manual deletion."
                elif state in ("failed", "ambiguous", "delivered"):
                    label = f"Transcript incomplete/failed · export #{latest.id if latest else '?'}; keep the channel."
                else:
                    label = "Transcript pending; keep the channel."
                embed.add_field(name="Transcript", value=label, inline=False)
            view = self.staff_view(record) if self.staff_view is not None else None
            await header.edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
            if record.pending_phase == "header_update" and not record.pending_action:
                await self._patch(record, pending_phase=None)
            return True
        except (discord.HTTPException, TicketAccessError):
            return False

    async def _finish_access_locked(
        self,
        guild: discord.Guild,
        record: TicketRecord,
        setup: StaffAccess,
        channel: discord.TextChannel,
        opener: discord.Member | None,
    ) -> tuple[TicketRecord, bool]:
        closing = record.pending_action == "close"
        fresh = await self._change_access_locked(
            guild, record, setup, channel, opener, closed=closing
        )
        if closing:
            done = await self.repo.finish_close(guild.id, record.id, record.version)
        else:
            done = await self.repo.finish_reopen(guild.id, record.id, record.version)
        if done is None:
            raise TicketAccessError(
                f"Ticket #{record.id} access changed but finalization is pending. Use administrator repair."
            )
        return done, await self._update_header_locked(guild, done, setup, fresh)

    async def staff_action(
        self,
        guild: discord.Guild,
        actor_id: int,
        channel_id: int,
        header_id: int,
        action: str,
        *,
        reason: str = "",
        version: int | None = None,
    ) -> str:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            record, setup, channel, opener, _ = await self._staff_context(
                guild, actor_id, channel_id, header_id
            )
            if version is not None and record.version != version:
                raise TicketAccessError(
                    "The ticket changed after confirmation. Open the control again."
                )
            if action == "claim":
                if record.status == "closed" or record.opener_id == actor_id:
                    raise TicketAccessError("Staff cannot claim this ticket.")
                if record.claimed_by is not None:
                    return f"Already claimed by <@{record.claimed_by}>."
                done = await self.repo.set_state(channel.id, "claimed", actor_id)
                if done is None:
                    raise TicketAccessError("The claim could not be confirmed.")
                updated = await self._update_header_locked(guild, done, setup, channel)
                reply = f"Claimed by <@{done.claimed_by}>."
            elif action == "close":
                if record.status == "closed":
                    return "The ticket is already closed."
                pending = await self.repo.begin_close(
                    guild.id, record.id, record.version, actor_id, reason
                )
                if pending is None:
                    raise TicketAccessError("The close could not be reserved.")
                _, updated = await self._finish_access_locked(
                    guild, pending, setup, channel, opener
                )
                reply = "Ticket closed. Transcript pending; keep the channel."
                if opener is not None and (
                    opener.guild_permissions.administrator or guild.owner_id == opener.id
                ):
                    reply += " Discord administrators can still access the channel."
            elif action == "reopen":
                if record.status != "closed":
                    raise TicketAccessError("Only a closed ticket can reopen.")
                if opener is None:
                    raise TicketAccessError("The opener is no longer a server member.")
                pending = await self.repo.begin_reopen(
                    guild.id, record.id, record.version, actor_id
                )
                if pending is None:
                    raise TicketAccessError(
                        "Reopen blocked by another active ticket or pending transcript."
                    )
                _, updated = await self._finish_access_locked(
                    guild, pending, setup, channel, opener
                )
                reply = "Ticket reopened. Prior closure history is preserved."
            else:
                raise TicketAccessError("Unknown ticket control.")
            return reply if updated else reply + " Header update pending; use administrator repair."

    async def _repair_header_locked(
        self,
        guild: discord.Guild,
        record: TicketRecord,
        setup: StaffAccess,
        channel: discord.TextChannel,
        *,
        retry_missing: bool = False,
    ) -> None:
        if not record.operation_marker or record.header_message_id is None:
            raise TicketAccessError("Adopt the exact existing ticket header first.")
        if await self._update_header_locked(guild, record, setup, channel):
            return
        existing = await self._fetch_message(channel, record.header_message_id)
        if existing is not None:
            raise TicketAccessError(
                "The stored header exists but cannot be verified or edited. Use exact header adoption."
            )
        marker = record.operation_marker
        matches = await self._header_matches(guild, channel, marker)
        if len(matches) > 1:
            raise TicketAccessError(
                "Multiple replacement headers found. Inspect and retire duplicates manually."
            )
        if matches:
            header = matches[0]
        else:
            if record.pending_phase == "header_replacing" and not retry_missing:
                raise TicketAccessError(
                    "Header replacement is ambiguous. Inspect the channel before repair."
                )
            record = await self._patch(record, pending_phase="header_replacing")
            embed = discord.Embed(
                title=f"Ticket #{record.id}",
                description="Recovered ticket header. See the channel history for the original intake.",
            )
            embed.set_footer(text=HEADER_PREFIX + marker)
            fresh = await self.privacy.channel(guild, channel.id)
            if fresh is None:
                raise TicketAccessError("Ticket channel no longer exists.")
            opener = await self.privacy.member(guild, record.opener_id)
            verify_ticket_access(
                fresh,
                guild,
                setup.support_role,
                setup.bot,
                record.opener_id,
                closed=record.status == "closed",
                opener=opener,
            )
            channel = fresh
            header = await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
        confirmed = await self._fetch_message(channel, header.id)
        if (
            confirmed is None
            or not self._author(guild, confirmed)
            or not message_marker(confirmed, HEADER_PREFIX + marker)
        ):
            raise TicketAccessError("Replacement header could not be verified.")
        record = await self._patch(
            record, header_message_id=confirmed.id, pending_phase="header_update"
        )
        if not await self._update_header_locked(guild, record, setup, channel):
            raise TicketAccessError("Replacement header needs another repair.")

    async def repair_ticket(
        self, guild: discord.Guild, ticket_id: int, actor_id: int | None = None
    ) -> None:
        self.writable()
        record = await self.repo.get(guild.id, ticket_id)
        if record is not None and record.status == "provisioning":
            await self.recover_creation(guild, ticket_id, actor_id=actor_id)
            return
        async with self.tickets.guild_lock(guild.id):
            record = await self.repo.get(guild.id, ticket_id)
            if (
                record is None
                or record.channel_id is None
                or record.status not in ("open", "claimed", "closed")
            ):
                raise TicketAccessError("Ticket is unavailable for repair.")
            setup = await self.privacy.staff_setup(guild)
            if record.support_role_id != setup.support_role.id:
                raise TicketAccessError("Ticket access requires review.")
            if actor_id is not None:
                actor = await self.privacy.member(guild, actor_id)
                if actor is None or not await self.privacy.administrator(guild, actor):
                    raise TicketAccessError("Administrator permission is required.")
            elif record.pending_action:
                if record.pending_actor is None:
                    raise TicketAccessError("Pending actor is unknown.")
                await self.privacy.staff(guild, record.pending_actor, setup)
            channel = await self.privacy.channel(guild, record.channel_id)
            if channel is None:
                await self.repo.mark_deleted(record.channel_id)
                raise TicketAccessError("The ticket channel no longer exists.")
            opener = await self.privacy.member(guild, record.opener_id)
            if record.pending_action in ("close", "reopen"):
                await self._finish_access_locked(guild, record, setup, channel, opener)
            else:
                verify_ticket_access(
                    channel,
                    guild,
                    setup.support_role,
                    setup.bot,
                    record.opener_id,
                    closed=record.status == "closed",
                    opener=opener,
                )
                await self._repair_header_locked(
                    guild, record, setup, channel, retry_missing=actor_id is not None
                )

    async def _export_context(
        self, guild: discord.Guild, ticket_id: int
    ) -> tuple[TicketRecord, TicketExportSetup, discord.TextChannel]:
        record = await self.repo.get(guild.id, ticket_id)
        if (
            record is None
            or record.channel_id is None
            or record.status != "closed"
            or record.pending_action
        ):
            raise TicketAccessError("Transcript requires a verified closed ticket.")
        setup = await self.privacy.export_setup(guild)
        if record.support_role_id != setup.support_role.id:
            raise TicketAccessError("Transcript access needs administrator review.")
        channel = await self.privacy.channel(guild, record.channel_id)
        if channel is None:
            await self.repo.mark_deleted(record.channel_id)
            raise TicketAccessError("The source ticket channel no longer exists.")
        opener = await self.privacy.member(guild, record.opener_id)
        verify_ticket_access(
            channel,
            guild,
            setup.support_role,
            setup.bot,
            record.opener_id,
            closed=True,
            opener=opener,
        )
        return record, setup, channel

    @staticmethod
    def _export_marker(export: TicketExportRecord, index: int) -> str:
        return f"marwie:ticket-export:v2:{export.marker}:{index}"

    def _verify_part(
        self,
        guild: discord.Guild,
        message: discord.Message,
        export: TicketExportRecord,
        part: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not self._author(guild, message) or not message_marker(
            message, self._export_marker(export, int(part["part"]))
        ):
            return None
        if len(message.attachments) != 1:
            return None
        file = message.attachments[0]
        if file.filename != part["filename"] or file.size != part["size"]:
            return None
        return {**part, "message_id": message.id, "attachment_id": file.id}

    async def _reconcile_export(
        self, guild: discord.Guild, export: TicketExportRecord, setup: TicketExportSetup
    ) -> TicketExportRecord:
        # Never resend an uncertain POST. Check the approved destination for exact bot-authored identities.
        if export.destination_id != setup.logs.id or not export.part_refs:
            raise TicketAccessError(
                "The transcript destination or expected manifest changed; administrator repair is required."
            )
        refs = [dict(part) for part in export.part_refs]
        matches: dict[int, dict[str, Any]] = {}
        seen = 0
        async for message in setup.logs.history(limit=5001):
            seen += 1
            if seen > 5000:
                break
            for part in refs:
                match = self._verify_part(guild, message, export, part)
                if match is None:
                    if self._author(guild, message) and message_marker(
                        message, self._export_marker(export, int(part["part"]))
                    ):
                        raise TicketAccessError(
                            "A transcript marker has conflicting attachment metadata. Inspect the destination."
                        )
                    continue
                index = int(part["part"])
                if index in matches and matches[index]["message_id"] != match["message_id"]:
                    raise TicketAccessError("Duplicate transcript parts need administrator review.")
                matches[index] = match
        exhaustive = seen <= 5000
        complete = len(matches) == len(refs) and exhaustive
        status = "delivered" if complete else ("failed" if exhaustive else "ambiguous")
        updated = await self.repo.set_export_outcome(
            guild.id,
            export.id,
            status,
            expected=export.status,
            part_refs=[matches.get(int(part["part"]), part) for part in refs],
            error=None
            if complete
            else ("unverified_delivery" if exhaustive else "search_incomplete"),
        )
        if updated is None:
            raise TicketAccessError("Transcript status changed during verification.")
        return updated

    async def _refresh_export_header_locked(self, guild: discord.Guild, ticket_id: int) -> None:
        # The export transaction records the header-update intent. A failed refresh
        # leaves it durable, including when the log destination is unavailable.
        record = await self.repo.get(guild.id, ticket_id)
        if (
            record is None
            or record.channel_id is None
            or record.status != "closed"
            or record.pending_action
        ):
            return
        try:
            setup = await self.privacy.staff_setup(guild)
            if record.support_role_id != setup.support_role.id:
                return
            channel = await self.privacy.channel(guild, record.channel_id)
            if channel is not None:
                await self._update_header_locked(guild, record, setup, channel)
        except (TicketAccessError, discord.HTTPException):
            logger.warning(
                "Ticket %s transcript header needs repair in guild %s", ticket_id, guild.id
            )

    async def process_export(self, guild: discord.Guild, ticket_id: int) -> str:
        self.writable()
        lock = self._export_locks.setdefault((guild.id, ticket_id), asyncio.Lock())
        async with lock, self._export_limit:
            export: TicketExportRecord | None = None
            try:
                async with self.tickets.guild_lock(guild.id):
                    exports = await self.repo.exports_for_ticket(guild.id, ticket_id)
                    if not exports:
                        raise TicketAccessError(
                            "No transcript attempt exists. Use Retry transcript."
                        )
                    export = exports[-1]
                    if export.status in ("delivered", "failed"):
                        return self._export_reply(export)
                    _record, setup, channel = await self._export_context(guild, ticket_id)
                    if export.status in ("sending", "ambiguous"):
                        export = await self._reconcile_export(guild, export, setup)
                        await self._refresh_export_header_locked(guild, ticket_id)
                        return self._export_reply(export)
                    if export.destination_id not in (None, setup.logs.id):
                        raise TicketAccessError(
                            "Transcript destination changed; administrator repair required."
                        )
                    boundary = export.capture_boundary
                    if boundary is None:
                        boundary = await capture_boundary(channel)
                    export = await self.repo.set_export_outcome(
                        guild.id,
                        export.id,
                        "capturing",
                        expected=export.status,
                        capture_boundary=boundary,
                        destination_id=setup.logs.id,
                    )
                    if export is None:
                        raise TicketAccessError("Transcript capture state changed.")
                    part_limit = min(int(guild.filesize_limit), 8 * 1024 * 1024) - 512
                # No guild lock or database transaction during the paginated history read.
                capture = await capture_transcript(
                    channel,
                    ticket_id,
                    boundary,
                    content_available=self.message_content,
                    part_limit=part_limit,
                )
                refs: list[dict[str, Any]] = manifest(capture, ticket_id, export.id)
                async with self.tickets.guild_lock(guild.id):
                    _record, setup, channel = await self._export_context(guild, ticket_id)
                    if setup.logs.id != export.destination_id:
                        raise TicketAccessError("Transcript destination changed before delivery.")
                    updated = await self.repo.set_export_outcome(
                        guild.id,
                        export.id,
                        "sending",
                        expected="capturing",
                        message_count=capture.count,
                        coverage=capture.coverage,
                        part_refs=refs,
                    )
                    if updated is None:
                        raise TicketAccessError(
                            "Transcript capture could not be reserved for delivery."
                        )
                    export = updated
                for index, data in enumerate(capture.parts):
                    async with self.tickets.guild_lock(guild.id):
                        _record, setup, channel = await self._export_context(guild, ticket_id)
                        if setup.logs.id != export.destination_id:
                            raise TicketAccessError(
                                "Transcript destination changed during delivery."
                            )
                        current = (await self.repo.exports_for_ticket(guild.id, ticket_id))[-1]
                        if current.id != export.id or current.status != "sending":
                            raise TicketAccessError("Transcript delivery state changed.")
                        part = refs[index]
                        embed = discord.Embed(
                            title=f"Ticket #{ticket_id} transcript · {index + 1}/{len(refs)}",
                            description=f"Export #{export.id}. Keep the source until staff verify history and preserve attachments.",
                            color=discord.Color.dark_grey(),
                        )
                        embed.set_footer(text=self._export_marker(export, index + 1))
                        accepted = False
                        try:
                            file = discord.File(io.BytesIO(data), filename=str(part["filename"]))
                            try:
                                message = await setup.logs.send(
                                    embed=embed, file=file, allowed_mentions=NO_MENTIONS
                                )
                                accepted = True
                            finally:
                                file.close()
                            confirmed = await self._fetch_message(setup.logs, message.id)
                            match = (
                                self._verify_part(guild, confirmed, export, part)
                                if confirmed is not None
                                else None
                            )
                            if match is None:
                                raise TicketAccessError("Transcript part could not be verified.")
                        except (discord.HTTPException, TicketAccessError) as error:
                            rejected = not accepted and isinstance(
                                error, (discord.Forbidden, discord.NotFound)
                            )
                            updated = await self.repo.set_export_outcome(
                                guild.id,
                                export.id,
                                "failed" if rejected else "ambiguous",
                                expected="sending",
                                error="upload_rejected" if rejected else "unverified_delivery",
                                part_refs=refs,
                            )
                            if updated is None:
                                raise TicketAccessError(
                                    "Transcript delivery state changed."
                                ) from None
                            export = updated
                            await self._refresh_export_header_locked(guild, ticket_id)
                            return self._export_reply(export)
                        refs[index] = match
                        updated = await self.repo.set_export_outcome(
                            guild.id, export.id, "sending", expected="sending", part_refs=refs
                        )
                        if updated is None:
                            raise TicketAccessError(
                                "Transcript part reference could not be recorded."
                            )
                        export = updated
                async with self.tickets.guild_lock(guild.id):
                    _record, setup, channel = await self._export_context(guild, ticket_id)
                    if setup.logs.id != export.destination_id:
                        raise TicketAccessError(
                            "Transcript destination changed before final verification."
                        )
                    for part in refs:
                        confirmed = await self._fetch_message(setup.logs, int(part["message_id"]))
                        if (
                            confirmed is None
                            or self._verify_part(guild, confirmed, export, part) != part
                        ):
                            raise TicketAccessError(
                                "A previously verified transcript part is no longer available."
                            )
                    updated = await self.repo.set_export_outcome(
                        guild.id,
                        export.id,
                        "delivered",
                        expected="sending",
                        part_refs=refs,
                        error=None,
                    )
                    if updated is None:
                        raise TicketAccessError("Transcript delivery could not be finalized.")
                    await self._refresh_export_header_locked(guild, ticket_id)
                    return self._export_reply(updated)
            except (discord.HTTPException, TicketAccessError, TranscriptCaptureError):
                if export is not None and export.status in (
                    "pending",
                    "capturing",
                    "sending",
                    "ambiguous",
                ):
                    async with self.tickets.guild_lock(guild.id):
                        # Unverified sends remain ambiguous; never blindly retry them.
                        status = (
                            "ambiguous" if export.status in ("sending", "ambiguous") else "failed"
                        )
                        updated = await self.repo.set_export_outcome(
                            guild.id,
                            export.id,
                            status,
                            expected=export.status,
                            error="export_interrupted",
                        )
                        if updated is not None:
                            await self._refresh_export_header_locked(guild, ticket_id)
                            return self._export_reply(updated)
                raise TicketAccessError(
                    "Transcript could not be verified. Keep the source and ask an administrator to repair it."
                ) from None

    @staticmethod
    def _export_reply(export: TicketExportRecord) -> str:
        if export.status == "delivered" and export.coverage == "complete":
            return f"Transcript delivered (export #{export.id}). Compare with current history and preserve needed attachment files before manual deletion."
        if export.status == "delivered":
            return f"Transcript delivered but coverage is incomplete (export #{export.id}). Keep the source channel."
        return f"Transcript {export.status} (export #{export.id}). Keep the source channel; use Retry transcript or administrator repair."

    async def retry_transcript(
        self, guild: discord.Guild, actor_id: int, channel_id: int, header_id: int
    ) -> str:
        self.writable()
        async with self.tickets.guild_lock(guild.id):
            record, _, _, _, _ = await self._staff_context(guild, actor_id, channel_id, header_id)
            if record.status != "closed":
                raise TicketAccessError("Only a closed ticket can export.")
            exports = await self.repo.exports_for_ticket(guild.id, record.id)
            if (
                not exports or exports[-1].status in ("failed", "delivered")
            ) and await self.repo.retry_export(guild.id, record.id) is None:
                raise TicketAccessError("A new transcript attempt could not be reserved.")
        return await self.process_export(guild, record.id)

    async def recover_missing(self, guild: discord.Guild) -> None:
        if self.read_only or not self.background_enabled:
            return
        async with self.tickets.guild_lock(guild.id):
            for record in [
                row
                for row in await self.repo.list_tickets(guild.id)
                if row.status not in ("deleted", "failed")
            ][:100]:
                if record.channel_id is None or record.status in ("deleted", "failed"):
                    continue
                try:
                    channel = await self.privacy.channel(guild, record.channel_id)
                    if channel is None:
                        await self.repo.mark_deleted(record.channel_id)
                except (TicketAccessError, discord.HTTPException):
                    logger.warning(
                        "Ticket %s could not be reconciled in guild %s", record.id, guild.id
                    )

    async def channel_deleted(self, guild_id: int, channel_id: int) -> None:
        if self.read_only:
            return
        async with self.tickets.guild_lock(guild_id):
            record = await self.repo.get_by_channel(channel_id)
            if record is not None and record.guild_id == guild_id:
                await self.repo.mark_deleted(channel_id)
