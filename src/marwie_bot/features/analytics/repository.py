from __future__ import annotations

import logging
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.config.resources import FeatureName
from marwie_bot.db.models import (
    AnonymousMessage,
    AnonymousQuestion,
    FeatureFlag,
    ModerationCase,
    QuizAnswer,
    ReputationEvent,
    Ticket,
    TicketEvent,
)
from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc
from marwie_bot.features.analytics.telemetry_models import (
    GuildActivityDaily,
    GuildActivityHourly,
    TelemetryCoverage,
)
from marwie_bot.features.analytics.telemetry_repository import (
    CoverageWindowRow,
    DailyActivityRow,
    HourlyActivityRow,
    SQLAlchemyTelemetryRepository,
    truncate_to_utc_day,
    truncate_to_utc_hour,
)
from marwie_bot.features.configuration.schemas import AnalyticsFeatureConfig

logger = logging.getLogger(__name__)

_TICKET_EVENT_TYPES: tuple[str, ...] = ("opened", "closed", "open", "reopened")
_REOPEN_EVENT_TYPES: tuple[str, ...] = ("open", "reopened")
_ACTIVE_TICKET_STATUSES: tuple[str, ...] = ("open", "claimed")
_SQL_BOUND_PADDING = timedelta(seconds=1)
_IN_CLAUSE_CHUNK_SIZE = 500


def _coerce_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str):
        return ensure_utc(datetime.fromisoformat(value.strip()))
    raise TypeError(f"Unsupported timestamp value from analytics query: {type(value)!r}")


def _filter_utc_window(
    values: Sequence[datetime | str],
    period_start: datetime,
    period_end: datetime,
) -> tuple[datetime, ...]:
    filtered: list[datetime] = []
    for raw in values:
        ts = _coerce_utc(raw)
        if ts is not None and period_start <= ts < period_end:
            filtered.append(ts)
    return tuple(filtered)


@dataclass(frozen=True, slots=True)
class TicketEventSample:
    """Minimal canonical ticket lifecycle event row used for read-model aggregation."""

    ticket_id: int
    event: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class QuizAnswerSample:
    """Minimal quiz answer observation preserving accuracy numerator and denominator."""

    answered_at: datetime
    is_correct: bool


@dataclass(frozen=True, slots=True)
class TicketOperationalSummary:
    """Event-based ticket operational metrics for a single half-open UTC window."""

    opened: int
    closed_events: int
    closed_distinct: int
    reopened: int
    open_backlog: int
    median_close_seconds: int | None


@dataclass(frozen=True, slots=True)
class AnalyticsActivityData:
    """Guild-scoped canonical business timestamps and counts over a queried UTC window."""

    moderation_timestamps: tuple[datetime, ...]
    ticket_events: tuple[TicketEventSample, ...]
    ticket_opened_at_by_id: dict[int, datetime]
    open_ticket_backlog: int
    quiz_answers: tuple[QuizAnswerSample, ...]
    anonymous_question_timestamps: tuple[datetime, ...]
    anonymous_message_timestamps: tuple[datetime, ...]
    reputation_timestamps: tuple[datetime, ...]
    passive_enabled: bool = False
    hourly_activity: tuple[HourlyActivityRow, ...] = ()
    daily_activity: tuple[DailyActivityRow, ...] = ()
    message_coverage_windows: tuple[CoverageWindowRow, ...] = ()
    voice_coverage_windows: tuple[CoverageWindowRow, ...] = ()


def summarize_ticket_operations(
    events: Sequence[TicketEventSample],
    opened_at_by_id: Mapping[int, datetime],
    open_backlog: int,
    period_start: datetime,
    period_end: datetime,
) -> TicketOperationalSummary:
    """Compute event-based ticket counters and median close duration for [period_start, period_end)."""
    start_utc = ensure_utc(period_start)
    end_utc = ensure_utc(period_end)

    opened = 0
    closed_events = 0
    reopened = 0
    closed_ticket_ids: set[int] = set()
    durations: list[float] = []

    for ev in events:
        if not (start_utc <= ev.created_at < end_utc):
            continue
        if ev.event == "opened":
            opened += 1
        elif ev.event == "closed":
            closed_events += 1
            closed_ticket_ids.add(ev.ticket_id)
            open_ts = opened_at_by_id.get(ev.ticket_id)
            if open_ts is not None:
                durations.append(max(0.0, (ev.created_at - open_ts).total_seconds()))
        elif ev.event in _REOPEN_EVENT_TYPES:
            reopened += 1

    median_close = round(statistics.median(durations)) if durations else None
    return TicketOperationalSummary(
        opened=opened,
        closed_events=closed_events,
        closed_distinct=len(closed_ticket_ids),
        reopened=reopened,
        open_backlog=open_backlog,
        median_close_seconds=median_close,
    )


