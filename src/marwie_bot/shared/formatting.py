from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

import discord

from marwie_bot.db.types import ensure_utc
from marwie_bot.features.analytics.models import RatioValue

DISCORD_TITLE_LIMIT = 256
DISCORD_DESCRIPTION_LIMIT = 4096
DISCORD_FIELD_NAME_LIMIT = 256
DISCORD_FIELD_VALUE_LIMIT = 1024
DISCORD_FOOTER_LIMIT = 2048
DISCORD_EMBED_TOTAL_LIMIT = 6000
DISCORD_MAX_FIELDS = 25

TimestampStyle = Literal["f", "F", "d", "D", "t", "T", "R"]
_SPARKLINE_LEVELS = "▁▂▃▄▅▆▇█"


def truncate_text(text: str, limit: int) -> str:
    """Truncate text so its length never exceeds limit."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return f"{text[: limit - 3]}..."


def discord_timestamp(value: datetime, style: TimestampStyle = "f") -> str:
    """Format a datetime as a Discord dynamic timestamp token."""
    utc_value = ensure_utc(value)
    return f"<t:{int(utc_value.timestamp())}:{style}>"


def format_duration(seconds: int | None) -> str:
    """Format a whole-second duration into a compact human-readable label."""
    if seconds is None:
        return "Unavailable"
    if seconds <= 0:
        return "0s"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        minutes, rem_seconds = divmod(seconds, 60)
        return f"{minutes}m" if rem_seconds == 0 else f"{minutes}m {rem_seconds}s"
    if seconds < 86400:
        hours, rem_seconds = divmod(seconds, 3600)
        minutes = rem_seconds // 60
        return f"{hours}h" if minutes == 0 else f"{hours}h {minutes}m"
    days, rem_seconds = divmod(seconds, 86400)
    hours = rem_seconds // 3600
    return f"{days}d" if hours == 0 else f"{days}d {hours}h"


def format_ratio(ratio: RatioValue, *, empty_label: str = "No answers") -> str:
    """Format a ratio value as percentage and counts, or empty_label when denominator <= 0."""
    if ratio.denominator <= 0:
        return empty_label
    return f"{ratio.numerator / ratio.denominator:.0%} ({ratio.numerator}/{ratio.denominator})"


def render_sparkline(values: Sequence[int | None]) -> str:
    """Render an 8-level Unicode sparkline using '·' for missing points and '-' when empty."""
    if not values:
        return "-"
    present = [value for value in values if value is not None]
    max_val = max(present, default=0)
    chars: list[str] = []
    for value in values:
        if value is None:
            chars.append("·")
        elif max_val <= 0:
            chars.append(_SPARKLINE_LEVELS[0])
        else:
            clamped = max(0, value)
            index = max(0, min(7, round((clamped / max_val) * 7)))
            chars.append(_SPARKLINE_LEVELS[index])
    return "".join(chars)


class PaginatedEmbedView(discord.ui.View):
    """Invoker-bound pagination view for a non-empty sequence of Discord embeds."""

    def __init__(
        self,
        *,
        invoker_id: int,
        pages: Sequence[discord.Embed],
        timeout: float = 120.0,
    ) -> None:
        if not pages:
            raise ValueError("PaginatedEmbedView requires at least one page in pages.")
        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self.pages: tuple[discord.Embed, ...] = tuple(pages)
        self.current_index = 0
        self.message: discord.Message | None = None
        self._sync_controls()

    @property
    def current_embed(self) -> discord.Embed:
        """Return the embed for the active page."""
        return self.pages[self.current_index]

    def _sync_controls(self) -> None:
        self.previous_button.disabled = self.current_index <= 0
        self.page_indicator.label = f"Page {self.current_index + 1} of {len(self.pages)}"
        self.page_indicator.disabled = True
        self.next_button.disabled = self.current_index >= len(self.pages) - 1

    async def _move_page(self, interaction: discord.Interaction, delta: int) -> None:
        self.current_index = max(0, min(len(self.pages) - 1, self.current_index + delta))
        self._sync_controls()
        await interaction.response.edit_message(embed=self.current_embed, view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.invoker_id:
            return True
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "Only the member who ran this command can use these controls.",
                ephemeral=True,
            )
        return False

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[PaginatedEmbedView],
    ) -> None:
        await self._move_page(interaction, -1)

    @discord.ui.button(label="Page 1 of 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_indicator(
        self,
        _interaction: discord.Interaction,
        _button: discord.ui.Button[PaginatedEmbedView],
    ) -> None:
        return

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[PaginatedEmbedView],
    ) -> None:
        await self._move_page(interaction, 1)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button | discord.ui.Select):
                child.disabled = True
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)
