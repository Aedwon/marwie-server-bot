from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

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


@pytest.mark.parametrize("control", ["select", "staff"])
@pytest.mark.parametrize("restart", [False, True])
async def test_hidden_marked_components_dispatch_once(control: str, restart: bool) -> None:
    from marwie_bot.features.tickets.service import TicketRecord
    from marwie_bot.features.tickets.views import TicketStaffView, ticket_item_type

    marker = "00112233445546778899aabbccddeeff"
    called = asyncio.Event()
    original = AsyncMock()
    select, staff = AsyncMock(), AsyncMock()

    async def on_select(interaction: discord.Interaction, value: str) -> None:
        await select(interaction, value)
        called.set()

    async def on_staff(interaction: discord.Interaction, action: str) -> None:
        await staff(interaction, action)
        called.set()

    new_type = ticket_item_type(on_select, on_staff)
    old_type = ticket_item_type(original, original) if restart else new_type
    view: discord.ui.View
    if control == "select":
        view = TicketPersistentPanel(
            [TicketTypeRecord(1, "help", "Help", "Details", True)],
            original if restart else on_select,
            marker=marker,
            item_type=old_type,
        )
        value = "help"
        data: dict[str, Any] = {"component_type": 3, "values": [value]}
    else:
        record = TicketRecord(
            1,
            1,
            200,
            20,
            "help",
            "open",
            None,
            None,
            None,
            datetime.now(UTC),
            None,
            operation_marker=marker,
        )
        view = TicketStaffView(record, original if restart else on_staff, item_type=old_type)
        value = "claim"
        data = {"component_type": 2}
    component = view.children[0]
    assert isinstance(component, discord.ui.DynamicItem)
    data["custom_id"] = component.custom_id
    message = MagicMock(spec=discord.Message, id=300)
    message.flags = discord.MessageFlags()
    message.components = [
        discord.components.ActionRow(cast(Any, row)) for row in view.to_components()
    ]
    interaction = MagicMock(spec=discord.Interaction, message=message, data=data)
    async with discord.Client(intents=discord.Intents.none()) as client:
        client.add_dynamic_items(new_type)
        store = client._connection._view_store
        if not restart:
            store.add_view(view, message_id=message.id)
        store.dispatch_view(data["component_type"], component.custom_id, interaction)
        await asyncio.wait_for(called.wait(), timeout=2)
        await asyncio.sleep(0)
        (select if control == "select" else staff).assert_awaited_once_with(interaction, value)
        (staff if control == "select" else select).assert_not_awaited()
        original.assert_not_awaited()