class AnalyticsRepository(Protocol):
    """Read-only analytics persistence interface."""

    async def earliest_activity_at(self, guild_id: int) -> datetime | None: ...

    async def fetch_activity(
        self,
        guild_id: int,
        period_start: datetime,
        period_end: datetime,
    ) -> AnalyticsActivityData: ...


class SQLAlchemyAnalyticsRepository:
    """SQLAlchemy analytics repository querying canonical business tables in UTC."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self._telemetry = SQLAlchemyTelemetryRepository(database)

    async def _is_passive_telemetry_enabled(self, session: AsyncSession, guild_id: int) -> bool:
        flag = (
            await session.execute(
                select(FeatureFlag)
                .where(
                    FeatureFlag.guild_id == guild_id,
                    FeatureFlag.feature == FeatureName.ANALYTICS.value,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        feature_enabled = flag.enabled if flag is not None else True
        if not feature_enabled:
            return False
        raw_config = flag.config_json if flag is not None else {}
        try:
            config = AnalyticsFeatureConfig.from_config(raw_config)
        except ValueError as exc:
            logger.warning(
                "Invalid analytics feature config for guild %s; passive telemetry disabled: %s",
                guild_id,
                exc,
            )
            return False
        return config.passive_enabled

    async def earliest_activity_at(self, guild_id: int) -> datetime | None:
        """Return the earliest UTC timestamp across canonical guild activity tables."""
        statements = (
            select(func.min(ModerationCase.created_at)).where(
                ModerationCase.guild_id == guild_id,
                ModerationCase.delivery_status == "applied",
            ),
            select(func.min(TicketEvent.created_at)).where(
                TicketEvent.guild_id == guild_id,
                TicketEvent.event.in_(_TICKET_EVENT_TYPES),
            ),
            select(func.min(QuizAnswer.answered_at)).where(QuizAnswer.guild_id == guild_id),
            # Published anonymous questions only (message_id IS NOT NULL); never read author columns.
            select(func.min(AnonymousQuestion.created_at)).where(
                AnonymousQuestion.guild_id == guild_id,
                AnonymousQuestion.message_id.is_not(None),
            ),
            # Published anonymous messages only (message_id IS NOT NULL); never read author columns.
            select(func.min(AnonymousMessage.created_at)).where(
                AnonymousMessage.guild_id == guild_id,
                AnonymousMessage.message_id.is_not(None),
            ),
            select(func.min(ReputationEvent.created_at)).where(
                ReputationEvent.guild_id == guild_id
            ),
        )

        candidates: list[datetime] = []
        async with self.database.read_session() as session:
            for statement in statements:
                raw = (await session.execute(statement)).scalar_one_or_none()
                ts = _coerce_utc(raw)
                if ts is not None:
                    candidates.append(ts)

            if await self._is_passive_telemetry_enabled(session, guild_id):
                passive_statements = (
                    select(func.min(GuildActivityHourly.bucket_start)).where(
                        GuildActivityHourly.guild_id == guild_id
                    ),
                    select(func.min(GuildActivityDaily.bucket_day)).where(
                        GuildActivityDaily.guild_id == guild_id
                    ),
                    select(func.min(TelemetryCoverage.window_start)).where(
                        TelemetryCoverage.guild_id == guild_id,
                        TelemetryCoverage.status == "healthy",
                    ),
                )
                for statement in passive_statements:
                    raw = (await session.execute(statement)).scalar_one_or_none()
                    ts = _coerce_utc(raw)
                    if ts is not None:
                        candidates.append(ts)

        return min(candidates) if candidates else None

    async def fetch_activity(
        self,
        guild_id: int,
        period_start: datetime,
        period_end: datetime,
    ) -> AnalyticsActivityData:
        """Fetch guild-scoped canonical activity within exact half-open [period_start, period_end)."""
        start_utc = ensure_utc(period_start)
        end_utc = ensure_utc(period_end)
        if start_utc >= end_utc:
            return AnalyticsActivityData(
                moderation_timestamps=(),
                ticket_events=(),
                ticket_opened_at_by_id={},
                open_ticket_backlog=await self._count_open_backlog(guild_id),
                quiz_answers=(),
                anonymous_question_timestamps=(),
                anonymous_message_timestamps=(),
                reputation_timestamps=(),
            )

        # Pad SQL bounds by 1 second so SQLite 19-char CURRENT_TIMESTAMP rows are never missed
        # by lexicographical string comparisons against 26-char microsecond bounds.
        sql_start = start_utc - _SQL_BOUND_PADDING
        sql_end = end_utc + _SQL_BOUND_PADDING

        async with self.database.read_session() as session:
            moderation_rows = (
                (
                    await session.execute(
                        select(ModerationCase.created_at).where(
                            ModerationCase.guild_id == guild_id,
                            ModerationCase.delivery_status == "applied",
                            ModerationCase.created_at >= sql_start,
                            ModerationCase.created_at < sql_end,
                        )
                    )
                )
                .scalars()
                .all()
            )
            moderation_timestamps = _filter_utc_window(moderation_rows, start_utc, end_utc)

            raw_ticket_events = (
                await session.execute(
                    select(
                        TicketEvent.ticket_id,
                        TicketEvent.event,
                        TicketEvent.created_at,
                    ).where(
                        TicketEvent.guild_id == guild_id,
                        TicketEvent.event.in_(_TICKET_EVENT_TYPES),
                        TicketEvent.created_at >= sql_start,
                        TicketEvent.created_at < sql_end,
                    )
                )
            ).all()
            ticket_events_list: list[TicketEventSample] = []
            closed_ticket_ids_set: set[int] = set()
            for ticket_id, event_name, raw_ts in raw_ticket_events:
                ts = _coerce_utc(raw_ts)
                if ts is not None and start_utc <= ts < end_utc:
                    ticket_events_list.append(
                        TicketEventSample(
                            ticket_id=int(ticket_id),
                            event=str(event_name),
                            created_at=ts,
                        )
                    )
                    if event_name == "closed":
                        closed_ticket_ids_set.add(int(ticket_id))

            open_ticket_backlog = await self._query_open_backlog(session, guild_id)

            ticket_opened_at_by_id: dict[int, datetime] = {}
            closed_ticket_ids = sorted(closed_ticket_ids_set)
            for idx in range(0, len(closed_ticket_ids), _IN_CLAUSE_CHUNK_SIZE):
                chunk = closed_ticket_ids[idx : idx + _IN_CLAUSE_CHUNK_SIZE]
                opened_rows = (
                    await session.execute(
                        select(TicketEvent.ticket_id, func.min(TicketEvent.created_at))
                        .where(
                            TicketEvent.guild_id == guild_id,
                            TicketEvent.ticket_id.in_(chunk),
                            TicketEvent.event == "opened",
                        )
                        .group_by(TicketEvent.ticket_id)
                    )
                ).all()
                for tid, raw_open_ts in opened_rows:
                    open_ts = _coerce_utc(raw_open_ts)
                    if open_ts is not None:
                        ticket_opened_at_by_id[int(tid)] = open_ts

                missing = [tid for tid in chunk if tid not in ticket_opened_at_by_id]
                if missing:
                    fallback_rows = (
                        await session.execute(
                            select(Ticket.id, Ticket.created_at).where(
                                Ticket.guild_id == guild_id,
                                Ticket.id.in_(missing),
                            )
                        )
                    ).all()
                    for tid, raw_created_at in fallback_rows:
                        created_ts = _coerce_utc(raw_created_at)
                        if created_ts is not None:
                            ticket_opened_at_by_id[int(tid)] = created_ts

            raw_quiz_answers = (
                await session.execute(
                    select(QuizAnswer.answered_at, QuizAnswer.is_correct).where(
                        QuizAnswer.guild_id == guild_id,
                        QuizAnswer.answered_at >= sql_start,
                        QuizAnswer.answered_at < sql_end,
                    )
                )
            ).all()
            quiz_answers: list[QuizAnswerSample] = []
            for raw_answered_at, is_correct in raw_quiz_answers:
                ts = _coerce_utc(raw_answered_at)
                if ts is not None and start_utc <= ts < end_utc:
                    quiz_answers.append(
                        QuizAnswerSample(answered_at=ts, is_correct=bool(is_correct))
                    )

            # Published anonymous records only (message_id IS NOT NULL).
            anon_question_rows = (
                (
                    await session.execute(
                        select(AnonymousQuestion.created_at).where(
                            AnonymousQuestion.guild_id == guild_id,
                            AnonymousQuestion.message_id.is_not(None),
                            AnonymousQuestion.created_at >= sql_start,
                            AnonymousQuestion.created_at < sql_end,
                        )
                    )
                )
                .scalars()
                .all()
            )
            anonymous_question_timestamps = _filter_utc_window(
                anon_question_rows, start_utc, end_utc
            )

            anon_message_rows = (
                (
                    await session.execute(
                        select(AnonymousMessage.created_at).where(
                            AnonymousMessage.guild_id == guild_id,
                            AnonymousMessage.message_id.is_not(None),
                            AnonymousMessage.created_at >= sql_start,
                            AnonymousMessage.created_at < sql_end,
                        )
                    )
                )
                .scalars()
                .all()
            )
            anonymous_message_timestamps = _filter_utc_window(anon_message_rows, start_utc, end_utc)

            reputation_rows = (
                (
                    await session.execute(
                        select(ReputationEvent.created_at).where(
                            ReputationEvent.guild_id == guild_id,
                            ReputationEvent.created_at >= sql_start,
                            ReputationEvent.created_at < sql_end,
                        )
                    )
                )
                .scalars()
                .all()
            )
            reputation_timestamps = _filter_utc_window(reputation_rows, start_utc, end_utc)

            passive_enabled = await self._is_passive_telemetry_enabled(session, guild_id)
            hourly_activity: tuple[HourlyActivityRow, ...] = ()
            daily_activity: tuple[DailyActivityRow, ...] = ()
            message_coverage_windows: tuple[CoverageWindowRow, ...] = ()
            voice_coverage_windows: tuple[CoverageWindowRow, ...] = ()
            if passive_enabled:
                hourly_activity = tuple(
                    await self._telemetry.hourly_series(
                        guild_id, truncate_to_utc_hour(start_utc), end_utc, session=session
                    )
                )
                daily_activity = tuple(
                    await self._telemetry.daily_series(
                        guild_id, truncate_to_utc_day(start_utc), end_utc, session=session
                    )
                )
                message_coverage_windows = tuple(
                    await self._telemetry.coverage_windows(
                        guild_id, "messages", start_utc, end_utc, session=session
                    )
                )
                voice_coverage_windows = tuple(
                    await self._telemetry.coverage_windows(
                        guild_id, "voice", start_utc, end_utc, session=session
                    )
                )

        return AnalyticsActivityData(
            moderation_timestamps=moderation_timestamps,
            ticket_events=tuple(ticket_events_list),
            ticket_opened_at_by_id=ticket_opened_at_by_id,
            open_ticket_backlog=open_ticket_backlog,
            quiz_answers=tuple(quiz_answers),
            anonymous_question_timestamps=anonymous_question_timestamps,
            anonymous_message_timestamps=anonymous_message_timestamps,
            reputation_timestamps=reputation_timestamps,
            passive_enabled=passive_enabled,
            hourly_activity=hourly_activity,
            daily_activity=daily_activity,
            message_coverage_windows=message_coverage_windows,
            voice_coverage_windows=voice_coverage_windows,
        )

    async def _query_open_backlog(self, session: AsyncSession, guild_id: int) -> int:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Ticket)
                    .where(
                        Ticket.guild_id == guild_id,
                        Ticket.status.in_(_ACTIVE_TICKET_STATUSES),
                    )
                )
            ).scalar_one()
        )

    async def _count_open_backlog(self, guild_id: int) -> int:
        async with self.database.read_session() as session:
            return await self._query_open_backlog(session, guild_id)
