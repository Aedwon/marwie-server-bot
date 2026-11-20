import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import event

from marwie_bot.db.base import Base
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.session import Database
from marwie_bot.features.control_plane.domain import ControlActionStatus, ControlActionType
from marwie_bot.features.control_plane.models import ControlAction
from marwie_bot.features.control_plane.repository import SQLAlchemyControlRepository


async def _database() -> Database:
    database = Database("sqlite+aiosqlite:///:memory:")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return database


async def test_enqueue_is_idempotent_for_same_actor_guild_and_key() -> None:
    database = await _database()
    repository = SQLAlchemyControlRepository(database)
    try:
        first = await repository.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": False},
            idempotency_key="request-1",
        )
        second = await repository.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": False},
            idempotency_key="request-1",
        )

        assert second.id == first.id
        assert second.status is ControlActionStatus.QUEUED
    finally:
        await database.close()


async def test_claim_next_claims_one_action_only_once() -> None:
    database = await _database()
    repository = SQLAlchemyControlRepository(database)
    try:
        queued = await repository.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": True},
            idempotency_key="request-2",
        )

        claimed = await repository.claim_next("worker-a")
        assert claimed is not None
        assert claimed.id == queued.id
        assert claimed.status is ControlActionStatus.CLAIMED
        assert claimed.claimed_by == "worker-a"
        assert await repository.claim_next("worker-b") is None
    finally:
        await database.close()


async def test_action_can_complete_with_sanitized_result() -> None:
    database = await _database()
    repository = SQLAlchemyControlRepository(database)
    try:
        queued = await repository.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": True},
            idempotency_key="request-3",
        )
        await repository.claim_next("worker-a")

        completed = await repository.complete(queued.id, {"feature": "tickets", "enabled": True})

        assert completed is not None
        assert completed.status is ControlActionStatus.COMPLETED
        assert completed.result == {"feature": "tickets", "enabled": True}
        assert completed.finished_at is not None
    finally:
        await database.close()


async def test_snapshot_upsert_replaces_previous_guild_state() -> None:
    database = await _database()
    repository = SQLAlchemyControlRepository(database)
    try:
        await repository.upsert_snapshot(100, {"guild": {"name": "Before"}}, "worker-a")
        await repository.upsert_snapshot(100, {"guild": {"name": "After"}}, "worker-b")

        snapshot = await repository.get_snapshot(100)
        assert snapshot is not None
        assert snapshot.snapshot == {"guild": {"name": "After"}}
        assert snapshot.worker_version == "worker-b"
    finally:
        await database.close()


async def test_claim_next_empty_queue_performs_zero_write_transactions(tmp_path: Path) -> None:
    db_path = tmp_path / "control_empty_ro.db"
    await upgrade_database(f"sqlite:///{db_path}")

    writable_db = Database(f"sqlite:///{db_path}")
    read_only_db = Database(f"sqlite:///{db_path}", read_only=True)
    executed_statements: list[str] = []

    @event.listens_for(writable_db.engine.sync_engine, "before_cursor_execute")
    def _record_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        executed_statements.append(statement.strip().upper())

    try:
        writable_repo = SQLAlchemyControlRepository(writable_db)
        read_only_repo = SQLAlchemyControlRepository(read_only_db)

        assert await read_only_repo.claim_next("worker-ro") is None
        assert await writable_repo.claim_next("worker-rw") is None
        assert executed_statements
        assert not any(
            stmt.startswith(("INSERT", "UPDATE", "DELETE")) for stmt in executed_statements
        )
    finally:
        await read_only_db.close()
        await writable_db.close()


async def test_claim_next_concurrent_race_single_row_across_independent_databases(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "control_race_single.db"
    await upgrade_database(f"sqlite:///{db_path}")

    db_a = Database(f"sqlite:///{db_path}")
    db_b = Database(f"sqlite:///{db_path}")
    repo_a = SQLAlchemyControlRepository(db_a)
    repo_b = SQLAlchemyControlRepository(db_b)
    try:
        queued = await repo_a.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": True},
            idempotency_key="race-single-1",
        )

        barrier = asyncio.Barrier(2)
        observed_a: list[str] = []
        observed_b: list[str] = []

        async def hook_a(candidate_id: str) -> None:
            observed_a.append(candidate_id)
            if len(observed_a) == 1:
                await barrier.wait()

        async def hook_b(candidate_id: str) -> None:
            observed_b.append(candidate_id)
            if len(observed_b) == 1:
                await barrier.wait()

        async def claim_and_verify(
            repo: SQLAlchemyControlRepository,
            observer_repo: SQLAlchemyControlRepository,
            worker_id: str,
            hook: Any,
        ) -> Any:
            claimed = await repo.claim_next(worker_id, on_candidate_selected=hook)
            if claimed is not None:
                # Immediately visible from the other independent Database handle (already committed).
                persisted = await observer_repo.get_action(claimed.id)
                assert persisted is not None
                assert persisted.status is ControlActionStatus.CLAIMED
                assert persisted.claimed_by == worker_id
            return claimed

        res_a, res_b = await asyncio.gather(
            claim_and_verify(repo_a, repo_b, "worker-a", hook_a),
            claim_and_verify(repo_b, repo_a, "worker-b", hook_b),
        )

        assert observed_a == [queued.id]
        assert observed_b == [queued.id]
        winners = [res for res in (res_a, res_b) if res is not None]
        losers = [res for res in (res_a, res_b) if res is None]
        assert len(winners) == 1
        assert len(losers) == 1
        assert winners[0].id == queued.id
        assert winners[0].status is ControlActionStatus.CLAIMED
    finally:
        await db_a.close()
        await db_b.close()


