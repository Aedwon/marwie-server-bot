from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, Self

import discord

from marwie_bot.features.tickets.service import TicketRecord, TicketTypeRecord

TicketCallback = Callable[[discord.Interaction], Awaitable[None]]
TicketValueCallback = Callable[[discord.Interaction, str], Awaitable[None]]

PANEL_COMPONENT_PREFIX = "marwie:ticket:type:v3:"
HEADER_COMPONENT_PREFIX = "marwie:ticket:staff:v3:"
TicketItemType = type[discord.ui.DynamicItem[discord.ui.Item[Any]]]


def ticket_item_type(
    on_select: TicketValueCallback, on_staff: TicketValueCallback
) -> TicketItemType:
    # Bind the handlers to this cog instance. Register the class on every startup;
    # Discord reconstructs its base item from the actual message, even after restart.
    class TicketItem(
        discord.ui.DynamicItem[discord.ui.Item[Any]],
        template=r"marwie:ticket:(?:type:v3:[A-Za-z0-9_-]{1,64}|staff:v3:[A-Za-z0-9_-]{1,64}:(?:claim|close|reopen|retry))",
    ):
        @classmethod
        async def from_custom_id(
            cls,
            interaction: discord.Interaction,
            item: discord.ui.Item[Any],
            match: re.Match[str],
            /,
        ) -> Self:
            return cls(item)

        async def callback(self, interaction: discord.Interaction) -> None:
            if isinstance(self.item, discord.ui.Select) and self.custom_id.startswith(
                PANEL_COMPONENT_PREFIX
            ):
                if not self.item.disabled and self.item.values:
                    await on_select(interaction, self.item.values[0])
            elif (
                isinstance(self.item, discord.ui.Button)
                and self.custom_id.startswith(HEADER_COMPONENT_PREFIX)
                and not self.item.disabled
            ):
                await on_staff(interaction, self.custom_id.rsplit(":", 1)[-1])

    return TicketItem


def marker_view(custom_id: str, label: str) -> discord.ui.View:
    # A disabled state indicator carries recovery identity without visible technical text.
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=label, custom_id=custom_id, disabled=True))
    return view


