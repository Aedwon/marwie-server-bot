from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.helpers import ensure_guild
from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc
from marwie_bot.features.analytics.models import CoverageSummary
from marwie_bot.features.analytics.telemetry_models import (
    GuildActivityDaily,
    GuildActivityHourly,
    TelemetryCoverage,
)

_VALID_COVERAGE_STATUSES: frozenset[str] = frozenset(
    {"healthy", "degraded_drops", "downtime_gap", "disabled"}
)
_UPSERT_CHUNK_SIZE = 150
_COVERAGE_DETAIL_MAX_LEN = 200
_COMPLETE_COVERAGE_EPSILON_SECONDS = 1e-3
_MAX_HOURS_PER_DAY = 24


def truncate_to_utc_hour(value: datetime) -> datetime:
    """Normalize a datetime to UTC and truncate down to the start of its UTC hour."""
    return ensure_utc(value).replace(minute=0, second=0, microsecond=0)


def truncate_to_utc_day(value: datetime) -> datetime:
    """Normalize a datetime to UTC and truncate down to UTC midnight."""
    return ensure_utc(value).replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class HourlyActivityDelta:
    """Incremental passive message and voice counts for one guild and UTC hour bucket."""

    guild_id: int
    bucket_start: datetime
    human_messages: int = 0
    voice_member_minutes: int = 0


@dataclass(frozen=True, slots=True)
class HourlyActivityRow:
    """Persisted hourly passive activity bucket for a guild."""

    guild_id: int
    bucket_start: datetime
    human_messages: int
    voice_member_minutes: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DailyActivityRow:
    """Persisted daily rolled-up passive activity bucket for a guild."""

    guild_id: int
    bucket_day: datetime
    human_messages: int
    voice_member_minutes: int
    hours_covered: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CoverageWindowRow:
    """Persisted telemetry coverage or degradation span for one guild and metric family."""

    id: int
    guild_id: int
    metric_family: str
    window_start: datetime
    window_end: datetime
    status: str
    dropped_events: int
    detail: str | None


def _coerce_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str):
        return ensure_utc(datetime.fromisoformat(value.strip()))
    raise TypeError(f"Unsupported timestamp value from telemetry query: {type(value)!r}")


