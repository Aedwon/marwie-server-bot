from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.job_state import JobStateRepository
from marwie_bot.db.types import ensure_utc, utc_now
from marwie_bot.features.analytics.telemetry_repository import (
    HourlyActivityDelta,
    truncate_to_utc_hour,
)

logger = logging.getLogger(__name__)

TELEMETRY_HEARTBEAT_JOB_KEY = "telemetry.heartbeat"
TELEMETRY_ROLLUP_JOB_KEY = "telemetry.daily_rollup"
PASSIVE_METRIC_FAMILIES: tuple[str, str] = ("messages", "voice")

_WARNING_COOLDOWN_SECONDS = 60.0
_CARRY_EPSILON_SECONDS = 1e-9
_DB_ERRORS = (SQLAlchemyError, sqlite3.Error, OSError, TimeoutError)


class TelemetryWriteRepository(Protocol):
    """Persistence contract needed by ``TelemetryCollector``."""

    async def flush_hourly_deltas(
        self,
        deltas: Sequence[HourlyActivityDelta],
        *,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> int: ...

    async def extend_healthy_coverage(
        self,
        guild_id: int,
        metric_family: str,
        window_start: datetime,
        window_end: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> None: ...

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
    ) -> None: ...


@dataclass(slots=True)
class _VoicePresence:
    channel_id: int
    last_accounted_at: datetime
    carry_seconds: float = 0.0


@dataclass(slots=True)
class _PendingDegradedDrop:
    window_start: datetime
    window_end: datetime
    dropped_events: int
    detail: str


class TelemetryCollector:
    """Single bounded in-memory aggregator for passive message counts and voice minutes."""

    def __init__(
        self,
        repository: TelemetryWriteRepository,
        job_state: JobStateRepository,
        *,
        clock: Callable[[], datetime] = utc_now,
        max_pending_keys: int = 4096,
        max_flush_retries: int = 4,
    ) -> None:
        if max_pending_keys < 1:
            raise ValueError("max_pending_keys must be at least 1")
        if max_flush_retries < 0:
            raise ValueError("max_flush_retries must be non-negative")

        self._repository = repository
        self._job_state = job_state
        self._clock = clock
        self._max_pending_keys = max_pending_keys
        self._max_flush_retries = max_flush_retries

        self._pending_deltas: dict[tuple[int, datetime], tuple[int, int]] = {}
        self._voice_sessions: dict[tuple[int, int], _VoicePresence] = {}
        self._disconnected_at: datetime | None = None
        self._disconnect_epoch: int = 0
        self._last_healthy_at: dict[int, datetime] = {}
        self._pending_degraded_drops: dict[tuple[int, str], _PendingDegradedDrop] = {}
        self._consecutive_failures = 0
        self._last_warning_mono: dict[str, float] = {}

    def _warn_rate_limited(self, key: str, message: str, *args: object) -> None:
        now_mono = time.monotonic()
        last = self._last_warning_mono.get(key)
        if last is not None and (now_mono - last) < _WARNING_COOLDOWN_SECONDS:
            return
        self._last_warning_mono[key] = now_mono
        logger.warning(message, *args)

    def _record_pending_drop(
        self,
        guild_id: int,
        metric_family: str,
        window_start: datetime,
        window_end: datetime,
        dropped_events: int,
        detail: str,
    ) -> None:
        if dropped_events <= 0:
            return
        start_utc = ensure_utc(window_start)
        end_utc = max(start_utc, ensure_utc(window_end))
        key = (guild_id, metric_family)
        existing = self._pending_degraded_drops.get(key)
        if existing is None:
            self._pending_degraded_drops[key] = _PendingDegradedDrop(
                window_start=start_utc,
                window_end=end_utc,
                dropped_events=dropped_events,
                detail=detail,
            )
            return
        existing.window_start = min(existing.window_start, start_utc)
        existing.window_end = max(existing.window_end, end_utc)
        existing.dropped_events += dropped_events
        existing.detail = detail

    def _add_delta(
        self,
        guild_id: int,
        bucket_start: datetime,
        *,
        human_messages: int = 0,
        voice_minutes: int = 0,
        at: datetime,
        drop_detail: str = "pending delta key cap reached",
    ) -> None:
        if human_messages <= 0 and voice_minutes <= 0:
            return
        bucket = truncate_to_utc_hour(bucket_start)
        key = (guild_id, bucket)
        existing = self._pending_deltas.get(key)
        if existing is not None:
            self._pending_deltas[key] = (
                existing[0] + human_messages,
                existing[1] + voice_minutes,
            )
            return
        if len(self._pending_deltas) < self._max_pending_keys:
            self._pending_deltas[key] = (human_messages, voice_minutes)
            return

        if human_messages > 0:
            self._record_pending_drop(
                guild_id,
                "messages",
                at,
                at,
                human_messages,
                drop_detail,
            )
        if voice_minutes > 0:
            self._record_pending_drop(
                guild_id,
                "voice",
                at,
                at,
                voice_minutes,
                drop_detail,
            )
        self._warn_rate_limited(
            "pending_cap",
            "Passive telemetry pending key cap (%s) reached; dropping new bucket guild_id=%s",
            self._max_pending_keys,
            guild_id,
        )

    def record_human_message(self, guild_id: int, at: datetime) -> None:
        """Record one eligible human message synchronously with zero awaits or DB calls."""
        at_utc = ensure_utc(at)
        self._add_delta(guild_id, at_utc, human_messages=1, at=at_utc)

    def _credit_voice_presence(
        self,
        guild_id: int,
        presence: _VoicePresence,
        end_at: datetime,
    ) -> None:
        end_utc = ensure_utc(end_at)
        cursor = presence.last_accounted_at
        if end_utc <= cursor:
            return

        while cursor < end_utc:
            bucket = truncate_to_utc_hour(cursor)
            next_hour = bucket + timedelta(hours=1)
            seg_end = min(end_utc, next_hour)
            seg_seconds = (seg_end - cursor).total_seconds()
            total_seconds = presence.carry_seconds + seg_seconds
            whole_minutes = int((total_seconds + _CARRY_EPSILON_SECONDS) // 60.0)
            presence.carry_seconds = max(0.0, total_seconds - (whole_minutes * 60.0))
            if whole_minutes > 0:
                self._add_delta(
                    guild_id,
                    bucket,
                    voice_minutes=whole_minutes,
                    at=seg_end,
                )
            cursor = seg_end

        presence.last_accounted_at = end_utc

    def on_voice_join(self, guild_id: int, user_id: int, channel_id: int, at: datetime) -> None:
        """Start or move a transient voice presence session without persisting user_id."""
        if self._disconnected_at is not None:
            return
        at_utc = ensure_utc(at)
        key = (guild_id, user_id)
        existing = self._voice_sessions.get(key)
        if existing is not None:
            self._credit_voice_presence(guild_id, existing, at_utc)
            existing.channel_id = channel_id
            existing.last_accounted_at = max(existing.last_accounted_at, at_utc)
            return
        self._voice_sessions[key] = _VoicePresence(
            channel_id=channel_id,
            last_accounted_at=at_utc,
            carry_seconds=0.0,
        )

    def on_voice_leave(self, guild_id: int, user_id: int, at: datetime) -> None:
        """Credit elapsed voice minutes and close the transient voice presence session."""
        at_utc = ensure_utc(at)
        existing = self._voice_sessions.pop((guild_id, user_id), None)
        if existing is not None:
            self._credit_voice_presence(guild_id, existing, at_utc)

    def voice_session_guild_ids(self) -> set[int]:
        """Return the guilds with transient voice sessions."""
        return {guild_id for guild_id, _user_id in self._voice_sessions}

    def drop_guild_voice_sessions(
        self, guild_id: int, at: datetime, *, credit: bool = True
    ) -> None:
        """Remove a guild's sessions, optionally crediting time through the cutoff."""
        for key, presence in list(self._voice_sessions.items()):
            if key[0] == guild_id:
                del self._voice_sessions[key]
                if credit and self._disconnected_at is None:
                    self._credit_voice_presence(guild_id, presence, at)

    def prune_voice_sessions(
        self, guild_id: int, is_channel_eligible: Callable[[int], bool], at: datetime
    ) -> None:
        """Credit and remove sessions whose channel no longer qualifies."""
        for (session_guild_id, user_id), presence in list(self._voice_sessions.items()):
            if session_guild_id == guild_id and not is_channel_eligible(presence.channel_id):
                self.on_voice_leave(guild_id, user_id, at)

    @property
    def is_disconnected(self) -> bool:
        return self._disconnected_at is not None

    @property
    def disconnect_epoch(self) -> int:
        return self._disconnect_epoch

    def on_disconnect(self, at: datetime) -> None:
        """Credit live sessions through disconnect, then freeze collection coverage."""
        at_utc = ensure_utc(at)
        self._disconnect_epoch += 1
        if self._disconnected_at is None:
            for (guild_id, _user_id), presence in self._voice_sessions.items():
                self._credit_voice_presence(guild_id, presence, at_utc)
            self._disconnected_at = at_utc
        else:
            self._disconnected_at = min(self._disconnected_at, at_utc)
        self._voice_sessions.clear()
        self._last_healthy_at.clear()

    def seed_voice_occupancy(
        self,
        guild_id: int,
        active_members: Sequence[tuple[int, int]],
        at: datetime,
    ) -> None:
        """Seed transient voice occupancy for ``guild_id`` starting at ``at``."""
        if self._disconnected_at is not None:
            return
        at_utc = ensure_utc(at)
        stale_keys = [key for key in self._voice_sessions if key[0] == guild_id]
        for key in stale_keys:
            del self._voice_sessions[key]
        for user_id, channel_id in active_members:
            self._voice_sessions[(guild_id, user_id)] = _VoicePresence(
                channel_id=channel_id,
                last_accounted_at=at_utc,
                carry_seconds=0.0,
            )

    async def _run_in_write_session[T](
        self,
        operation: Callable[[AsyncSession | None], Awaitable[T]],
    ) -> T:
        database = getattr(self._repository, "database", None)
        if database is not None:
            async with database.unit_of_work() as session:
                return await operation(session)
        return await operation(None)

    async def _persist_degraded_drops(
        self,
        drops: Sequence[tuple[int, str, _PendingDegradedDrop]],
        *,
        session: AsyncSession | None,
    ) -> None:
        for guild_id, family, drop in drops:
            if session is not None:
                await self._repository.record_coverage(
                    guild_id,
                    family,
                    drop.window_start,
                    drop.window_end,
                    "degraded_drops",
                    dropped_events=drop.dropped_events,
                    detail=drop.detail,
                    session=session,
                )
            else:
                await self._repository.record_coverage(
                    guild_id,
                    family,
                    drop.window_start,
                    drop.window_end,
                    "degraded_drops",
                    dropped_events=drop.dropped_events,
                    detail=drop.detail,
                )

    async def reconcile_startup(
        self,
        guild_ids: Sequence[int],
        now: datetime,
        *,
        gap_threshold_seconds: int = 120,
        expected_disconnect_epoch: int | None = None,
    ) -> bool:
        """Record downtime gaps and return whether recovery completed without a disconnect."""
        start_epoch = (
            self._disconnect_epoch
            if expected_disconnect_epoch is None
            else expected_disconnect_epoch
        )
        if self._disconnect_epoch != start_epoch:
            return False
        now_utc = ensure_utc(now)
        prior_disconnect = self._disconnected_at
        unique_guilds = list(dict.fromkeys(guild_ids))

        async def _apply(session: AsyncSession | None) -> None:
            for guild_id in unique_guilds:
                state = (
                    await self._job_state.get(
                        guild_id, TELEMETRY_HEARTBEAT_JOB_KEY, session=session
                    )
                    if session is not None
                    else await self._job_state.get(guild_id, TELEMETRY_HEARTBEAT_JOB_KEY)
                )
                gap_start = prior_disconnect
                if state is not None and state.last_success_at is not None:
                    last_success = ensure_utc(state.last_success_at)
                    gap_start = min(gap_start, last_success) if gap_start else last_success
                if gap_start is not None:
                    gap_seconds = (now_utc - gap_start).total_seconds()
                    if gap_seconds > gap_threshold_seconds:
                        detail = f"Bot offline or telemetry paused for {int(gap_seconds)}s before startup"
                        for family in PASSIVE_METRIC_FAMILIES:
                            if session is not None:
                                await self._repository.record_coverage(
                                    guild_id,
                                    family,
                                    gap_start,
                                    now_utc,
                                    "downtime_gap",
                                    detail=detail,
                                    session=session,
                                )
                            else:
                                await self._repository.record_coverage(
                                    guild_id,
                                    family,
                                    gap_start,
                                    now_utc,
                                    "downtime_gap",
                                    detail=detail,
                                )

                if session is not None:
                    await self._job_state.upsert(
                        guild_id,
                        TELEMETRY_HEARTBEAT_JOB_KEY,
                        last_run_at=now_utc,
                        last_success_at=now_utc,
                        status="ok",
                        last_error=None,
                        updated_at=now_utc,
                        session=session,
                    )
                else:
                    await self._job_state.upsert(
                        guild_id,
                        TELEMETRY_HEARTBEAT_JOB_KEY,
                        last_run_at=now_utc,
                        last_success_at=now_utc,
                        status="ok",
                        last_error=None,
                        updated_at=now_utc,
                    )

        if unique_guilds:
            await self._run_in_write_session(_apply)
        if self._disconnect_epoch != start_epoch:
            return False

        self._disconnected_at = None
        for guild_id in unique_guilds:
            self._last_healthy_at[guild_id] = now_utc
        return True

    def _remerge_snapshot(
        self,
        deltas_snapshot: dict[tuple[int, datetime], tuple[int, int]],
        drops_snapshot: dict[tuple[int, str], _PendingDegradedDrop],
        *,
        now_utc: datetime,
    ) -> None:
        for (guild_id, bucket_start), (msgs, voice) in deltas_snapshot.items():
            self._add_delta(
                guild_id,
                bucket_start,
                human_messages=msgs,
                voice_minutes=voice,
                at=now_utc,
            )
        for (guild_id, family), drop in drops_snapshot.items():
            self._record_pending_drop(
                guild_id,
                family,
                drop.window_start,
                drop.window_end,
                drop.dropped_events,
                drop.detail,
            )

    def _collect_dropped_batch(
        self,
        deltas_snapshot: dict[tuple[int, datetime], tuple[int, int]],
        drops_snapshot: dict[tuple[int, str], _PendingDegradedDrop],
        *,
        now_utc: datetime,
    ) -> list[tuple[int, str, _PendingDegradedDrop]]:
        combined: dict[tuple[int, str], _PendingDegradedDrop] = {}

        def _merge(
            guild_id: int,
            family: str,
            start: datetime,
            end: datetime,
            count: int,
            detail: str,
        ) -> None:
            if count <= 0:
                return
            key = (guild_id, family)
            existing = combined.get(key)
            if existing is None:
                combined[key] = _PendingDegradedDrop(
                    window_start=start,
                    window_end=end,
                    dropped_events=count,
                    detail=detail,
                )
            else:
                existing.window_start = min(existing.window_start, start)
                existing.window_end = max(existing.window_end, end)
                existing.dropped_events += count
                existing.detail = detail

        for (guild_id, family), drop in drops_snapshot.items():
            _merge(
                guild_id,
                family,
                drop.window_start,
                drop.window_end,
                drop.dropped_events,
                drop.detail,
            )

        retry_detail = f"Telemetry flush failed after {self._max_flush_retries} retries"
        for (guild_id, bucket_start), (msgs, voice) in deltas_snapshot.items():
            baseline = self._last_healthy_at.get(guild_id, bucket_start)
            drop_start = min(baseline, bucket_start, now_utc)
            if msgs > 0:
                _merge(guild_id, "messages", drop_start, now_utc, msgs, retry_detail)
            if voice > 0:
                _merge(guild_id, "voice", drop_start, now_utc, voice, retry_detail)

        return sorted(
            ((guild_id, family, drop) for (guild_id, family), drop in combined.items()),
            key=lambda item: (item[0], item[1]),
        )

    async def flush_once(self, active_guild_ids: Sequence[int]) -> int:
        """Credit active voice minutes, flush pending deltas, and extend healthy coverage."""
        now_utc = ensure_utc(self._clock())
        unique_guilds = (
            list(dict.fromkeys(active_guild_ids)) if self._disconnected_at is None else []
        )
        active_set = set(unique_guilds)

        for key, presence in list(self._voice_sessions.items()):
            if key[0] in active_set:
                self._credit_voice_presence(key[0], presence, now_utc)
            else:
                del self._voice_sessions[key]

        # Snapshot and clear before awaiting DB so concurrent synchronous calls are preserved.
        deltas_snapshot = self._pending_deltas
        self._pending_deltas = {}
        drops_snapshot = self._pending_degraded_drops
        self._pending_degraded_drops = {}

        delta_rows = [
            HourlyActivityDelta(
                guild_id=guild_id,
                bucket_start=bucket_start,
                human_messages=human_messages,
                voice_member_minutes=voice_minutes,
            )
            for (guild_id, bucket_start), (human_messages, voice_minutes) in sorted(
                deltas_snapshot.items(), key=lambda item: item[0]
            )
            if human_messages > 0 or voice_minutes > 0
        ]
        drop_rows = sorted(
            ((guild_id, family, drop) for (guild_id, family), drop in drops_snapshot.items()),
            key=lambda item: (item[0], item[1]),
        )

        if not delta_rows and not drop_rows and not unique_guilds:
            self._consecutive_failures = 0
            self._last_healthy_at.clear()
            return 0

        async def _write_batch(session: AsyncSession | None) -> int:
            flushed = 0
            if delta_rows:
                if session is not None:
                    flushed = await self._repository.flush_hourly_deltas(
                        delta_rows, now=now_utc, session=session
                    )
                else:
                    flushed = await self._repository.flush_hourly_deltas(delta_rows, now=now_utc)

            if drop_rows:
                await self._persist_degraded_drops(drop_rows, session=session)

            for guild_id in unique_guilds:
                if self._disconnected_at is not None:
                    break
                prev_healthy = self._last_healthy_at.get(guild_id)
                if prev_healthy is not None and now_utc > prev_healthy:
                    for family in PASSIVE_METRIC_FAMILIES:
                        if self._disconnected_at is not None:
                            return flushed
                        if session is not None:
                            await self._repository.extend_healthy_coverage(
                                guild_id,
                                family,
                                prev_healthy,
                                now_utc,
                                session=session,
                            )
                        else:
                            await self._repository.extend_healthy_coverage(
                                guild_id,
                                family,
                                prev_healthy,
                                now_utc,
                            )

                if self._disconnected_at is not None:
                    return flushed
                if session is not None:
                    await self._job_state.upsert(
                        guild_id,
                        TELEMETRY_HEARTBEAT_JOB_KEY,
                        last_run_at=now_utc,
                        last_success_at=now_utc,
                        status="ok",
                        last_error=None,
                        updated_at=now_utc,
                        session=session,
                    )
                else:
                    await self._job_state.upsert(
                        guild_id,
                        TELEMETRY_HEARTBEAT_JOB_KEY,
                        last_run_at=now_utc,
                        last_success_at=now_utc,
                        status="ok",
                        last_error=None,
                        updated_at=now_utc,
                    )
            return flushed

        try:
            flushed_count = await self._run_in_write_session(_write_batch)
        except _DB_ERRORS as exc:
            self._consecutive_failures += 1
            if self._consecutive_failures <= self._max_flush_retries:
                self._remerge_snapshot(deltas_snapshot, drops_snapshot, now_utc=now_utc)
                self._warn_rate_limited(
                    "flush_retry",
                    "Passive telemetry flush failed (attempt %s/%s); will retry: %s",
                    self._consecutive_failures,
                    self._max_flush_retries,
                    exc,
                )
                return 0

            drops_to_record = self._collect_dropped_batch(
                deltas_snapshot,
                drops_snapshot,
                now_utc=now_utc,
            )
            if drops_to_record:
                try:
                    await self._run_in_write_session(
                        lambda session: self._persist_degraded_drops(
                            drops_to_record, session=session
                        )
                    )
                except _DB_ERRORS:
                    for guild_id, family, drop in drops_to_record:
                        self._record_pending_drop(
                            guild_id,
                            family,
                            drop.window_start,
                            drop.window_end,
                            drop.dropped_events,
                            drop.detail,
                        )
            self._consecutive_failures = 0
            self._warn_rate_limited(
                "flush_drop",
                "Passive telemetry flush exceeded %s retries; dropped stale batch: %s",
                self._max_flush_retries,
                exc,
            )
            return 0

        self._consecutive_failures = 0
        if self._disconnected_at is not None:
            return flushed_count
        for inactive_guild_id in [gid for gid in self._last_healthy_at if gid not in active_set]:
            del self._last_healthy_at[inactive_guild_id]
        for guild_id in unique_guilds:
            prev = self._last_healthy_at.get(guild_id)
            self._last_healthy_at[guild_id] = max(prev, now_utc) if prev is not None else now_utc
        return flushed_count

    async def shutdown_flush(self, active_guild_ids: Sequence[int]) -> None:
        """Freeze voice accrual and perform one best-effort final flush before DB close."""
        now_utc = ensure_utc(self._clock())
        if self._disconnected_at is None:
            active = set(active_guild_ids)
            for (guild_id, _user_id), presence in self._voice_sessions.items():
                if guild_id in active:
                    self._credit_voice_presence(guild_id, presence, now_utc)
            self._voice_sessions.clear()
        try:
            await self.flush_once(active_guild_ids)
        except Exception:
            logger.exception("Passive telemetry shutdown flush failed")
        finally:
            self.on_disconnect(now_utc)