async def test_claim_next_concurrent_race_two_rows_claims_both_without_duplicates(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "control_race_two.db"
    await upgrade_database(f"sqlite:///{db_path}")

    db_a = Database(f"sqlite:///{db_path}")
    db_b = Database(f"sqlite:///{db_path}")
    repo_a = SQLAlchemyControlRepository(db_a)
    repo_b = SQLAlchemyControlRepository(db_b)
    try:
        first = await repo_a.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": True},
            idempotency_key="race-two-1",
        )
        second = await repo_a.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "quizzes", "enabled": True},
            idempotency_key="race-two-2",
        )
        # Ensure deterministic FIFO ordering across created_at even if both enqueued in same second.
        base_time = datetime(2026, 11, 19, 10, 0, 0, tzinfo=UTC)
        async with db_a.unit_of_work() as session:
            m1 = await session.get(ControlAction, first.id)
            m2 = await session.get(ControlAction, second.id)
            assert m1 is not None
            assert m2 is not None
            m1.created_at = base_time
            m2.created_at = base_time + timedelta(seconds=1)

        barrier = asyncio.Barrier(2)
        observed_a: list[str] = []
        observed_b: list[str] = []

        async def hook_a(candidate_id: str) -> None:
            observed_a.append(candidate_id)
            if len(observed_a) == 1:
                await barrier.wait()

        async def hook_b(candidate_id: str) -> None:
            observed_b.append(candidate_id)
            if len(observed_b) == 1:
                await barrier.wait()

        res_a, res_b = await asyncio.gather(
            repo_a.claim_next("worker-a", on_candidate_selected=hook_a),
            repo_b.claim_next("worker-b", on_candidate_selected=hook_b),
        )

        assert observed_a[0] == first.id
        assert observed_b[0] == first.id
        assert res_a is not None
        assert res_b is not None
        assert {res_a.id, res_b.id} == {first.id, second.id}
        assert res_a.status is ControlActionStatus.CLAIMED
        assert res_b.status is ControlActionStatus.CLAIMED
        assert await repo_a.claim_next("worker-a") is None
    finally:
        await db_a.close()
        await db_b.close()


async def test_mark_stale_claims_interrupted_only_transitions_stale_claimed_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "control_stale_claims.db"
    await upgrade_database(f"sqlite:///{db_path}")

    database = Database(f"sqlite:///{db_path}")
    repo = SQLAlchemyControlRepository(database)
    try:
        stale = await repo.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "tickets", "enabled": True},
            idempotency_key="stale-1",
        )
        fresh = await repo.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "quizzes", "enabled": True},
            idempotency_key="fresh-1",
        )
        queued = await repo.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "reputation", "enabled": True},
            idempotency_key="queued-1",
        )
        completed = await repo.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "moderation", "enabled": True},
            idempotency_key="completed-1",
        )
        already_failed = await repo.enqueue(
            guild_id=100,
            actor_id=200,
            action_type=ControlActionType.SET_FEATURE,
            payload={"feature": "coworking", "enabled": True},
            idempotency_key="failed-1",
        )

        now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
        async with database.unit_of_work() as session:
            stale_model = await session.get(ControlAction, stale.id)
            fresh_model = await session.get(ControlAction, fresh.id)
            assert stale_model is not None
            assert fresh_model is not None
            stale_model.status = ControlActionStatus.CLAIMED.value
            stale_model.claimed_by = "worker-crashed"
            stale_model.claimed_at = now - timedelta(minutes=15)
            fresh_model.status = ControlActionStatus.CLAIMED.value
            fresh_model.claimed_by = "worker-live"
            fresh_model.claimed_at = now - timedelta(minutes=1)

        await repo.complete(completed.id, {"ok": True})
        await repo.fail(already_failed.id, "Original error", "ORIG1234")

        # Pass a non-UTC offset cutoff to verify UTC normalization in comparison.
        cutoff_manila = (now - timedelta(minutes=5)).astimezone(timezone(timedelta(hours=8)))
        finished_at = now
        interrupted = await repo.mark_stale_claims_interrupted(
            cutoff_manila, completed_at=finished_at
        )

        assert len(interrupted) == 1
        assert interrupted[0].id == stale.id
        assert interrupted[0].status is ControlActionStatus.FAILED
        assert interrupted[0].error_reference == "interrupted_claim"
        assert interrupted[0].user_error is not None
        assert "interrupted_claim" in interrupted[0].user_error
        assert interrupted[0].finished_at == finished_at

        reloaded_stale = await repo.get_action(stale.id)
        reloaded_fresh = await repo.get_action(fresh.id)
        reloaded_queued = await repo.get_action(queued.id)
        reloaded_completed = await repo.get_action(completed.id)
        reloaded_failed = await repo.get_action(already_failed.id)

        assert reloaded_stale is not None
        assert reloaded_stale.status is ControlActionStatus.FAILED
        assert reloaded_stale.error_reference == "interrupted_claim"
        assert reloaded_fresh is not None
        assert reloaded_fresh.status is ControlActionStatus.CLAIMED
        assert reloaded_fresh.finished_at is None
        assert reloaded_queued is not None
        assert reloaded_queued.status is ControlActionStatus.QUEUED
        assert reloaded_completed is not None
        assert reloaded_completed.status is ControlActionStatus.COMPLETED
        assert reloaded_completed.result == {"ok": True}
        assert reloaded_failed is not None
        assert reloaded_failed.status is ControlActionStatus.FAILED
        assert reloaded_failed.user_error == "Original error"
        assert reloaded_failed.error_reference == "ORIG1234"

        assert await repo.mark_stale_claims_interrupted(cutoff_manila) == []
    finally:
        await database.close()
