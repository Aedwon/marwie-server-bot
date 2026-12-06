from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Protocol, cast

import discord
from discord.ext import commands

from marwie_bot.config.settings import Settings
from marwie_bot.features.analytics.cog import refresh_voice_eligibility
from marwie_bot.features.analytics.service import AnalyticsService
from marwie_bot.features.analytics.telemetry_collector import TelemetryCollector
from marwie_bot.features.analytics.telemetry_filter import ListenerEligibilityCache
from marwie_bot.features.control_plane.domain import ControlActionRecord, ControlActionType
from marwie_bot.features.control_plane.executor import ActionRejected, ControlActionExecutor
from marwie_bot.features.control_plane.notification_panel import (
    NotificationRoleView,
    adopt_legacy_notification_panel,
)
from marwie_bot.features.control_plane.page_revisions import build_page_revisions
from marwie_bot.features.control_plane.page_save_executor import PageSaveExecutor
from marwie_bot.features.control_plane.repository import SQLAlchemyControlRepository
from marwie_bot.features.control_plane.snapshot import GuildSnapshotBuilder
from marwie_bot.features.control_plane.validation import validate_action_payload
from marwie_bot.runtime import require_runtime

logger = logging.getLogger(__name__)

_CONTROL_POLL_SECONDS = 1.0
_CONTROL_HEARTBEAT_SECONDS = 60.0

_QUIZ_SCHEDULER_ACTIONS = {
    ControlActionType.SET_RESOURCE,
    ControlActionType.CLEAR_RESOURCE,
    ControlActionType.APPLY_AUTO_SETUP,
    ControlActionType.SET_FEATURE,
    ControlActionType.SET_QUIZ_SCHEDULE,
    ControlActionType.ADD_QUIZ_QUESTION,
    ControlActionType.SET_QUIZ_QUESTION_ENABLED,
}

_TELEMETRY_FILTER_ACTIONS = frozenset(
    {
        ControlActionType.SET_FEATURE,
        ControlActionType.SET_RESOURCE,
        ControlActionType.CLEAR_RESOURCE,
        ControlActionType.APPLY_AUTO_SETUP,
        ControlActionType.APPLY_MAPPING_SUGGESTIONS,
        ControlActionType.SET_LOG_EXCLUSIONS,
    }
)


class QuizScheduler(Protocol):
    def notify_scheduler(self, guild_id: int | None = None) -> None: ...


def _worker_version() -> str:
    try:
        return version("marwie-server-bot")
    except PackageNotFoundError:
        return "development"


