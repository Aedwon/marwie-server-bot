from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta

from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc, utc_now
from marwie_bot.features.analytics.models import (
    RANGE_KEYS,
    AnalyticsDashboardV2,
    BucketGranularity,
    CoverageSummary,
    MetricBucket,
    RangeKey,
    RangeReport,
    plan_buckets,
)
from marwie_bot.features.analytics.repository import (
    AnalyticsActivityData,
    AnalyticsRepository,
    SQLAlchemyAnalyticsRepository,
    summarize_ticket_operations,
)
from marwie_bot.features.analytics.telemetry_repository import (
    summarize_coverage,
    truncate_to_utc_day,
)

_REOPEN_EVENTS = ("open", "reopened")


@dataclass(frozen=True, slots=True)
class WeeklyAnalytics:
    period_start: datetime
    period_end: datetime
    moderation_cases: int
    tickets_opened: int
    tickets_closed: int
    quiz_answers: int
    quiz_accuracy: float | None
    anonymous_questions: int
    reputation_events: int

    def to_snapshot(self) -> dict[str, str | int | float | None]:
        return {
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "moderation_cases": self.moderation_cases,
            "tickets_opened": self.tickets_opened,
            "tickets_closed": self.tickets_closed,
            "quiz_answers": self.quiz_answers,
            "quiz_accuracy": self.quiz_accuracy,
            "anonymous_questions": self.anonymous_questions,
            "reputation_events": self.reputation_events,
        }


def _build_coverage(
    activity: AnalyticsActivityData,
    *,
    period_start: datetime,
    period_end: datetime,
) -> dict[str, CoverageSummary]:
    return {
        "business_events": CoverageSummary(
            status="complete",
            covered_ratio=1.0,
            gap_count=0,
            dropped_events=0,
            note=None,
        ),
        "messages": summarize_coverage(
            activity.message_coverage_windows,
            period_start=period_start,
            period_end=period_end,
            passive_enabled=activity.passive_enabled,
        ),
        "voice": summarize_coverage(
            activity.voice_coverage_windows,
            period_start=period_start,
            period_end=period_end,
            passive_enabled=activity.passive_enabled,
        ),
    }


def _build_range_report(
    *,
    range_key: RangeKey,
    granularity: BucketGranularity,
    slices: list[tuple[datetime, datetime]],
    generated_at: datetime,
    activity: AnalyticsActivityData,
) -> RangeReport:
    period_start = slices[0][0]
    period_end = slices[-1][1]
    bucket_starts = [b_start for b_start, _b_end in slices]
    bucket_count = len(slices)

    mod_counts = [0] * bucket_count
    ticket_open_counts = [0] * bucket_count
    ticket_close_counts = [0] * bucket_count
    ticket_reopen_counts = [0] * bucket_count
    quiz_answer_counts = [0] * bucket_count
    quiz_correct_counts = [0] * bucket_count
    anon_question_counts = [0] * bucket_count
    anon_message_counts = [0] * bucket_count
    reputation_counts = [0] * bucket_count
    msg_counts = [0] * bucket_count
    voice_counts = [0] * bucket_count

    def bucket_index(ts: datetime) -> int | None:
        if ts < period_start or ts >= period_end:
            return None
        return bisect_right(bucket_starts, ts) - 1

    for ts in activity.moderation_timestamps:
        idx = bucket_index(ts)
        if idx is not None:
            mod_counts[idx] += 1

    for ev in activity.ticket_events:
        idx = bucket_index(ev.created_at)
        if idx is None:
            continue
        if ev.event == "opened":
            ticket_open_counts[idx] += 1
        elif ev.event == "closed":
            ticket_close_counts[idx] += 1
        elif ev.event in _REOPEN_EVENTS:
            ticket_reopen_counts[idx] += 1

    for sample in activity.quiz_answers:
        idx = bucket_index(sample.answered_at)
        if idx is None:
            continue
        quiz_answer_counts[idx] += 1
        if sample.is_correct:
            quiz_correct_counts[idx] += 1

    for ts in activity.anonymous_question_timestamps:
        idx = bucket_index(ts)
        if idx is not None:
            anon_question_counts[idx] += 1

    for ts in activity.anonymous_message_timestamps:
        idx = bucket_index(ts)
        if idx is not None:
            anon_message_counts[idx] += 1

    for ts in activity.reputation_timestamps:
        idx = bucket_index(ts)
        if idx is not None:
            reputation_counts[idx] += 1

    if activity.passive_enabled:
        hourly_days: set[datetime] = set()
        for hourly_row in activity.hourly_activity:
            if (
                hourly_row.bucket_start + timedelta(hours=1) > period_start
                and hourly_row.bucket_start < period_end
            ):
                hourly_days.add(truncate_to_utc_day(hourly_row.bucket_start))
                idx = bucket_index(max(hourly_row.bucket_start, period_start))
                if idx is not None:
                    msg_counts[idx] += hourly_row.human_messages
                    voice_counts[idx] += hourly_row.voice_member_minutes

        for daily_row in activity.daily_activity:
            if (
                daily_row.bucket_day not in hourly_days
                and daily_row.bucket_day + timedelta(days=1) > period_start
                and daily_row.bucket_day < period_end
            ):
                idx = bucket_index(max(daily_row.bucket_day, period_start))
                if idx is not None:
                    msg_counts[idx] += daily_row.human_messages
                    voice_counts[idx] += daily_row.voice_member_minutes

    coverage = _build_coverage(activity, period_start=period_start, period_end=period_end)

    def _bucket_passive_values(
        b_start: datetime, b_end: datetime, idx: int
    ) -> tuple[int | None, int | None]:
        if not activity.passive_enabled:
            return (None, None)
        bucket_msg_cov = summarize_coverage(
            activity.message_coverage_windows,
            period_start=b_start,
            period_end=b_end,
            passive_enabled=activity.passive_enabled,
        )
        bucket_voice_cov = summarize_coverage(
            activity.voice_coverage_windows,
            period_start=b_start,
            period_end=b_end,
            passive_enabled=activity.passive_enabled,
        )
        return (
            None if bucket_msg_cov.status == "unavailable" else msg_counts[idx],
            None if bucket_voice_cov.status == "unavailable" else voice_counts[idx],
        )

    series_items: list[MetricBucket] = []
    for idx, (b_start, b_end) in enumerate(slices):
        bucket_human_messages, bucket_voice_minutes = _bucket_passive_values(b_start, b_end, idx)
        series_items.append(
            MetricBucket(
                period_start=b_start,
                period_end=b_end,
                moderation_cases=mod_counts[idx],
                tickets_opened=ticket_open_counts[idx],
                tickets_closed=ticket_close_counts[idx],
                tickets_reopened=ticket_reopen_counts[idx],
                quiz_answers=quiz_answer_counts[idx],
                quiz_correct=quiz_correct_counts[idx],
                anonymous_questions=anon_question_counts[idx],
                anonymous_messages=anon_message_counts[idx],
                reputation_events=reputation_counts[idx],
                human_messages=bucket_human_messages,
                voice_member_minutes=bucket_voice_minutes,
            )
        )
    series = tuple(series_items)

    ticket_summary = summarize_ticket_operations(
        activity.ticket_events,
        activity.ticket_opened_at_by_id,
        activity.open_ticket_backlog,
        period_start,
        period_end,
    )

    total_human_messages = None if coverage["messages"].status == "unavailable" else sum(msg_counts)
    total_voice_minutes = None if coverage["voice"].status == "unavailable" else sum(voice_counts)

    totals = MetricBucket(
        period_start=period_start,
        period_end=period_end,
        moderation_cases=sum(mod_counts),
        tickets_opened=ticket_summary.opened,
        tickets_closed=ticket_summary.closed_events,
        tickets_reopened=ticket_summary.reopened,
        quiz_answers=sum(quiz_answer_counts),
        quiz_correct=sum(quiz_correct_counts),
        anonymous_questions=sum(anon_question_counts),
        anonymous_messages=sum(anon_message_counts),
        reputation_events=sum(reputation_counts),
        human_messages=total_human_messages,
        voice_member_minutes=total_voice_minutes,
    )

    return RangeReport(
        range_key=range_key,
        bucket_granularity=granularity,
        period_start=period_start,
        period_end=period_end,
        generated_at=generated_at,
        coverage=coverage,
        totals=totals,
        quiz_accuracy=totals.quiz_accuracy,
        tickets_closed_distinct=ticket_summary.closed_distinct,
        open_ticket_backlog=ticket_summary.open_backlog,
        ticket_median_close_seconds=ticket_summary.median_close_seconds,
        series=series,
    )


