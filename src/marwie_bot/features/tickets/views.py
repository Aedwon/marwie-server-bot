from __future__ import annotations

from collections.abc import Awaitable, Callable

import discord

from marwie_bot.features.tickets.service import TicketTypeRecord

TicketCallback = Callable[[discord.Interaction], Awaitable[None]]
TicketValueCallback = Callable[[discord.Interaction, str], Awaitable[None]]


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
        super().__init__(
            placeholder="Choose a ticket type", min_values=1, max_values=1, options=options
        )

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
        label="Reason", max_length=1000, required=False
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
