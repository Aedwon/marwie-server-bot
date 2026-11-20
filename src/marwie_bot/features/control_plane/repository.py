from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc, utc_now
from marwie_bot.features.control_plane.domain import (
    ControlActionRecord,
    ControlActionStatus,
    ControlActionType,
    GuildSnapshotRecord,
    NotificationRoleButtonRecord,
    NotificationRolePanelRecord,
)
from marwie_bot.features.control_plane.models import (
    ControlAction,
    ControlGuildSnapshot,
    NotificationRoleButton,
    NotificationRolePanel,
)

_CLAIM_MAX_ATTEMPTS = 16
_INTERRUPTED_CLAIM_ERROR_REFERENCE = "interrupted_claim"
_INTERRUPTED_CLAIM_USER_ERROR = (
    "Action execution was interrupted while claimed (interrupted_claim). "
    "Check Discord state before retrying."
)


class SQLAlchemyControlRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _action_record(model: ControlAction) -> ControlActionRecord:
        return ControlActionRecord(
            id=model.id,
            guild_id=model.guild_id,
            actor_id=model.actor_id,
            action_type=ControlActionType(model.action_type),
            payload=dict(model.payload_json or {}),
            idempotency_key=model.idempotency_key,
            status=ControlActionStatus(model.status),
            claimed_by=model.claimed_by,
            result=dict(model.result_json) if model.result_json is not None else None,
            user_error=model.user_error,
            error_reference=model.error_reference,
            created_at=ensure_utc(model.created_at),
            claimed_at=ensure_utc(model.claimed_at) if model.claimed_at is not None else None,
            finished_at=ensure_utc(model.finished_at) if model.finished_at is not None else None,
        )

    async def enqueue(
        self,
        guild_id: int,
        actor_id: int,
        action_type: ControlActionType,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> ControlActionRecord:
        normalized_key = idempotency_key.strip()
        if not normalized_key or len(normalized_key) > 100:
            raise ValueError("Idempotency key must be between 1 and 100 characters.")
        async with self.database.session() as session:
            model = ControlAction(
                id=uuid4().hex,
                guild_id=guild_id,
                actor_id=actor_id,
                action_type=action_type.value,
                payload_json=dict(payload),
                idempotency_key=normalized_key,
                status=ControlActionStatus.QUEUED.value,
            )
            session.add(model)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                statement = select(ControlAction).where(
                    ControlAction.guild_id == guild_id,
                    ControlAction.actor_id == actor_id,
                    ControlAction.idempotency_key == normalized_key,
                )
                existing = (await session.execute(statement)).scalar_one()
                return self._action_record(existing)
            await session.refresh(model)
            return self._action_record(model)

    async def get_action(self, action_id: str) -> ControlActionRecord | None:
        async with self.database.session() as session:
            model = await session.get(ControlAction, action_id)
            return self._action_record(model) if model is not None else None

    async def claim_next(
        self,
        worker_id: str,
        *,
        on_candidate_selected: Callable[[str], Awaitable[None]] | None = None,
    ) -> ControlActionRecord | None:
        """Atomically claim the oldest queued action via dialect-safe conditional UPDATE."""
        normalized_worker = worker_id[:100]
        for _attempt in range(_CLAIM_MAX_ATTEMPTS):
            async with self.database.read_session() as session:
                candidate_statement = (
                    select(ControlAction.id)
                    .where(ControlAction.status == ControlActionStatus.QUEUED.value)
                    .order_by(ControlAction.created_at, ControlAction.id)
                    .limit(1)
                )
                candidate_id = (await session.execute(candidate_statement)).scalar_one_or_none()
            if candidate_id is None:
                return None

            if on_candidate_selected is not None:
                await on_candidate_selected(candidate_id)

            claimed_at = utc_now()
            claimed_record: ControlActionRecord | None = None
            async with self.database.unit_of_work() as session:
                update_statement = (
                    update(ControlAction)
                    .where(
                        ControlAction.id == candidate_id,
                        ControlAction.status == ControlActionStatus.QUEUED.value,
                    )
                    .values(
                        status=ControlActionStatus.CLAIMED.value,
                        claimed_by=normalized_worker,
                        claimed_at=claimed_at,
                    )
                )
                result = await session.execute(update_statement)
                if cast(CursorResult[Any], result).rowcount == 1:
                    model = await session.get(ControlAction, candidate_id)
                    if model is not None:
                        claimed_record = self._action_record(model)

            if claimed_record is not None:
                return claimed_record
        return None

    async def mark_stale_claims_interrupted(
        self,
        older_than: datetime,
        *,
        completed_at: datetime | None = None,
    ) -> list[ControlActionRecord]:
        """Transition stale claimed actions to failed with interrupted_claim without replaying."""
        cutoff = ensure_utc(older_than)
        effective_finished_at = ensure_utc(completed_at) if completed_at is not None else utc_now()
        async with self.database.read_session() as session:
            candidate_statement = (
                select(ControlAction.id)
                .where(
                    ControlAction.status == ControlActionStatus.CLAIMED.value,
                    ControlAction.claimed_at < cutoff,
                )
                .order_by(ControlAction.created_at, ControlAction.id)
            )
            candidate_ids = list((await session.execute(candidate_statement)).scalars().all())
        if not candidate_ids:
            return []

        interrupted_records: list[ControlActionRecord] = []
        async with self.database.unit_of_work() as session:
            updated_ids: list[str] = []
            for action_id in candidate_ids:
                update_statement = (
                    update(ControlAction)
                    .where(
                        ControlAction.id == action_id,
                        ControlAction.status == ControlActionStatus.CLAIMED.value,
                        ControlAction.claimed_at < cutoff,
                    )
                    .values(
                        status=ControlActionStatus.FAILED.value,
                        result_json=None,
                        user_error=_INTERRUPTED_CLAIM_USER_ERROR,
                        error_reference=_INTERRUPTED_CLAIM_ERROR_REFERENCE,
                        finished_at=effective_finished_at,
                    )
                )
                result = await session.execute(update_statement)
                if cast(CursorResult[Any], result).rowcount == 1:
                    updated_ids.append(action_id)
            if updated_ids:
                rows_statement = (
                    select(ControlAction)
                    .where(ControlAction.id.in_(updated_ids))
                    .order_by(ControlAction.created_at, ControlAction.id)
                )
                rows = list((await session.execute(rows_statement)).scalars().all())
                interrupted_records = [self._action_record(row) for row in rows]
        return interrupted_records

    async def complete(
        self, action_id: str, result: dict[str, Any] | None = None
    ) -> ControlActionRecord | None:
        return await self._finish(
            action_id,
            status=ControlActionStatus.COMPLETED,
            result=result or {},
            user_error=None,
            error_reference=None,
        )

    async def reject(
        self,
        action_id: str,
        user_error: str,
        *,
        error_reference: str | None = None,
    ) -> ControlActionRecord | None:
        return await self._finish(
            action_id,
            status=ControlActionStatus.REJECTED,
            result=None,
            user_error=user_error,
            error_reference=error_reference,
        )

    async def fail(
        self,
        action_id: str,
        user_error: str,
        error_reference: str,
    ) -> ControlActionRecord | None:
        return await self._finish(
            action_id,
            status=ControlActionStatus.FAILED,
            result=None,
            user_error=user_error,
            error_reference=error_reference,
        )

    async def _finish(
        self,
        action_id: str,
        *,
        status: ControlActionStatus,
        result: dict[str, Any] | None,
        user_error: str | None,
        error_reference: str | None,
    ) -> ControlActionRecord | None:
        async with self.database.session() as session:
            model = await session.get(ControlAction, action_id)
            if model is None:
                return None
            model.status = status.value
            model.result_json = dict(result) if result is not None else None
            model.user_error = user_error
            model.error_reference = error_reference
            model.finished_at = datetime.now(UTC)
            await session.commit()
            return self._action_record(model)

    async def upsert_snapshot(
        self, guild_id: int, snapshot: dict[str, Any], worker_version: str | None
    ) -> GuildSnapshotRecord:
        async with self.database.session() as session:
            model = await session.get(ControlGuildSnapshot, guild_id)
            updated_at = datetime.now(UTC).replace(microsecond=0)
            if model is None:
                model = ControlGuildSnapshot(
                    guild_id=guild_id,
                    snapshot_json=dict(snapshot),
                    worker_version=worker_version,
                    updated_at=updated_at,
                )
                session.add(model)
            else:
                model.snapshot_json = dict(snapshot)
                model.worker_version = worker_version
                model.updated_at = updated_at
            await session.commit()
            await session.refresh(model)
            return GuildSnapshotRecord(
                guild_id=model.guild_id,
                snapshot=dict(model.snapshot_json or {}),
                worker_version=model.worker_version,
                updated_at=model.updated_at,
            )

    async def get_snapshot(self, guild_id: int) -> GuildSnapshotRecord | None:
        async with self.database.session() as session:
            model = await session.get(ControlGuildSnapshot, guild_id)
            if model is None:
                return None
            return GuildSnapshotRecord(
                guild_id=model.guild_id,
                snapshot=dict(model.snapshot_json or {}),
                worker_version=model.worker_version,
                updated_at=model.updated_at,
            )

    async def get_notification_panel(
        self, guild_id: int, *, session: AsyncSession | None = None
    ) -> NotificationRolePanelRecord | None:
        async with (
            self.database.session() if session is None else nullcontext(session)
        ) as active_session:
            panel = await active_session.get(NotificationRolePanel, guild_id)
            if panel is None:
                return None
            statement = (
                select(NotificationRoleButton)
                .where(NotificationRoleButton.guild_id == guild_id)
                .order_by(NotificationRoleButton.position)
            )
            buttons = (await active_session.execute(statement)).scalars().all()
            return NotificationRolePanelRecord(
                guild_id=panel.guild_id,
                channel_id=panel.channel_id,
                message_id=panel.message_id,
                title=panel.title,
                description=panel.description,
                updated_by=panel.updated_by,
                updated_at=panel.updated_at,
                buttons=tuple(
                    NotificationRoleButtonRecord(
                        position=button.position,
                        role_id=button.role_id,
                        label=button.label,
                        emoji=button.emoji,
                        style=button.style,
                    )
                    for button in buttons
                ),
            )

    async def save_notification_panel(
        self,
        *,
        guild_id: int,
        channel_id: int,
        title: str,
        description: str,
        buttons: list[dict[str, Any]],
        updated_by: int,
        message_id: int | None = None,
    ) -> NotificationRolePanelRecord:
        async with self.database.session() as session:
            panel = await session.get(NotificationRolePanel, guild_id)
            if panel is None:
                panel = NotificationRolePanel(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    message_id=message_id,
                    title=title,
                    description=description,
                    updated_by=updated_by,
                )
                session.add(panel)
            else:
                panel.channel_id = channel_id
                panel.title = title
                panel.description = description
                panel.updated_by = updated_by
                if message_id is not None:
                    panel.message_id = message_id
                panel.updated_at = datetime.now(UTC)

            await session.execute(
                delete(NotificationRoleButton).where(NotificationRoleButton.guild_id == guild_id)
            )
            for position, button in enumerate(buttons):
                session.add(
                    NotificationRoleButton(
                        guild_id=guild_id,
                        position=position,
                        role_id=int(button["role_id"]),
                        label=str(button["label"]),
                        emoji=str(button.get("emoji") or "") or None,
                        style=str(button.get("style") or "primary"),
                    )
                )
            await session.commit()

        saved = await self.get_notification_panel(guild_id)
        if saved is None:
            raise RuntimeError("Notification role panel was not saved.")
        return saved

    async def set_notification_panel_message(
        self, guild_id: int, message_id: int
    ) -> NotificationRolePanelRecord | None:
        async with self.database.session() as session:
            panel = await session.get(NotificationRolePanel, guild_id)
            if panel is None:
                return None
            panel.message_id = message_id
            panel.updated_at = datetime.now(UTC)
            await session.commit()
        return await self.get_notification_panel(guild_id)
