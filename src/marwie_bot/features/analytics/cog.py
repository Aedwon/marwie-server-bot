from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.db.job_state import JobStateRepository
from marwie_bot.db.types import ensure_utc, utc_now
from marwie_bot.features.analytics.models import RANGE_KEYS, RangeKey
from marwie_bot.features.analytics.render import (
    render_analytics_embed,
    render_weekly_analytics_embed,
)
from marwie_bot.features.analytics.service import AnalyticsService
from marwie_bot.features.analytics.telemetry_collector import TelemetryCollector
from marwie_bot.features.analytics.telemetry_filter import (
    GuildEligibilitySnapshot,
    ListenerEligibilityCache,
)
from marwie_bot.features.analytics.telemetry_repository import SQLAlchemyTelemetryRepository
from marwie_bot.features.analytics.views import AnalyticsExplorerView
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.tickets.permissions import is_ticket_topic
from marwie_bot.runtime import require_runtime
from marwie_bot.shared.errors import DomainValidationError

logger = logging.getLogger(__name__)

WEEKLY_REPORT_JOB_KEY = "analytics.weekly_report"


class AnalyticsCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        analytics: AnalyticsService,
        resources: ResourceService,
        features: FeatureConfigService,
        job_state: JobStateRepository,
        telemetry_filter: ListenerEligibilityCache | None = None,
        telemetry_collector: TelemetryCollector | None = None,
        telemetry_repo: SQLAlchemyTelemetryRepository | None = None,
    ) -> None:
        self.bot = bot
        self.analytics = analytics
        self.resources = resources
        self.features = features
        self.job_state = job_state
        self.telemetry_filter = telemetry_filter
        self.telemetry_collector = telemetry_collector
        self.telemetry_repo = telemetry_repo
        self._reconcile_lock = asyncio.Lock()
        self._next_rollup_at: datetime | None = None
        settings = getattr(bot, "settings", None)
        if getattr(settings, "enable_background_tasks", True) and not getattr(
            settings, "cutover_read_only", False
        ):
            self.automation_loop.start()
            if telemetry_collector is not None:
                self.telemetry_loop.start()

    async def cog_unload(self) -> None:
        self.automation_loop.cancel()
        if self.telemetry_loop.is_running():
            self.telemetry_loop.cancel()

    async def _channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        resource = await self.resources.get(guild.id, ResourceKey.ANALYTICS)
        channel = guild.get_channel(resource.discord_id) if resource else None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _legacy_last_reported_at(self, guild_id: int) -> datetime | None:
        config = await self.features.get(guild_id, FeatureName.ANALYTICS)
        last_raw = config.config.get("last_reported_at")
        if not last_raw:
            return None
        try:
            return ensure_utc(datetime.fromisoformat(str(last_raw)))
        except (TypeError, ValueError):
            logger.warning("Invalid legacy last_reported_at for guild_id=%s", guild_id)
            return None

    @app_commands.command(
        name="analytics",
        description="Explore server analytics across time ranges and categories.",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only()
    @app_commands.describe(period="Rolling time window to inspect (defaults to 7d).")
    @app_commands.choices(
        period=[
            app_commands.Choice(name="1d (24 hours)", value="1d"),
            app_commands.Choice(name="3d (3 days)", value="3d"),
            app_commands.Choice(name="7d (7 days)", value="7d"),
            app_commands.Choice(name="2w (2 weeks)", value="2w"),
            app_commands.Choice(name="1m (30 days)", value="1m"),
            app_commands.Choice(name="All (all time)", value="all"),
        ]
    )
    async def analytics_command(
        self,
        interaction: discord.Interaction,
        period: RangeKey = "7d",
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command only works in a server.", ephemeral=True
            )
            return

        raw_period: Any = period.value if isinstance(period, app_commands.Choice) else period
        if raw_period not in RANGE_KEYS:
            raise DomainValidationError(f"Unsupported analytics period: {raw_period!r}.")
        selected_range = cast(RangeKey, raw_period)

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        report = await self.analytics.range_report(interaction.guild_id, selected_range)
        view = AnalyticsExplorerView(
            interaction.user.id,
            interaction.guild_id,
            self.analytics,
            initial_range=selected_range,
            initial_category="overview",
            initial_report=report,
        )
        message = await interaction.followup.send(
            embed=render_analytics_embed(report, category="overview"),
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.message = message

    async def _post_weekly_if_due(self, guild: discord.Guild, now: datetime) -> None:
        current = ensure_utc(now)
        if not await self.features.is_enabled(guild.id, FeatureName.ANALYTICS):
            return
        channel = await self._channel(guild)
        if channel is None:
            return
        state = await self.job_state.get(guild.id, WEEKLY_REPORT_JOB_KEY)
        last = (
            state.last_success_at
            if state is not None
            else await self._legacy_last_reported_at(guild.id)
        )
        if last is not None and current - last < timedelta(days=7):
            return
        report = await self.analytics.range_report(guild.id, "7d", now=current)
        await channel.send(embed=render_weekly_analytics_embed(report))
        await self.job_state.upsert(
            guild.id,
            WEEKLY_REPORT_JOB_KEY,
            last_run_at=current,
            last_success_at=current,
            next_run_at=current + timedelta(days=7),
            status="ok",
            last_error=None,
            updated_at=current,
        )

    async def _run_weekly_cycle(self, now: datetime) -> None:
        current = ensure_utc(now)
        for guild in self.bot.guilds:
            try:
                await self._post_weekly_if_due(guild, current)
            except Exception as exc:
                logger.exception("Weekly analytics report failed guild_id=%s", guild.id)
                try:
                    await self.job_state.upsert(
                        guild.id,
                        WEEKLY_REPORT_JOB_KEY,
                        last_run_at=current,
                        status="error",
                        last_error=f"{type(exc).__name__}: {exc}"[:500],
                        updated_at=current,
                    )
                except Exception:
                    logger.exception(
                        "Failed to record weekly analytics error guild_id=%s", guild.id
                    )

    @tasks.loop(hours=6)
    async def automation_loop(self) -> None:
        await self._run_weekly_cycle(utc_now())

    @automation_loop.before_loop
    async def before_automation_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _resolve_snapshot(self, guild_id: int) -> GuildEligibilitySnapshot | None:
        if self.telemetry_filter is None:
            return None
        snapshot = self.telemetry_filter.get_cached(guild_id)
        if snapshot is None:
            snapshot = await self.telemetry_filter.get_or_load(guild_id)
        return snapshot

    @staticmethod
    def _is_channel_eligible(
        guild: discord.Guild,
        channel: Any,
        snapshot: GuildEligibilitySnapshot,
    ) -> bool:
        if is_ticket_topic(getattr(channel, "topic", None)):
            return False
        if is_ticket_topic(getattr(getattr(channel, "parent", None), "topic", None)):
            return False
        channel_id = getattr(channel, "id", None)
        if not isinstance(channel_id, int):
            return False

        is_private_fn = getattr(channel, "is_private", None)
        if callable(is_private_fn):
            is_private_thread = bool(is_private_fn())
        else:
            is_private_thread = getattr(
                channel, "type", None
            ) == discord.ChannelType.private_thread or bool(
                getattr(channel, "is_private_thread", False)
            )
        if is_private_thread:
            return False

        parent_channel_id = getattr(channel, "parent_id", None)
        category_id = getattr(channel, "category_id", None)
        if category_id is None:
            parent = getattr(channel, "parent", None)
            if parent is not None:
                category_id = getattr(parent, "category_id", None)

        default_role = getattr(guild, "default_role", None)
        everyone_can_view = False
        if default_role is not None:
            perms_fn = getattr(channel, "permissions_for", None)
            if callable(perms_fn):
                try:
                    perms = perms_fn(default_role)
                    everyone_can_view = bool(getattr(perms, "view_channel", False))
                except discord.ClientException:
                    if isinstance(parent_channel_id, int):
                        parent_channel = guild.get_channel(parent_channel_id)
                        if parent_channel is not None:
                            everyone_can_view = bool(
                                getattr(
                                    parent_channel.permissions_for(default_role),
                                    "view_channel",
                                    False,
                                )
                            )

        return snapshot.is_channel_eligible(
            channel_id=channel_id,
            category_id=category_id if isinstance(category_id, int) else None,
            is_private_thread=is_private_thread,
            everyone_can_view=everyone_can_view,
            parent_channel_id=parent_channel_id if isinstance(parent_channel_id, int) else None,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if self.telemetry_collector is None or self.telemetry_filter is None:
            return
        guild = getattr(message, "guild", None)
        if guild is None:
            return
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return
        if getattr(message, "webhook_id", None) is not None:
            return
        try:
            snapshot = await self._resolve_snapshot(guild.id)
            if snapshot is None or not snapshot.passive_active:
                return
            if self._is_channel_eligible(guild, message.channel, snapshot):
                self.telemetry_collector.record_human_message(guild.id, utc_now())
        except Exception:
            logger.exception("Passive message telemetry listener failed guild_id=%s", guild.id)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if before.channel == after.channel:
            return
        if self.telemetry_collector is None or self.telemetry_filter is None:
            return
        if getattr(member, "bot", False):
            return
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        now = utc_now()
        try:
            if after.channel is None:
                self.telemetry_collector.on_voice_leave(guild.id, member.id, now)
                return
            snapshot = await self._resolve_snapshot(guild.id)
            if (
                snapshot is not None
                and snapshot.passive_active
                and self._is_channel_eligible(guild, after.channel, snapshot)
            ):
                self.telemetry_collector.on_voice_join(guild.id, member.id, after.channel.id, now)
            else:
                self.telemetry_collector.on_voice_leave(guild.id, member.id, now)
        except Exception:
            logger.exception("Passive voice telemetry listener failed guild_id=%s", guild.id)

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        if self.telemetry_collector is not None:
            self.telemetry_collector.on_disconnect(utc_now())

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        del before
        guild = getattr(after, "guild", None)
        if guild is not None:
            await refresh_voice_eligibility(
                self.telemetry_filter, self.telemetry_collector, guild.id, guild
            )

    @commands.Cog.listener()
    async def on_guild_role_update(
        self,
        before: discord.Role,
        after: discord.Role,
    ) -> None:
        del before
        guild = getattr(after, "guild", None)
        if guild is not None:
            await refresh_voice_eligibility(
                self.telemetry_filter, self.telemetry_collector, guild.id, guild
            )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self._reconcile_gateway_state()

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        await self._reconcile_gateway_state()

    async def _reconcile_gateway_state(self) -> None:
        settings = getattr(self.bot, "settings", None)
        if not getattr(settings, "enable_background_tasks", True) or getattr(
            settings, "cutover_read_only", False
        ):
            return
        if self.telemetry_collector is None or self.telemetry_filter is None:
            return
        start_epoch = self.telemetry_collector.disconnect_epoch
        async with self._reconcile_lock:
            if self.telemetry_collector.disconnect_epoch != start_epoch:
                return
            now = utc_now()
            enabled_guilds: list[tuple[discord.Guild, GuildEligibilitySnapshot]] = []
            for guild in self.bot.guilds:
                try:
                    snapshot = await self.telemetry_filter.get_or_load(guild.id)
                except Exception:
                    logger.exception(
                        "Failed to load telemetry eligibility on gateway recovery guild_id=%s",
                        guild.id,
                    )
                    continue
                if snapshot.passive_active:
                    enabled_guilds.append((guild, snapshot))
            if self.telemetry_collector.disconnect_epoch != start_epoch:
                return
            try:
                reconciled = await self.telemetry_collector.reconcile_startup(
                    [guild.id for guild, _ in enabled_guilds],
                    now,
                    expected_disconnect_epoch=start_epoch,
                )
            except Exception:
                logger.exception("Passive telemetry startup reconciliation failed")
            else:
                if not reconciled:
                    return
            if (
                self.telemetry_collector.is_disconnected
                or self.telemetry_collector.disconnect_epoch != start_epoch
            ):
                return

            for guild, _snapshot in enabled_guilds:
                try:
                    fresh = await self.telemetry_filter.get_or_load(guild.id)
                except Exception:
                    logger.exception(
                        "Failed to refresh telemetry eligibility on gateway recovery guild_id=%s",
                        guild.id,
                    )
                    self.telemetry_collector.drop_guild_voice_sessions(guild.id, now, credit=False)
                    continue
                if (
                    self.telemetry_collector.is_disconnected
                    or self.telemetry_collector.disconnect_epoch != start_epoch
                ):
                    return
                if not fresh.passive_active:
                    self.telemetry_collector.drop_guild_voice_sessions(guild.id, now, credit=False)
                    continue
                active_members: list[tuple[int, int]] = []
                voice_channels = (
                    *getattr(guild, "voice_channels", ()),
                    *getattr(guild, "stage_channels", ()),
                )
                for voice_channel in voice_channels:
                    if not self._is_channel_eligible(guild, voice_channel, fresh):
                        continue
                    for member in getattr(voice_channel, "members", ()):
                        if not getattr(member, "bot", False):
                            active_members.append((member.id, voice_channel.id))
                self.telemetry_collector.seed_voice_occupancy(guild.id, active_members, now)

    async def _run_telemetry_cycle(self, now: datetime) -> None:
        if self.telemetry_collector is None or self.telemetry_filter is None:
            return
        current = ensure_utc(now)
        async with self._reconcile_lock:
            active_guild_ids: list[int] = []
            for guild in self.bot.guilds:
                try:
                    snapshot = await self._resolve_snapshot(guild.id)
                    if snapshot is not None and snapshot.passive_active:
                        _prune_guild_voice_sessions(
                            self.telemetry_collector, guild, snapshot, current
                        )
                        active_guild_ids.append(guild.id)
                except Exception:
                    logger.exception(
                        "Failed to resolve passive telemetry eligibility guild_id=%s", guild.id
                    )

            for guild_id in self.telemetry_collector.voice_session_guild_ids().difference(
                active_guild_ids
            ):
                self.telemetry_collector.drop_guild_voice_sessions(guild_id, current, credit=False)
            try:
                await self.telemetry_collector.flush_once(active_guild_ids)
            except Exception:
                logger.exception("Passive telemetry flush iteration failed")

        if self.telemetry_repo is not None and (
            self._next_rollup_at is None or current >= self._next_rollup_at
        ):
            try:
                await self.telemetry_repo.rollup_and_prune(current)
                self._next_rollup_at = current + timedelta(hours=24)
            except Exception:
                logger.exception("Passive telemetry daily rollup failed")
                self._next_rollup_at = current + timedelta(minutes=15)

    @tasks.loop(seconds=15)
    async def telemetry_loop(self) -> None:
        await self._run_telemetry_cycle(utc_now())

    @telemetry_loop.before_loop
    async def before_telemetry_loop(self) -> None:
        await self.bot.wait_until_ready()


def _prune_guild_voice_sessions(
    collector: TelemetryCollector,
    guild: discord.Guild,
    snapshot: GuildEligibilitySnapshot,
    at: datetime,
) -> None:
    def is_eligible(channel_id: int) -> bool:
        channel = guild.get_channel(channel_id)
        return channel is not None and AnalyticsCog._is_channel_eligible(guild, channel, snapshot)

    collector.prune_voice_sessions(guild.id, is_eligible, at)


async def refresh_voice_eligibility(
    telemetry_filter: ListenerEligibilityCache | None,
    collector: TelemetryCollector | None,
    guild_id: int,
    guild: discord.Guild | None,
) -> None:
    """Invalidate settings and end live sessions affected by a privacy change."""
    if telemetry_filter is None:
        return
    telemetry_filter.invalidate(guild_id)
    if collector is None:
        return

    at = utc_now()
    try:
        snapshot = await telemetry_filter.get_or_load(guild_id)
        if not snapshot.passive_active or guild is None:
            collector.drop_guild_voice_sessions(guild_id, at)
        else:
            _prune_guild_voice_sessions(collector, guild, snapshot, at)
    except Exception:
        logger.exception("Failed to refresh voice telemetry eligibility guild_id=%s", guild_id)
        collector.drop_guild_voice_sessions(guild_id, at, credit=False)


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "AnalyticsCog")
    await bot.add_cog(
        AnalyticsCog(
            bot,
            runtime.analytics,
            runtime.resources,
            runtime.features,
            runtime.job_state,
            telemetry_filter=runtime.telemetry_filter,
            telemetry_collector=runtime.telemetry_collector,
            telemetry_repo=runtime.telemetry_repo,
        )
    )