class ControlPlaneCog(commands.Cog):
    def __init__(
        self,
        *,
        bot: commands.Bot,
        settings: Settings,
        repository: SQLAlchemyControlRepository,
        executor: ControlActionExecutor,
        snapshots: GuildSnapshotBuilder,
        analytics: AnalyticsService | None = None,
        telemetry_filter: ListenerEligibilityCache | None = None,
        telemetry_collector: TelemetryCollector | None = None,
        ticket_lock: Callable[[int], asyncio.Lock] | None = None,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.repository = repository
        self.executor = executor
        self.snapshots = snapshots
        self.analytics = analytics or AnalyticsService(repository.database)
        self.telemetry_filter = telemetry_filter
        self.telemetry_collector = telemetry_collector
        self.page_saves = PageSaveExecutor(
            bot=bot, executor=executor, snapshots=snapshots, ticket_lock=ticket_lock
        )
        self.worker_id = f"rob-bot:{_worker_version()}"
        self._drain_lock = asyncio.Lock()
        self._startup_lock = asyncio.Lock()
        self._ready_initialized = False
        self._control_task: asyncio.Task[None] | None = None
        self._next_snapshot_heartbeat = 0.0

    async def _refresh_snapshot(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        snapshot = await self.snapshots.build(guild)
        snapshot = dict(snapshot)
        snapshot["emojis"] = [
            {
                "id": str(emoji.id),
                "name": str(emoji.name),
                "animated": bool(emoji.animated),
                "available": True,
                "url": str(emoji.url),
            }
            for emoji in guild.emojis
            if bool(getattr(emoji, "available", True))
        ]
        snapshot["analytics"] = (await self.analytics.dashboard(guild.id)).to_snapshot()
        snapshot["meta"] = {
            **dict(snapshot.get("meta") or {}),
            "page_revisions": build_page_revisions(snapshot),
        }
        await self.repository.upsert_snapshot(guild.id, snapshot, self.worker_id)

    async def _register_notification_views(self) -> None:
        bot_user = self.bot.user
        for guild in self.bot.guilds:
            if bot_user is not None:
                try:
                    await adopt_legacy_notification_panel(
                        guild=guild,
                        bot_user_id=bot_user.id,
                        resources=self.executor.resources,
                        repository=self.repository,
                    )
                except Exception:
                    logger.exception(
                        "Could not adopt legacy notification role panel guild_id=%s", guild.id
                    )
            panel = await self.repository.get_notification_panel(guild.id)
            if panel is None or not panel.buttons:
                continue
            view = NotificationRoleView(panel)
            if panel.message_id is None:
                self.bot.add_view(view)
            else:
                self.bot.add_view(view, message_id=panel.message_id)

    @staticmethod
    def _affects_quiz_scheduler(action: ControlActionRecord) -> bool:
        if action.action_type in _QUIZ_SCHEDULER_ACTIONS:
            return True
        if action.action_type is not ControlActionType.SAVE_PAGE:
            return False
        for change in action.payload.get("changes", []):
            if not isinstance(change, dict):
                continue
            try:
                nested = ControlActionType(str(change.get("action_type") or ""))
            except ValueError:
                continue
            if nested in _QUIZ_SCHEDULER_ACTIONS:
                return True
        return False

    def _notify_runtime_schedulers(self, action: ControlActionRecord) -> None:
        if not self._affects_quiz_scheduler(action):
            return
        cog = self.bot.get_cog("QuizzesCog")
        if cog is not None and hasattr(cog, "notify_scheduler"):
            cast(QuizScheduler, cog).notify_scheduler(action.guild_id)

    @staticmethod
    def _affects_telemetry_filter(action: ControlActionRecord) -> bool:
        if action.action_type in _TELEMETRY_FILTER_ACTIONS:
            return True
        return action.action_type is ControlActionType.SAVE_PAGE

    async def _refresh_voice_eligibility(self, action: ControlActionRecord) -> None:
        if self._affects_telemetry_filter(action):
            collector = getattr(self, "telemetry_collector", None)
            guild = self.bot.get_guild(action.guild_id) if collector is not None else None
            await refresh_voice_eligibility(
                getattr(self, "telemetry_filter", None), collector, action.guild_id, guild
            )

    async def _execute_snapshot_refresh(self, action: ControlActionRecord) -> dict[str, Any]:
        guild = self.bot.get_guild(action.guild_id)
        if guild is None:
            raise ActionRejected("Rob-bot is no longer connected to that server.")
        member = guild.get_member(action.actor_id)
        if member is None:
            try:
                member = await guild.fetch_member(action.actor_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                raise ActionRejected(
                    "Your Discord membership could not be verified. Sign in again and retry."
                ) from error
        permissions = member.guild_permissions
        if not permissions.administrator and not permissions.manage_guild:
            raise ActionRejected("Manage Server permission is required to refresh control state.")
        validate_action_payload(action.action_type, action.payload)
        await self._refresh_snapshot(action.guild_id)
        return {"snapshot_refreshed": True}

    async def _execute_action(self, action: ControlActionRecord) -> dict[str, Any]:
        if action.action_type is ControlActionType.REFRESH_SNAPSHOT:
            return await self._execute_snapshot_refresh(action)
        if action.action_type is ControlActionType.SAVE_PAGE:
            return await self.page_saves.execute(action)
        return await self.executor.execute(action)

    async def _process_action(self, action: ControlActionRecord) -> None:
        refresh_after_action = action.action_type is not ControlActionType.REFRESH_SNAPSHOT
        try:
            result = await self._execute_action(action)
        except ActionRejected as error:
            await self.repository.reject(action.id, str(error))
        except ValueError as error:
            await self.repository.reject(action.id, str(error))
        except Exception:
            reference = secrets.token_hex(4).upper()
            logger.exception(
                "Control action failed action_id=%s guild_id=%s actor_id=%s error_reference=%s",
                action.id,
                action.guild_id,
                action.actor_id,
                reference,
            )
            await self.repository.fail(
                action.id,
                "The action failed unexpectedly.",
                reference,
            )
        else:
            await self.repository.complete(action.id, result)
            self._notify_runtime_schedulers(action)
            await self._refresh_voice_eligibility(action)

        if not refresh_after_action:
            return
        try:
            await self._refresh_snapshot(action.guild_id)
        except Exception:
            logger.exception(
                "Could not refresh control snapshot after action action_id=%s guild_id=%s",
                action.id,
                action.guild_id,
            )

    async def _drain_actions(self) -> int:
        if not self.settings.enable_background_tasks:
            return 0
        processed = 0
        async with self._drain_lock:
            while True:
                action = await self.repository.claim_next(self.worker_id)
                if action is None:
                    return processed
                await self._process_action(action)
                processed += 1

    async def _run_control_cycle(self, *, now: float) -> None:
        processed = await self._drain_actions()
        if processed:
            logger.info("Control always-on drain complete processed=%s", processed)
        if now < self._next_snapshot_heartbeat:
            return
        self._next_snapshot_heartbeat = now + _CONTROL_HEARTBEAT_SECONDS
        for guild in self.bot.guilds:
            try:
                await self._refresh_snapshot(guild.id)
            except Exception:
                logger.exception(
                    "Could not publish periodic control snapshot guild_id=%s", guild.id
                )

    async def _control_worker_loop(self) -> None:
        while True:
            try:
                now = asyncio.get_running_loop().time()
                await self._run_control_cycle(now=now)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Control always-on worker iteration failed")
            await asyncio.sleep(_CONTROL_POLL_SECONDS)

    def _ensure_control_worker(self) -> None:
        if (
            not self.settings.enable_background_tasks
            or self.settings.control_worker_mode != "always_on"
        ):
            return
        task = self._control_task
        if task is not None and not task.done():
            return
        loop = asyncio.get_running_loop()
        self._next_snapshot_heartbeat = loop.time() + _CONTROL_HEARTBEAT_SECONDS
        self._control_task = loop.create_task(
            self._control_worker_loop(), name="rob-control-worker"
        )

    async def cog_unload(self) -> None:
        task = self._control_task
        self._control_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _initialize_ready(self) -> None:
        if not self.settings.enable_background_tasks:
            return
        async with self._startup_lock:
            if self._ready_initialized:
                return
            await self._register_notification_views()
            await self._drain_actions()
            for guild in self.bot.guilds:
                try:
                    await self._refresh_snapshot(guild.id)
                except Exception:
                    logger.exception(
                        "Could not publish initial control snapshot guild_id=%s", guild.id
                    )
            self._ready_initialized = True
            if (
                self.settings.control_worker_mode == "webhook"
                and self.settings.control_wake_webhook_id is None
            ):
                logger.warning(
                    "CONTROL_WAKE_WEBHOOK_ID is not configured; browser actions will only drain at bot startup"
                )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self._initialize_ready()
        self._ensure_control_worker()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        webhook_id = self.settings.control_wake_webhook_id
        if (
            not self.settings.enable_background_tasks
            or webhook_id is None
            or message.webhook_id != webhook_id
        ):
            return
        logger.info("Control wake received webhook_id=%s", webhook_id)
        try:
            await message.delete()
        except discord.HTTPException:
            logger.warning("Could not delete Control wake message webhook_id=%s", webhook_id)
        processed = await self._drain_actions()
        logger.info("Control wake drain complete processed=%s", processed)


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "ControlPlaneCog")

    executor = ControlActionExecutor(
        bot=bot,
        settings=runtime.settings,
        resources=runtime.resources,
        features=runtime.features,
        provisioner=runtime.provisioner,
        tickets=runtime.tickets,
        reputation=runtime.reputation,
        quizzes=runtime.quizzes,
        ai_sources=runtime.ai_sources,
        control=runtime.control,
        role_sync=runtime.reputation_role_sync,
        job_state=runtime.job_state,
        ticket_panel_opener_getter=lambda: runtime.ticket_panel_opener,
        ticket_panel_refresh_getter=lambda: runtime.ticket_panel_refresh,
    )
    snapshots = GuildSnapshotBuilder(
        resources=runtime.resources,
        features=runtime.features,
        tickets=runtime.tickets,
        ai_sources=runtime.ai_sources,
        control=runtime.control,
        provisioner=runtime.provisioner,
        settings=runtime.settings,
        quizzes=runtime.quizzes,
    )
    await bot.add_cog(
        ControlPlaneCog(
            bot=bot,
            settings=runtime.settings,
            repository=runtime.control,
            executor=executor,
            snapshots=snapshots,
            analytics=runtime.analytics,
            telemetry_filter=runtime.telemetry_filter,
            telemetry_collector=runtime.telemetry_collector,
            ticket_lock=runtime.tickets.guild_lock,
        )
    )
