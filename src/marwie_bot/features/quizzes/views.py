from __future__ import annotations

from collections.abc import Awaitable, Callable

import discord

QuizAnswerCallback = Callable[[discord.Interaction, int], Awaitable[None]]


class QuizAnswerView(discord.ui.View):
    def __init__(self, *, on_answer: QuizAnswerCallback | None = None) -> None:
        super().__init__(timeout=None)
        self._on_answer = on_answer

    async def _answer(self, interaction: discord.Interaction, index: int) -> None:
        if self._on_answer is None:
            await interaction.response.send_message("Quiz service is unavailable.", ephemeral=True)
            return
        await self._on_answer(interaction, index)

    @discord.ui.button(
        label="A",
        style=discord.ButtonStyle.secondary,
        custom_id="marwie:quiz:a",
    )
    async def answer_a(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        await self._answer(interaction, 0)

    @discord.ui.button(
        label="B",
        style=discord.ButtonStyle.secondary,
        custom_id="marwie:quiz:b",
    )
    async def answer_b(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        await self._answer(interaction, 1)

    @discord.ui.button(
        label="C",
        style=discord.ButtonStyle.secondary,
        custom_id="marwie:quiz:c",
    )
    async def answer_c(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        await self._answer(interaction, 2)

    @discord.ui.button(
        label="D",
        style=discord.ButtonStyle.secondary,
        custom_id="marwie:quiz:d",
    )
    async def answer_d(
        self, interaction: discord.Interaction, _: discord.ui.Button[discord.ui.View]
    ) -> None:
        await self._answer(interaction, 3)