def _merge_intervals(
    intervals: Sequence[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda span: (span[0], span[1]))
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _subtract_intervals(
    base: Sequence[tuple[datetime, datetime]],
    cutouts: Sequence[tuple[datetime, datetime]],
) -> float:
    covered_seconds = 0.0
    for span_start, span_end in base:
        cursor = span_start
        for cut_start, cut_end in cutouts:
            if cut_end <= cursor:
                continue
            if cut_start >= span_end:
                break
            if cut_start > cursor:
                covered_seconds += (cut_start - cursor).total_seconds()
            cursor = max(cursor, cut_end)
            if cursor >= span_end:
                break
        if cursor < span_end:
            covered_seconds += (span_end - cursor).total_seconds()
    return covered_seconds


def _build_partial_coverage_note(
    *,
    covered_ratio: float,
    gap_count: int,
    dropped_events: int,
    has_degraded: bool,
    missing_time: bool,
) -> str:
    parts: list[str] = []
    if missing_time:
        parts.append(f"{covered_ratio:.0%} passive telemetry coverage")
    if gap_count > 0:
        suffix = "gap" if gap_count == 1 else "gaps"
        parts.append(f"{gap_count} downtime {suffix}")
    if dropped_events > 0:
        suffix = "event" if dropped_events == 1 else "events"
        parts.append(f"{dropped_events} dropped {suffix}")
    elif has_degraded:
        parts.append("degraded telemetry drops recorded")
    return "; ".join(parts) if parts else "Partial passive telemetry coverage"


def summarize_coverage(
    windows: Sequence[CoverageWindowRow],
    *,
    period_start: datetime,
    period_end: datetime,
    passive_enabled: bool,
) -> CoverageSummary:
    """Compute honest positive coverage status for a reporting window from coverage spans."""
    start_utc = ensure_utc(period_start)
    end_utc = ensure_utc(period_end)

    if not passive_enabled:
        return CoverageSummary(
            status="unavailable",
            covered_ratio=0.0,
            gap_count=0,
            dropped_events=0,
            note="Passive telemetry disabled",
        )
    if end_utc <= start_utc:
        return CoverageSummary(
            status="unavailable",
            covered_ratio=0.0,
            gap_count=0,
            dropped_events=0,
            note="Empty reporting window",
        )

    healthy_intervals: list[tuple[datetime, datetime]] = []
    gap_intervals: list[tuple[datetime, datetime]] = []
    dropped_events = 0
    has_degraded = False

    for window in windows:
        raw_start = ensure_utc(window.window_start)
        raw_end = ensure_utc(window.window_end)
        clipped_start = max(raw_start, start_utc)
        clipped_end = min(raw_end, end_utc)

        is_point_in_window = raw_start == raw_end and start_utc <= raw_start < end_utc
        if clipped_end <= clipped_start and not is_point_in_window:
            continue

        if window.status == "healthy" and clipped_end > clipped_start:
            healthy_intervals.append((clipped_start, clipped_end))
        elif window.status == "downtime_gap" and clipped_end > clipped_start:
            gap_intervals.append((clipped_start, clipped_end))
        elif window.status == "degraded_drops":
            has_degraded = True
            dropped_events += max(0, window.dropped_events)

    if not healthy_intervals and not gap_intervals and dropped_events == 0 and not has_degraded:
        return CoverageSummary(
            status="unavailable",
            covered_ratio=0.0,
            gap_count=0,
            dropped_events=0,
            note="No passive telemetry coverage in this window",
        )

    merged_healthy = _merge_intervals(healthy_intervals)
    merged_gaps = _merge_intervals(gap_intervals)
    gap_count = len(merged_gaps)
    covered_seconds = _subtract_intervals(merged_healthy, merged_gaps)
    total_seconds = (end_utc - start_utc).total_seconds()
    covered_ratio = min(1.0, max(0.0, covered_seconds / total_seconds))
    missing_time = (total_seconds - covered_seconds) > _COMPLETE_COVERAGE_EPSILON_SECONDS

    if gap_count == 0 and dropped_events == 0 and not has_degraded and not missing_time:
        return CoverageSummary(
            status="complete",
            covered_ratio=1.0,
            gap_count=0,
            dropped_events=0,
            note=None,
        )

    return CoverageSummary(
        status="partial",
        covered_ratio=covered_ratio,
        gap_count=gap_count,
        dropped_events=dropped_events,
        note=_build_partial_coverage_note(
            covered_ratio=covered_ratio,
            gap_count=gap_count,
            dropped_events=dropped_events,
            has_degraded=has_degraded,
            missing_time=missing_time,
        ),
    )


def _dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name if bind is not None else ""


def _build_upsert_statement(
    dialect_name: str,
    model: type[GuildActivityHourly] | type[GuildActivityDaily],
    batch: Sequence[dict[str, Any]],
    index_elements: Sequence[Any],
    build_set: Callable[[Any], Mapping[str, Any]],
) -> sa.Executable:
    if dialect_name == "sqlite":
        sqlite_stmt = sqlite_insert(model).values(batch)
        return sqlite_stmt.on_conflict_do_update(
            index_elements=index_elements,
            set_=build_set(sqlite_stmt.excluded),
        )
    if dialect_name == "postgresql":
        pg_stmt = postgresql_insert(model).values(batch)
        return pg_stmt.on_conflict_do_update(
            index_elements=index_elements,
            set_=build_set(pg_stmt.excluded),
        )
    raise ValueError(f"Unsupported database dialect for telemetry upsert: {dialect_name!r}")


def _monotonic_updated_at(column: Any, excluded_column: Any) -> sa.ColumnElement[datetime]:
    return sa.case(
        (column > excluded_column, column),
        else_=excluded_column,
    )


class SQLAlchemyTelemetryRepository:
    """Atomic dialect-portable persistence for passive guild telemetry and coverage."""

    def __init__(self, database: Database) -> None:
        self.database = database

    @asynccontextmanager
    async def _write_session(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session
            return
        async with self.database.unit_of_work() as active_session:
            yield active_session

    @asynccontextmanager
    async def _read_session(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session
            return
        async with self.database.read_session() as active_session:
            yield active_session

    async def flush_hourly_deltas(
        self,
        deltas: Sequence[HourlyActivityDelta],
        *,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> int:
        """Coalesce and atomically upsert hourly message and voice deltas."""
        coalesced: dict[tuple[int, datetime], tuple[int, int]] = {}
        for delta in deltas:
            if delta.human_messages < 0 or delta.voice_member_minutes < 0:
                raise ValueError("Hourly telemetry deltas must be non-negative")
            if delta.human_messages == 0 and delta.voice_member_minutes == 0:
                continue
            bucket = truncate_to_utc_hour(delta.bucket_start)
            key = (delta.guild_id, bucket)
            prev_msgs, prev_voice = coalesced.get(key, (0, 0))
            coalesced[key] = (
                prev_msgs + delta.human_messages,
                prev_voice + delta.voice_member_minutes,
            )

        if not coalesced:
            return 0

        now_utc = ensure_utc(now)
        guild_ids = sorted({guild_id for guild_id, _ in coalesced})
        rows = [
            {
                "guild_id": guild_id,
                "bucket_start": bucket_start,
                "human_messages": human_messages,
                "voice_member_minutes": voice_member_minutes,
                "updated_at": now_utc,
            }
            for (guild_id, bucket_start), (human_messages, voice_member_minutes) in sorted(
                coalesced.items(), key=lambda item: item[0]
            )
        ]

        async with self._write_session(session) as active_session:
            for guild_id in guild_ids:
                await ensure_guild(active_session, guild_id)

            dialect = _dialect_name(active_session)
            for idx in range(0, len(rows), _UPSERT_CHUNK_SIZE):
                batch = rows[idx : idx + _UPSERT_CHUNK_SIZE]
                stmt = _build_upsert_statement(
                    dialect,
                    GuildActivityHourly,
                    batch,
                    [GuildActivityHourly.guild_id, GuildActivityHourly.bucket_start],
                    lambda excluded: {
                        "human_messages": (
                            GuildActivityHourly.human_messages + excluded.human_messages
                        ),
                        "voice_member_minutes": (
                            GuildActivityHourly.voice_member_minutes + excluded.voice_member_minutes
                        ),
                        "updated_at": _monotonic_updated_at(
                            GuildActivityHourly.updated_at, excluded.updated_at
                        ),
                    },
                )
                await active_session.execute(stmt)

        return len(rows)

    async def extend_healthy_coverage(
        self,
        guild_id: int,
        metric_family: str,
        window_start: datetime,
        window_end: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Record or coalesce contiguous positive healthy coverage for a guild."""
        start_utc = ensure_utc(window_start)
        end_utc = ensure_utc(window_end)
        if end_utc <= start_utc:
            return

        async with self._write_session(session) as active_session:
            await ensure_guild(active_session, guild_id)
            latest = (
                await active_session.execute(
                    select(TelemetryCoverage)
                    .where(
                        TelemetryCoverage.guild_id == guild_id,
                        TelemetryCoverage.metric_family == metric_family,
                    )
                    .order_by(TelemetryCoverage.window_end.desc(), TelemetryCoverage.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

            if (
                latest is not None
                and latest.status == "healthy"
                and ensure_utc(latest.window_end) >= start_utc
                and ensure_utc(latest.window_start) <= end_utc
            ):
                latest.window_start = min(ensure_utc(latest.window_start), start_utc)
                latest.window_end = max(ensure_utc(latest.window_end), end_utc)
            else:
                active_session.add(
                    TelemetryCoverage(
                        guild_id=guild_id,
                        metric_family=metric_family,
                        window_start=start_utc,
                        window_end=end_utc,
                        status="healthy",
                        dropped_events=0,
                        detail=None,
                    )
                )
            await active_session.flush()

    async def record_coverage(
        self,
        guild_id: int,
        metric_family: str,
        window_start: datetime,
        window_end: datetime,
        status: str,
        *,
        dropped_events: int = 0,
        detail: str | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """Insert a validated telemetry coverage or degradation record."""
        if status not in _VALID_COVERAGE_STATUSES:
            raise ValueError(f"Unsupported coverage status: {status!r}")
        if dropped_events < 0:
            raise ValueError("dropped_events must be non-negative")
        start_utc = ensure_utc(window_start)
        end_utc = ensure_utc(window_end)
        if end_utc < start_utc:
            raise ValueError("window_end must be greater than or equal to window_start")

        truncated_detail = detail[:_COVERAGE_DETAIL_MAX_LEN] if detail is not None else None

        async with self._write_session(session) as active_session:
            await ensure_guild(active_session, guild_id)
            active_session.add(
                TelemetryCoverage(
                    guild_id=guild_id,
                    metric_family=metric_family,
                    window_start=start_utc,
                    window_end=end_utc,
                    status=status,
                    dropped_events=dropped_events,
                    detail=truncated_detail,
                )
            )
            await active_session.flush()

    async def rollup_and_prune(
        self,
        now: datetime,
        *,
        hourly_retention_days: int = 90,
        daily_retention_days: int = 365,
        session: AsyncSession | None = None,
    ) -> tuple[int, int]:
        """Atomically roll up complete UTC days past hourly retention and prune expired rows."""
        if hourly_retention_days < 0 or daily_retention_days < 0:
            raise ValueError("Retention days must be non-negative")

        now_utc = ensure_utc(now)
        today_midnight = truncate_to_utc_day(now_utc)
        cutoff_midnight_utc = today_midnight - timedelta(days=hourly_retention_days)
        daily_cutoff_midnight_utc = today_midnight - timedelta(days=daily_retention_days)

        async with self._write_session(session) as active_session:
            hourly_rows = (
                await active_session.execute(
                    select(
                        GuildActivityHourly.guild_id,
                        GuildActivityHourly.bucket_start,
                        GuildActivityHourly.human_messages,
                        GuildActivityHourly.voice_member_minutes,
                    ).where(GuildActivityHourly.bucket_start < cutoff_midnight_utc)
                )
            ).all()

            rolled_up_hourly_rows = len(hourly_rows)
            if rolled_up_hourly_rows > 0:
                daily_aggregates: dict[tuple[int, datetime], list[int]] = {}
                for guild_id, raw_bucket_start, human_messages, voice_minutes in hourly_rows:
                    bucket_day = truncate_to_utc_day(ensure_utc(raw_bucket_start))
                    key = (int(guild_id), bucket_day)
                    counts = daily_aggregates.get(key)
                    if counts is None:
                        daily_aggregates[key] = [int(human_messages), int(voice_minutes), 1]
                    else:
                        counts[0] += int(human_messages)
                        counts[1] += int(voice_minutes)
                        counts[2] = min(_MAX_HOURS_PER_DAY, counts[2] + 1)

                daily_payload = [
                    {
                        "guild_id": guild_id,
                        "bucket_day": bucket_day,
                        "human_messages": counts[0],
                        "voice_member_minutes": counts[1],
                        "hours_covered": counts[2],
                        "updated_at": now_utc,
                    }
                    for (guild_id, bucket_day), counts in sorted(
                        daily_aggregates.items(), key=lambda item: item[0]
                    )
                ]

                dialect = _dialect_name(active_session)
                for idx in range(0, len(daily_payload), _UPSERT_CHUNK_SIZE):
                    batch = daily_payload[idx : idx + _UPSERT_CHUNK_SIZE]
                    stmt = _build_upsert_statement(
                        dialect,
                        GuildActivityDaily,
                        batch,
                        [GuildActivityDaily.guild_id, GuildActivityDaily.bucket_day],
                        lambda excluded: {
                            "human_messages": (
                                GuildActivityDaily.human_messages + excluded.human_messages
                            ),
                            "voice_member_minutes": (
                                GuildActivityDaily.voice_member_minutes
                                + excluded.voice_member_minutes
                            ),
                            "hours_covered": sa.case(
                                (
                                    GuildActivityDaily.hours_covered + excluded.hours_covered
                                    > _MAX_HOURS_PER_DAY,
                                    _MAX_HOURS_PER_DAY,
                                ),
                                else_=GuildActivityDaily.hours_covered + excluded.hours_covered,
                            ),
                            "updated_at": _monotonic_updated_at(
                                GuildActivityDaily.updated_at, excluded.updated_at
                            ),
                        },
                    )
                    await active_session.execute(stmt)

                await active_session.execute(
                    sa.delete(GuildActivityHourly).where(
                        GuildActivityHourly.bucket_start < cutoff_midnight_utc
                    )
                )

            delete_daily_result = await active_session.execute(
                sa.delete(GuildActivityDaily).where(
                    GuildActivityDaily.bucket_day < daily_cutoff_midnight_utc
                )
            )
            pruned_daily_rows = int(cast(CursorResult[Any], delete_daily_result).rowcount or 0)

            await active_session.execute(
                sa.delete(TelemetryCoverage).where(
                    sa.or_(
                        TelemetryCoverage.window_end < daily_cutoff_midnight_utc,
                        sa.and_(
                            TelemetryCoverage.window_end == daily_cutoff_midnight_utc,
                            TelemetryCoverage.window_start < daily_cutoff_midnight_utc,
                        ),
                    )
                )
            )
            await active_session.execute(
                sa.update(TelemetryCoverage)
                .where(
                    TelemetryCoverage.window_start < daily_cutoff_midnight_utc,
                    TelemetryCoverage.window_end > daily_cutoff_midnight_utc,
                )
                .values(window_start=daily_cutoff_midnight_utc)
            )

        return (rolled_up_hourly_rows, pruned_daily_rows)

    async def hourly_series(
        self,
        guild_id: int,
        start: datetime,
        end: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> list[HourlyActivityRow]:
        """Return hourly activity rows within half-open [start, end) ordered ascending."""
        start_utc = ensure_utc(start)
        end_utc = ensure_utc(end)
        if end_utc <= start_utc:
            return []

        async with self._read_session(session) as active_session:
            rows = (
                (
                    await active_session.execute(
                        select(GuildActivityHourly)
                        .where(
                            GuildActivityHourly.guild_id == guild_id,
                            GuildActivityHourly.bucket_start >= start_utc,
                            GuildActivityHourly.bucket_start < end_utc,
                        )
                        .order_by(GuildActivityHourly.bucket_start.asc())
                    )
                )
                .scalars()
                .all()
            )
        return [
            HourlyActivityRow(
                guild_id=row.guild_id,
                bucket_start=ensure_utc(row.bucket_start),
                human_messages=row.human_messages,
                voice_member_minutes=row.voice_member_minutes,
                updated_at=ensure_utc(row.updated_at),
            )
            for row in rows
        ]

    async def daily_series(
        self,
        guild_id: int,
        start: datetime,
        end: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> list[DailyActivityRow]:
        """Return daily rolled-up activity rows within half-open [start, end) ordered ascending."""
        start_utc = ensure_utc(start)
        end_utc = ensure_utc(end)
        if end_utc <= start_utc:
            return []

        async with self._read_session(session) as active_session:
            rows = (
                (
                    await active_session.execute(
                        select(GuildActivityDaily)
                        .where(
                            GuildActivityDaily.guild_id == guild_id,
                            GuildActivityDaily.bucket_day >= start_utc,
                            GuildActivityDaily.bucket_day < end_utc,
                        )
                        .order_by(GuildActivityDaily.bucket_day.asc())
                    )
                )
                .scalars()
                .all()
            )
        return [
            DailyActivityRow(
                guild_id=row.guild_id,
                bucket_day=ensure_utc(row.bucket_day),
                human_messages=row.human_messages,
                voice_member_minutes=row.voice_member_minutes,
                hours_covered=row.hours_covered,
                updated_at=ensure_utc(row.updated_at),
            )
            for row in rows
        ]

    async def coverage_windows(
        self,
        guild_id: int,
        metric_family: str,
        start: datetime,
        end: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> list[CoverageWindowRow]:
        """Return coverage spans overlapping [start, end) ordered by window_start, id."""
        start_utc = ensure_utc(start)
        end_utc = ensure_utc(end)
        if end_utc <= start_utc:
            return []

        async with self._read_session(session) as active_session:
            rows = (
                (
                    await active_session.execute(
                        select(TelemetryCoverage)
                        .where(
                            TelemetryCoverage.guild_id == guild_id,
                            TelemetryCoverage.metric_family == metric_family,
                            sa.or_(
                                TelemetryCoverage.window_end > start_utc,
                                sa.and_(
                                    TelemetryCoverage.window_start == TelemetryCoverage.window_end,
                                    TelemetryCoverage.window_end >= start_utc,
                                ),
                            ),
                            TelemetryCoverage.window_start < end_utc,
                        )
                        .order_by(
                            TelemetryCoverage.window_start.asc(),
                            TelemetryCoverage.id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
        return [
            CoverageWindowRow(
                id=row.id,
                guild_id=row.guild_id,
                metric_family=row.metric_family,
                window_start=ensure_utc(row.window_start),
                window_end=ensure_utc(row.window_end),
                status=row.status,
                dropped_events=row.dropped_events,
                detail=row.detail,
            )
            for row in rows
        ]

    async def earliest_activity_at(
        self,
        guild_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> datetime | None:
        """Return the earliest UTC timestamp across hourly, daily, and healthy coverage data."""
        statements = (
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
        candidates: list[datetime] = []
        async with self._read_session(session) as active_session:
            for statement in statements:
                raw = (await active_session.execute(statement)).scalar_one_or_none()
                ts = _coerce_utc(raw)
                if ts is not None:
                    candidates.append(ts)
        return min(candidates) if candidates else None