class AnalyticsService:
    """Authoritative analytics read-model service."""

    def __init__(
        self,
        database: Database | None = None,
        repository: AnalyticsRepository | None = None,
    ) -> None:
        if repository is None:
            if database is None:
                raise ValueError("AnalyticsService requires either a database or a repository")
            repository = SQLAlchemyAnalyticsRepository(database)
        self.database = database
        self.repository = repository

    async def weekly(self, guild_id: int, now: datetime | None = None) -> WeeklyAnalytics:
        """Return the 7-day rolling summary over [now-168h, now) backed by canonical events."""
        report = await self.range_report(guild_id, "7d", now=now)
        return WeeklyAnalytics(
            period_start=report.period_start,
            period_end=report.period_end,
            moderation_cases=report.totals.moderation_cases,
            tickets_opened=report.totals.tickets_opened,
            tickets_closed=report.totals.tickets_closed,
            quiz_answers=report.totals.quiz_answers,
            quiz_accuracy=report.quiz_accuracy.rate,
            anonymous_questions=report.totals.anonymous_questions,
            reputation_events=report.totals.reputation_events,
        )

    async def range_report(
        self,
        guild_id: int,
        range_key: RangeKey = "7d",
        now: datetime | None = None,
    ) -> RangeReport:
        """Build an authoritative multi-bucket analytics report for one rolling UTC range."""
        current = ensure_utc(now if now is not None else utc_now())
        earliest = (
            await self.repository.earliest_activity_at(guild_id) if range_key == "all" else None
        )
        granularity, slices = plan_buckets(range_key, current, earliest=earliest)
        period_start = slices[0][0]
        period_end = slices[-1][1]
        activity = await self.repository.fetch_activity(guild_id, period_start, period_end)
        return _build_range_report(
            range_key=range_key,
            granularity=granularity,
            slices=slices,
            generated_at=current,
            activity=activity,
        )

    async def dashboard(self, guild_id: int, now: datetime | None = None) -> AnalyticsDashboardV2:
        """Build all six analytics ranges consistently from one guild activity snapshot."""
        current = ensure_utc(now if now is not None else utc_now())
        earliest = await self.repository.earliest_activity_at(guild_id)
        planned = {
            key: plan_buckets(key, current, earliest=earliest if key == "all" else None)
            for key in RANGE_KEYS
        }
        min_start = min(slices[0][0] for _granularity, slices in planned.values())
        activity = await self.repository.fetch_activity(guild_id, min_start, current)
        reports = {
            key: _build_range_report(
                range_key=key,
                granularity=granularity,
                slices=slices,
                generated_at=current,
                activity=activity,
            )
            for key, (granularity, slices) in planned.items()
        }
        return AnalyticsDashboardV2(ranges=reports, generated_at=current, default_range="7d")