class TicketTypeSelect(discord.ui.Select):
    def __init__(
        self, ticket_types: list[TicketTypeRecord], *, on_select: TicketValueCallback | None = None
    ) -> None:
        self._on_select = on_select
        options = [
            discord.SelectOption(
                label=item.label, value=item.key, description=item.description[:100]
            )
            for item in ticket_types[:25]
        ]
        super().__init__(placeholder="Choose a topic", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if self._on_select is None:
            await interaction.response.send_message(
                "Ticket service is unavailable.", ephemeral=True
            )
            return
        await self._on_select(interaction, self.values[0])


class TicketTypeView(discord.ui.View):
    def __init__(
        self, ticket_types: list[TicketTypeRecord], *, on_select: TicketValueCallback | None = None
    ) -> None:
        super().__init__(timeout=120)
        self.add_item(TicketTypeSelect(ticket_types, on_select=on_select))


class TicketPanelView(discord.ui.View):
    def __init__(self, *, on_open: TicketCallback | None = None) -> None:
        super().__init__(timeout=None)
        self._on_open = on_open

    @discord.ui.button(
        label="Open ticket",
        style=discord.ButtonStyle.primary,
        custom_id="marwie:ticket:open",
    )
    async def open_ticket(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        if self._on_open is None:
            await interaction.response.send_message(
                "Ticket service is unavailable.", ephemeral=True
            )
            return
        await self._on_open(interaction)


class TicketCloseModal(discord.ui.Modal, title="Close ticket"):
    reason = discord.ui.TextInput(  # type: ignore[var-annotated]
        label="Reason", placeholder="Optional reason for closing.", max_length=1000, required=False
    )

    def __init__(self, *, on_close: TicketValueCallback | None = None) -> None:
        super().__init__()
        self._on_close = on_close

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self._on_close is None:
            await interaction.response.send_message(
                "Ticket service is unavailable.", ephemeral=True
            )
            return
        await self._on_close(interaction, str(self.reason))


class TicketControlsView(discord.ui.View):
    def __init__(
        self,
        *,
        on_claim: TicketCallback | None = None,
        on_close: TicketValueCallback | None = None,
        on_reopen: TicketCallback | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self._on_claim = on_claim
        self._on_close = on_close
        self._on_reopen = on_reopen

    @discord.ui.button(
        label="Claim",
        style=discord.ButtonStyle.secondary,
        custom_id="marwie:ticket:claim",
    )
    async def claim(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        if self._on_claim is None:
            await interaction.response.send_message(
                "Ticket service is unavailable.", ephemeral=True
            )
            return
        await self._on_claim(interaction)

    @discord.ui.button(
        label="Close",
        style=discord.ButtonStyle.danger,
        custom_id="marwie:ticket:close",
    )
    async def close(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        await interaction.response.send_modal(TicketCloseModal(on_close=self._on_close))

    @discord.ui.button(
        label="Reopen",
        style=discord.ButtonStyle.success,
        custom_id="marwie:ticket:reopen",
    )
    async def reopen(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        if self._on_reopen is None:
            await interaction.response.send_message(
                "Ticket service is unavailable.", ephemeral=True
            )
            return
        await self._on_reopen(interaction)


TicketIntakeCallback = Callable[[discord.Interaction, int, int, str, str, str], Awaitable[None]]


class TicketIntakeModal(discord.ui.Modal, title="Open a ticket"):
    subject = discord.ui.TextInput(
        label="Subject", placeholder="What do you need help with?", min_length=1, max_length=100
    )  # type: ignore[var-annotated]
    description = discord.ui.TextInput(
        label="Description",
        placeholder="Include relevant details, steps, or links.",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=1000,
    )  # type: ignore[var-annotated]

    def __init__(
        self,
        actor_id: int,
        guild_id: int,
        channel_id: int,
        message_id: int,
        type_key: str,
        callback: TicketIntakeCallback,
    ) -> None:
        super().__init__(timeout=300)
        self.actor_id, self.guild_id = actor_id, guild_id
        self.channel_id, self.message_id, self.type_key = channel_id, message_id, type_key
        self.callback = callback

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.actor_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(
                "This form belongs to another interaction. Open your own form.", ephemeral=True
            )
            return
        await self.callback(
            interaction,
            self.channel_id,
            self.message_id,
            self.type_key,
            str(self.subject),
            str(self.description),
        )


class TicketContinueView(discord.ui.View):
    def __init__(self, modal: TicketIntakeModal) -> None:
        super().__init__(timeout=120)
        self.modal = modal

    @discord.ui.button(label="Continue", style=discord.ButtonStyle.primary)
    async def proceed(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        if (
            interaction.user.id != self.modal.actor_id
            or interaction.guild_id != self.modal.guild_id
        ):
            await interaction.response.send_message(
                "This selection belongs to another member.", ephemeral=True
            )
            return
        await interaction.response.send_modal(self.modal)
        self.stop()


class TicketPersistentSelect(discord.ui.Select):
    def __init__(self, types: list[TicketTypeRecord], on_select: TicketValueCallback) -> None:
        if not 1 <= len(types) <= 25:
            raise ValueError("The persistent ticket panel requires 1-25 enabled topics.")
        super().__init__(
            custom_id="marwie:ticket:type:v2",
            placeholder="Choose a topic",
            options=[
                discord.SelectOption(
                    label=item.label[:80], value=item.key, description=item.description[:100]
                )
                for item in types
            ],
        )
        self.on_select = on_select

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.on_select(interaction, self.values[0])


class TicketPersistentPanel(discord.ui.View):
    def __init__(
        self,
        types: list[TicketTypeRecord],
        on_select: TicketValueCallback,
        *,
        marker: str | None = None,
        item_type: TicketItemType | None = None,
    ) -> None:
        super().__init__(timeout=None)
        select = TicketPersistentSelect(types, on_select)
        if marker is not None:
            if item_type is None:
                raise ValueError("A marked panel needs dynamic dispatch.")
            select.custom_id = PANEL_COMPONENT_PREFIX + marker
            self.add_item(item_type(select))
        else:
            self.add_item(select)


class StaffCloseModal(discord.ui.Modal, title="Close ticket"):
    reason = discord.ui.TextInput(
        label="Reason", placeholder="Optional reason for closing.", required=False, max_length=1000
    )  # type: ignore[var-annotated]

    def __init__(
        self,
        actor_id: int,
        guild_id: int,
        channel_id: int,
        header_id: int,
        version: int,
        callback: Callable[[discord.Interaction, int, int, int, str], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=300)
        self.actor_id, self.guild_id, self.channel_id = actor_id, guild_id, channel_id
        self.header_id, self.version, self.callback = header_id, version, callback

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if (
            interaction.user.id != self.actor_id
            or interaction.guild_id != self.guild_id
            or interaction.channel_id != self.channel_id
        ):
            await interaction.response.send_message(
                "This form belongs to another interaction. Open your own form.", ephemeral=True
            )
            return
        await self.callback(
            interaction, self.channel_id, self.header_id, self.version, str(self.reason)
        )


class StaffContinueView(discord.ui.View):
    def __init__(self, modal: StaffCloseModal) -> None:
        super().__init__(timeout=120)
        self.modal = modal

    @discord.ui.button(label="Continue", style=discord.ButtonStyle.danger)
    async def proceed(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        if (
            interaction.user.id != self.modal.actor_id
            or interaction.guild_id != self.modal.guild_id
            or interaction.channel_id != self.modal.channel_id
        ):
            await interaction.response.send_message(
                "This confirmation belongs to another interaction.", ephemeral=True
            )
            return
        await interaction.response.send_modal(self.modal)
        self.stop()


class TicketStaffView(discord.ui.View):
    def __init__(
        self,
        record: TicketRecord | None,
        callback: TicketValueCallback,
        *,
        item_type: TicketItemType | None = None,
    ) -> None:
        super().__init__(timeout=None)
        choices = (
            ("claim", "Claim", discord.ButtonStyle.secondary),
            ("close", "Close", discord.ButtonStyle.danger),
            ("reopen", "Reopen", discord.ButtonStyle.success),
            ("retry", "Retry transcript", discord.ButtonStyle.secondary),
        )
        for action, label, style in choices:
            if record is not None:
                if record.status not in ("provisioning", "open", "claimed", "closed"):
                    continue
                if record.status == "closed" and action not in ("reopen", "retry"):
                    continue
                if record.status != "closed" and (
                    action in ("reopen", "retry")
                    or (action == "claim" and record.claimed_by is not None)
                ):
                    continue
            button = TicketStaffButton(action, label, style, callback)
            if record is not None and record.operation_marker and item_type is not None:
                button.custom_id = HEADER_COMPONENT_PREFIX + record.operation_marker + ":" + action
                button.disabled = bool(
                    record.pending_action
                    or record.status == "provisioning"
                    or record.pending_phase == "header_replacing"
                )
                self.add_item(item_type(button))
            elif record is None or (
                not record.pending_action and record.status in ("open", "claimed", "closed")
            ):
                self.add_item(button)


class TicketStaffButton(discord.ui.Button[discord.ui.View]):
    def __init__(
        self, action: str, label: str, style: discord.ButtonStyle, callback: TicketValueCallback
    ) -> None:
        super().__init__(label=label, style=style, custom_id=f"marwie:ticket:staff:v2:{action}")
        self.action, self.handler = action, callback

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.handler(interaction, self.action)
