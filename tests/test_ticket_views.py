from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import discord

from marwie_bot.features.tickets.service import TicketTypeRecord
from marwie_bot.features.tickets.views import TicketIntakeModal, TicketPersistentPanel


async def test_intake_modal_binds_actor_guild_and_original_panel() -> None:
    callback = AsyncMock()
    modal = TicketIntakeModal(10, 1, 20, 30, "help", callback)
    interaction = MagicMock(spec=discord.Interaction, guild_id=1)
    interaction.user.id = 99
    interaction.response.send_message = AsyncMock()
    await modal.on_submit(interaction)
    callback.assert_not_awaited()
    interaction.user.id = 10
    modal.subject._value = "subject"
    modal.description._value = "description"
    await modal.on_submit(interaction)
    callback.assert_awaited_once_with(interaction, 20, 30, "help", "subject", "description")


async def test_panel_select_is_persistent_and_uses_stable_key() -> None:
    callback = AsyncMock()
    panel = TicketPersistentPanel([TicketTypeRecord(1, "help", "Help", "Details", True)], callback)
    assert panel.is_persistent()
    select = panel.children[0]
    assert isinstance(select, discord.ui.Select)
    assert select.custom_id == "marwie:ticket:type:v2"
    assert select.options[0].value == "help"
