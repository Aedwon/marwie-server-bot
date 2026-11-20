from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from marwie_bot.db.types import ensure_utc, format_rfc3339_utc

RangeKey = Literal["1d", "3d", "7d", "2w", "1m", "all"]
RANGE_KEYS: tuple[RangeKey, ...] = ("1d", "3d", "7d", "2w", "1m", "all")
CoverageStatus = Literal["complete", "partial", "unavailable"]
BucketGranularity = Literal["hour", "6hour", "day", "week"]

_MAX_ALL_BUCKETS = 12
_ONE_MICROSECOND = timedelta(microseconds=1)
_FIXED_RANGE_SPECS: dict[str, tuple[BucketGranularity, int, timedelta]] = {
    "1d": ("hour", 24, timedelta(hours=1)),
    "3d": ("6hour", 12, timedelta(hours=6)),
    "7d": ("day", 7, timedelta(days=1)),
    "2w": ("day", 14, timedelta(days=1)),
    "1m": ("day", 30, timedelta(days=1)),
}


@dataclass(frozen=True, slots=True)
class RatioValue:
    """Numerator/denominator ratio preserving sample size for multi-bucket aggregation."""

    numerator: int
    denominator: int

    @property
    def rate(self) -> float | None:
        return (self.numerator / self.denominator) if self.denominator else None


@dataclass(frozen=True, slots=True)
class CoverageSummary:
    """Telemetry or query coverage metadata for one metric family."""

    status: CoverageStatus
    covered_ratio: float
    gap_count: int
    dropped_events: int
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "covered_ratio": self.covered_ratio,
            "gap_count": self.gap_count,
            "dropped_events": self.dropped_events,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class MetricBucket:
    """Single half-open UTC time bucket of authoritative and passive analytics metrics."""

    period_start: datetime
    period_end: datetime
    moderation_cases: int
    tickets_opened: int
    tickets_closed: int
    tickets_reopened: int
    quiz_answers: int
    quiz_correct: int
    anonymous_questions: int
    anonymous_messages: int
    reputation_events: int
    human_messages: int | None
    voice_member_minutes: int | None

    @property
    def quiz_accuracy(self) -> RatioValue:
        return RatioValue(numerator=self.quiz_correct, denominator=self.quiz_answers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_start": format_rfc3339_utc(self.period_start),
            "period_end": format_rfc3339_utc(self.period_end),
            "moderation_cases": self.moderation_cases,
            "tickets_opened": self.tickets_opened,
            "tickets_closed": self.tickets_closed,
            "tickets_reopened": self.tickets_reopened,
            "quiz_answers": self.quiz_answers,
            "quiz_correct": self.quiz_correct,
            "quiz_accuracy": self.quiz_accuracy.rate,
            "anonymous_questions": self.anonymous_questions,
            "anonymous_messages": self.anonymous_messages,
            "reputation_events": self.reputation_events,
            "human_messages": self.human_messages,
            "voice_member_minutes": self.voice_member_minutes,
        }


@dataclass(frozen=True, slots=True)
class RangeReport:
    """Complete analytics read-model report for a single rolling time range."""

    range_key: RangeKey
    bucket_granularity: BucketGranularity
    period_start: datetime
    period_end: datetime
    generated_at: datetime
    coverage: dict[str, CoverageSummary]
    totals: MetricBucket
    quiz_accuracy: RatioValue
    tickets_closed_distinct: int
    open_ticket_backlog: int
    ticket_median_close_seconds: int | None
    series: tuple[MetricBucket, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "range_key": self.range_key,
            "bucket_granularity": self.bucket_granularity,
            "period_start": format_rfc3339_utc(self.period_start),
            "period_end": format_rfc3339_utc(self.period_end),
            "generated_at": format_rfc3339_utc(self.generated_at),
            "moderation_cases": self.totals.moderation_cases,
            "tickets_opened": self.totals.tickets_opened,
            "tickets_closed": self.totals.tickets_closed,
            "tickets_reopened": self.totals.tickets_reopened,
            "tickets_closed_distinct": self.tickets_closed_distinct,
            "open_ticket_backlog": self.open_ticket_backlog,
            "ticket_median_close_seconds": self.ticket_median_close_seconds,
            "quiz_answers": self.totals.quiz_answers,
            "quiz_correct": self.totals.quiz_correct,
            "quiz_accuracy": self.quiz_accuracy.rate,
            "anonymous_questions": self.totals.anonymous_questions,
            "anonymous_messages": self.totals.anonymous_messages,
            "reputation_events": self.totals.reputation_events,
            "human_messages": self.totals.human_messages,
            "voice_member_minutes": self.totals.voice_member_minutes,
            "coverage": {key: summary.to_dict() for key, summary in self.coverage.items()},
            "series": [bucket.to_dict() for bucket in self.series],
        }


