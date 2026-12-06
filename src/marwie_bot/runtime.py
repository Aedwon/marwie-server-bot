from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import discord
from discord.ext import commands

from marwie_bot.config.settings import Settings
from marwie_bot.db.job_state import SQLAlchemyJobStateRepository
from marwie_bot.db.session import Database
from marwie_bot.db.types import utc_now
from marwie_bot.features.ai_updates.repository import SQLAlchemyAIUpdatesRepository
from marwie_bot.features.analytics.repository import SQLAlchemyAnalyticsRepository
from marwie_bot.features.analytics.service import AnalyticsService
from marwie_bot.features.analytics.telemetry_collector import TelemetryCollector
from marwie_bot.features.analytics.telemetry_filter import ListenerEligibilityCache
from marwie_bot.features.analytics.telemetry_repository import SQLAlchemyTelemetryRepository
from marwie_bot.features.configuration.provisioning import AutoSetupService
from marwie_bot.features.configuration.repository import (
    SQLAlchemyFeatureConfigRepository,
    SQLAlchemyResourceRepository,
)
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.control_plane.repository import SQLAlchemyControlRepository
from marwie_bot.features.message_logs.cache import MessageLogCache
from marwie_bot.features.moderation.repository import SQLAlchemyModerationRepository
from marwie_bot.features.moderation.service import ModerationService
from marwie_bot.features.quizzes.repository import SQLAlchemyQuizRepository
from marwie_bot.features.quizzes.service import QuizService
from marwie_bot.features.reputation.repository import SQLAlchemyReputationRepository
from marwie_bot.features.reputation.role_sync import ReputationRoleSyncService
from marwie_bot.features.reputation.service import ReputationService
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository
from marwie_bot.features.tickets.service import TicketService
from marwie_bot.features.tickets.views import TicketCallback


@dataclass(slots=True)
class BotRuntime:
    """Shared dependency container constructed once in ``MarwieBot.setup_hook``."""

    database: Database
    settings: Settings
    clock: Callable[[], datetime]
    resources: ResourceService
    features: FeatureConfigService
    job_state: SQLAlchemyJobStateRepository
    ai_sources: SQLAlchemyAIUpdatesRepository
    provisioner: AutoSetupService
    ticket_repository: SQLAlchemyTicketRepository
    tickets: TicketService
    reputation: ReputationService
    reputation_role_sync: ReputationRoleSyncService
    quiz_repository: SQLAlchemyQuizRepository
    quizzes: QuizService
    moderation: ModerationService
    analytics: AnalyticsService
    telemetry_repo: SQLAlchemyTelemetryRepository
    telemetry_filter: ListenerEligibilityCache
    telemetry_collector: TelemetryCollector
    control: SQLAlchemyControlRepository
    message_log_cache: MessageLogCache
    ticket_panel_opener: TicketCallback | None = None
    ticket_panel_refresh: Callable[[discord.Guild], Awaitable[dict[str, int]]] | None = None

    @classmethod
    def create(
        cls,
        database: Database,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> BotRuntime:
        ticket_repository = SQLAlchemyTicketRepository(database)
        tickets = TicketService(ticket_repository)
        resources = ResourceService(
            SQLAlchemyResourceRepository(database), ticket_lock=tickets.guild_lock
        )
        features = FeatureConfigService(
            SQLAlchemyFeatureConfigRepository(database), ticket_lock=tickets.guild_lock
        )
        job_state = SQLAlchemyJobStateRepository(database)
        quiz_repository = SQLAlchemyQuizRepository(database)
        telemetry_repo = SQLAlchemyTelemetryRepository(database)
        telemetry_filter = ListenerEligibilityCache(
            resources, features, protected_channels=ticket_repository.protected_channel_ids
        )
        telemetry_collector = TelemetryCollector(
            telemetry_repo,
            job_state,
            clock=clock,
        )
        return cls(
            database=database,
            settings=settings,
            clock=clock,
            resources=resources,
            features=features,
            job_state=job_state,
            ai_sources=SQLAlchemyAIUpdatesRepository(database),
            provisioner=AutoSetupService(resources),
            ticket_repository=ticket_repository,
            tickets=tickets,
            reputation=ReputationService(SQLAlchemyReputationRepository(database)),
            reputation_role_sync=ReputationRoleSyncService(resources, features),
            quiz_repository=quiz_repository,
            quizzes=QuizService(quiz_repository),
            moderation=ModerationService(SQLAlchemyModerationRepository(database)),
            analytics=AnalyticsService(
                database,
                repository=SQLAlchemyAnalyticsRepository(database),
            ),
            telemetry_repo=telemetry_repo,
            telemetry_filter=telemetry_filter,
            telemetry_collector=telemetry_collector,
            control=SQLAlchemyControlRepository(database),
            message_log_cache=MessageLogCache(
                settings.message_log_cache_dir,
                max_total_bytes=settings.message_log_cache_max_bytes,
                max_attachment_bytes=settings.message_log_max_attachment_bytes,
                ttl_hours=settings.message_log_cache_ttl_hours,
                max_messages=settings.message_log_cache_max_messages,
                read_only=settings.cutover_read_only,
                clock=clock,
            ),
        )


def require_runtime(bot: commands.Bot, cog_name: str) -> BotRuntime:
    """Return the active ``BotRuntime`` or raise if extensions load out of order."""
    runtime = getattr(bot, "runtime", None)
    if not isinstance(runtime, BotRuntime):
        raise RuntimeError(f"BotRuntime is not initialized before loading {cog_name}")
    return runtime
