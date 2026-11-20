from __future__ import annotations

import contextlib
from typing import cast

import discord

from marwie_bot.features.analytics.models import RANGE_KEYS, RangeKey, RangeReport
from marwie_bot.features.analytics.render import AnalyticsCategory, render_analytics_embed
from marwie_bot.features.analytics.service import AnalyticsService

_CATEGORY_KEYS: tuple[AnalyticsCategory, ...] = (
    "overview",
    "operations",
    "community",
    "activity",
)

_RANGE_OPTION_LABELS: dict[RangeKey, str] = {
    "1d": "1d (24 hours)",
    "3d": "3d (3 days)",
    "7d": "7d (7 days)",
    "2w": "2w (2 weeks)",
    "1m": "1m (30 days)",
    "all": "All (all time)",
}


def _build_range_options(active_range: RangeKey) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=_RANGE_OPTION_LABELS[key],
            value=key,
            default=(key == active_range),
        )
        for key in RANGE_KEYS
    ]


class AnalyticsExplorerView(discord.ui.View):
    """Invoker-bound interactive view for switching analytics time ranges and category tabs."""

    def __init__(
        self,
        invoker_id: int,
        guild_id: int,
        analytics: AnalyticsService,
        initial_range: RangeKey = "7d",
        initial_category: AnalyticsCategory = "overview",
        *,
        initial_report: RangeReport | None = None,
        timeout: float = 180.0,
    ) -> None:
        if initial_range not in RANGE_KEYS:
            raise ValueError(f"Unsupported initial_range: {initial_range!r}")
        if initial_category not in _CATEGORY_KEYS:
            raise ValueError(f"Unsupported initial_category: {initial_category!r}")
        if initial_report is not None and initial_report.range_key != initial_range:
            raise ValueError(
                f"initial_report.range_key ({initial_report.range_key!r}) does not match "
                f"initial_range ({initial_range!r})"
            )

        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self.guild_id = guild_id
        self.analytics = analytics
        self.current_range: RangeKey = initial_range
        self.current_category: AnalyticsCategory = initial_category
        self.message: discord.Message | None = None
        self._report_cache: dict[RangeKey, RangeReport] = {}
        if initial_report is not None:
            self._report_cache[initial_report.range_key] = initial_report
        self._sync_controls()

    @property
    def current_embed(self) -> discord.Embed:
        """Return the rendered embed for the active cached range and category."""
        report = self._report_cache.get(self.current_range)
        if report is None:
            raise KeyError(f"No cached report available for range {self.current_range!r}")
        return render_analytics_embed(report, category=self.current_category)

    def _sync_controls(self) -> None:
        options: list[discord.SelectOption] = self.period_select.options
        for option in options:
            option.default = option.value == self.current_range
        category_buttons: dict[AnalyticsCategory, discord.ui.Button[AnalyticsExplorerView]] = {
            "overview": self.overview_button,
            "operations": self.operations_button,
            "community": self.community_button,
            "activity": self.activity_button,
        }
        for category, button in category_buttons.items():
            button.style = (
                discord.ButtonStyle.primary
                if category == self.current_category
                else discord.ButtonStyle.secondary
            )

    async def _ensure_range_loaded(
        self,
        interaction: discord.Interaction,
        range_key: RangeKey,
    ) -> bool:
        if range_key in self._report_cache:
            return False
        await interaction.response.defer()
        self._report_cache[range_key] = await self.analytics.range_report(self.guild_id, range_key)
        return True

    async def _apply_and_render(
        self,
        interaction: discord.Interaction,
        *,
        deferred: bool,
    ) -> None:
        self._sync_controls()
        embed = self.current_embed
        if deferred:
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def _switch_category(
        self,
        interaction: discord.Interaction,
        category: AnalyticsCategory,
    ) -> None:
        deferred = await self._ensure_range_loaded(interaction, self.current_range)
        self.current_category = category
        await self._apply_and_render(interaction, deferred=deferred)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.invoker_id:
            return True
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "Only the member who ran this command can use these controls.",
                ephemeral=True,
            )
        return False

    @discord.ui.select(
        placeholder="Select time range",
        options=_build_range_options("7d"),
        row=0,
    )
    async def period_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select[AnalyticsExplorerView],
    ) -> None:
        selected_raw = select.values[0]
        if selected_raw not in RANGE_KEYS:
            raise ValueError(f"Unsupported range selection: {selected_raw!r}")
        selected_range = cast(RangeKey, selected_raw)
        deferred = await self._ensure_range_loaded(interaction, selected_range)
        self.current_range = selected_range
        await self._apply_and_render(interaction, deferred=deferred)

    @discord.ui.button(label="Overview", style=discord.ButtonStyle.primary, row=1)
    async def overview_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[AnalyticsExplorerView],
    ) -> None:
        await self._switch_category(interaction, "overview")

    @discord.ui.button(label="Operations", style=discord.ButtonStyle.secondary, row=1)
    async def operations_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[AnalyticsExplorerView],
    ) -> None:
        await self._switch_category(interaction, "operations")

    @discord.ui.button(label="Community", style=discord.ButtonStyle.secondary, row=1)
    async def community_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[AnalyticsExplorerView],
    ) -> None:
        await self._switch_category(interaction, "community")

    @discord.ui.button(label="Activity", style=discord.ButtonStyle.secondary, row=1)
    async def activity_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[AnalyticsExplorerView],
    ) -> None:
        await self._switch_category(interaction, "activity")

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button | discord.ui.Select):
                child.disabled = True
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)