@dataclass(frozen=True, slots=True)
class AnalyticsDashboardV2:
    """Multi-range analytics dashboard payload backing Control export v2."""

    ranges: dict[RangeKey, RangeReport]
    generated_at: datetime
    default_range: RangeKey = "7d"

    def to_snapshot(self) -> dict[str, Any]:
        default_report = self.ranges[self.default_range]
        return {
            "schema_version": 2,
            "generated_at": format_rfc3339_utc(self.generated_at),
            "default_range": self.default_range,
            "period_start": format_rfc3339_utc(default_report.period_start),
            "period_end": format_rfc3339_utc(default_report.period_end),
            "moderation_cases": default_report.totals.moderation_cases,
            "tickets_opened": default_report.totals.tickets_opened,
            "tickets_closed": default_report.totals.tickets_closed,
            "quiz_answers": default_report.totals.quiz_answers,
            "quiz_accuracy": default_report.quiz_accuracy.rate,
            "anonymous_questions": default_report.totals.anonymous_questions,
            "reputation_events": default_report.totals.reputation_events,
            "coverage": {
                key: summary.to_dict() for key, summary in default_report.coverage.items()
            },
            "ranges": {key: self.ranges[key].to_dict() for key in RANGE_KEYS},
        }


def _select_all_granularity(span: timedelta) -> tuple[BucketGranularity, timedelta]:
    if span <= timedelta(hours=24):
        return ("hour", timedelta(hours=1))
    if span <= timedelta(hours=72):
        return ("6hour", timedelta(hours=6))
    if span <= timedelta(days=12):
        return ("day", timedelta(days=1))
    return ("week", timedelta(days=7))


def plan_buckets(
    range_key: RangeKey,
    now: datetime,
    earliest: datetime | None = None,
) -> tuple[BucketGranularity, list[tuple[datetime, datetime]]]:
    """Plan contiguous half-open UTC intervals [start, end) ending at normalized `now`."""
    current = ensure_utc(now)

    fixed = _FIXED_RANGE_SPECS.get(range_key)
    if fixed is not None:
        granularity, bucket_count, step = fixed
        start = current - step * bucket_count
        slices = [(start + step * idx, start + step * (idx + 1)) for idx in range(bucket_count)]
        return (granularity, slices)

    if range_key != "all":
        raise ValueError(f"Unsupported range key: {range_key!r}")

    if earliest is None:
        return ("day", [(current - timedelta(days=1), current)])

    earliest_utc = ensure_utc(earliest)
    if earliest_utc >= current:
        return ("day", [(current - timedelta(days=1), current)])

    span = current - earliest_utc
    granularity, unit = _select_all_granularity(span)
    total_us = span // _ONE_MICROSECOND
    unit_us = unit // _ONE_MICROSECOND
    raw_count = (total_us + unit_us - 1) // unit_us
    bucket_count = min(_MAX_ALL_BUCKETS, max(1, raw_count))

    boundaries = [
        earliest_utc + timedelta(microseconds=(total_us * idx) // bucket_count)
        for idx in range(bucket_count + 1)
    ]
    slices = [(boundaries[idx], boundaries[idx + 1]) for idx in range(bucket_count)]
    return (granularity, slices)
