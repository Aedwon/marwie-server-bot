# Stage 5 Implementation Plan: Risk-Ordered Feature Migrations and Anti-Pattern Eradication

> **For agentic workers:** Execute tasks strictly in risk order using TDD (write failing test -> confirm expected failure -> write smallest passing implementation -> run focused tests -> run `scripts/verify.py`). Never run `alembic upgrade head` against `./data/marwie.db`.

Date: 2026-11-19
Status: locked (critiqued by GPT-6.2 Sol High; ready for Stage Orchestrator execution)
Critical path: `docs/superpowers/plans/2026-11-19-critical-path.md`
Depends on: Stages 0, 1, 2, 3, and 4 complete
Specs:
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`

**Goal:** Systematically eliminate every remaining architectural anti-pattern and data-integrity risk across all bot features in strict failure-risk order (Reputation atomic upsert + RoleSync -> Quizzes atomicity -> AI Updates delivery vs dedupe -> Moderation audit durability -> Tickets, Voice, Showcase, Coworking, Control Page Saves), remove the `_ManagedAsyncSession` ambient transaction deferral completely, and lock all architectural ratchet allowlists to zero.

**Architecture:** Every multi-step feature operation moves into one explicit workflow method owning its `Database.unit_of_work()` transaction (with zero Discord calls inside DB transactions), persistent Discord views receive injected workflow callbacks instead of `bot.get_cog(...)` lookups, cross-feature role sync uses a dedicated `ReputationRoleSyncService` on `BotRuntime`, and all operational loop checkpoints live in `guild_job_state` with per-guild/per-source fault isolation.

**Tech Stack:** Python 3.12, discord.py 2.6, SQLAlchemy 2.0 async, Alembic, pytest, ruff, mypy.

## Global Constraints

- Follow strict risk order: do not mix unrelated refactors into a task.
- Keep all migrations portable between SQLite and PostgreSQL and cleanly downgradeable.
- Zero Discord network calls inside any open `unit_of_work()` database transaction.
- Preserve all existing slash command behavior and confirmation flows.
- Never modify `api/`, `docs-site/`, or `web-tests/` on `main`.
- Keep all prose aligned with `AGENTS.md` (plain language, no em dashes, use `instead of`).

---

## File Table

| Path | Action | Purpose |
| --- | --- | --- |
| `migrations/versions/20261119_0011_feature_durability_columns.py` | create | Revises `20261119_0010`; add `quiz_sessions.result_posted_at` (backfilled for legacy closed quizzes), `ai_update_items.delivery_status` (backfilled `posted`/`legacy_unposted`) + `delivery_attempts` + `last_error`, `ai_update_sources.last_error_at` + `last_error`, `pomodoro_sessions.completed_at` + `delivery_status`, `moderation_cases.delivery_status` (backfilled `applied`), unique constraint `uq_showcase_spotlights_guild_thread`; uses native `op.drop_column` on downgrade (NEVER `batch_alter_table` on `quiz_sessions`, preventing `ON DELETE CASCADE` loss of `quiz_answers`!) |
| `src/marwie_bot/db/models.py` | modify | Add matching columns/constraints for migration `0010` using `UTCDateTime` |
| `src/marwie_bot/features/quizzes/repository.py` | modify | Accept optional `session` on `answer()`, `close_session()`, `mark_result_posted()`, `unannounced_closed_sessions()` |
| `src/marwie_bot/features/quizzes/service.py` | modify | Add atomic `submit_answer_with_reward(...)` running `quiz_answers` + `reputation` inside one `unit_of_work()`; handle `IntegrityError` cleanly via savepoint |
| `src/marwie_bot/features/quizzes/views.py` | modify | Replace `interaction.client.get_cog("QuizzesCog")` with injected async callback |
| `src/marwie_bot/features/quizzes/cog.py` | modify | Use atomic answer workflow, `guild_job_state` for `quizzes.auto_post` (with legacy `last_posted_at` fallback), and `result_posted_at` reconciliation on close |
| `src/marwie_bot/features/ai_updates/repository.py` | modify | Separate `delivery_status` (`pending`, `posted`, `failed`) from `dedupe_key`; add `record_fetch_error()` and retryable pending/failed lookup |
| `src/marwie_bot/features/ai_updates/cog.py` | modify | Advance `last_checked_at` only on successful HTTP fetch + parse; retry failed Discord sends up to bounded attempts (3) without silent permanent skip; wrap per-source polling in fault isolation |
| `src/marwie_bot/features/moderation/cog.py` | modify | Enforce live `shared/authorization.py` rechecks right before `/warn`, `/timeout`, `/kick`, `/ban`, `/unban`; add structured durable failure logging if DB write fails after a Discord moderation call |
| `src/marwie_bot/features/reputation/repository.py` | modify | Use dialect-safe atomic SQL upsert (`ON CONFLICT DO UPDATE SET total_points = total_points + :delta`) and accept optional `session: AsyncSession | None = None` |
| `src/marwie_bot/features/reputation/service.py` | modify | Add per-`(guild_id, user_id)` `asyncio.Lock` serialization around message cooldown check + atomic award; support explicit `session` forwarding |
| `src/marwie_bot/features/reputation/role_sync.py` | create | Shared `ReputationRoleSyncService` owning tier resolution and Discord role sync (used by both `ReputationCog` and `ControlActionExecutor`) |
| `src/marwie_bot/features/reputation/cog.py` | modify | Delegate role sync to `ReputationRoleSyncService` |
| `src/marwie_bot/features/control_plane/executor.py` | modify | Replace `bot.get_cog("ReputationCog")._sync_roles` with injected `ReputationRoleSyncService`; forward explicit `session` on DB-only actions |
| `src/marwie_bot/features/tickets/views.py` | modify | Replace `interaction.client.get_cog("TicketsCog")` with injected callbacks |
| `src/marwie_bot/features/tickets/cog.py` | modify | Inject callbacks into `TicketPanelView`, `TicketControlsView`, `TicketTypeView`; return honest transcript delivery status (never claim `"transcript logged"` when log channel is missing or upload fails); clean up orphan channel if DB create fails |
| `src/marwie_bot/features/voice/cog.py` | modify | Add immediate `if before.channel == after.channel: return` guard in `on_voice_state_update` |
| `src/marwie_bot/features/showcase/repository.py` | modify | Handle `uq_showcase_spotlights_guild_thread` `IntegrityError` cleanly as idempotent already-spotlighted |
| `src/marwie_bot/features/showcase/cog.py` | modify | Move `last_posted_at` checkpoint to `guild_job_state` (`showcase.weekly_spotlight` with legacy fallback) and add per-guild fault isolation to `weekly_loop` |
| `src/marwie_bot/features/coworking/repository.py` | modify | Persist `completed_at` and `delivery_status` on `PomodoroSession`; ensure UTC timestamps via `UTCDateTime` |
| `src/marwie_bot/features/coworking/cog.py` | modify | Record explicit `completed_at` and `delivery_status` (`sent` vs `failed`) on timer completion with per-session fault isolation |
| `src/marwie_bot/features/control_plane/page_save_executor.py` | modify | Use explicit `async with database.unit_of_work() as session:` passing `session` down through DB-only action handlers |
| `src/marwie_bot/db/session.py` | modify | Remove `_ManagedAsyncSession`, `_ambient_session`, and `_rob_defer_commit` completely once `PageSaveExecutor` uses explicit `unit_of_work` |
| `src/marwie_bot/runtime.py` | modify | Wire `ReputationRoleSyncService`, updated `QuizService`, and explicit-session Control executor |
| `tests/test_architecture_contracts.py` | modify | Lock ALL legacy anti-pattern ratchets (`_DEFAULT_THRESHOLDS`, `get_cog(` in views, `_sync_roles`, `_rob_defer_commit`) to empty `frozenset()` |
| `tests/test_stage5_durability_migrations.py` | create | End-to-end failure-injection and concurrency tests proving quiz atomicity, AI feed retry recovery, atomic reputation upsert, role-sync decoupling, ticket transcript honesty, voice mute guard, showcase isolation, and `PageSaveExecutor` explicit rollback |

---

## Tasks

### Task 1 (5A): Reputation Atomic Upsert, Race-Safe Cooldown, and Shared `ReputationRoleSyncService`

*(Scheduled BEFORE Quizzes so Quizzes' shared `unit_of_work` immediately uses the atomic reputation upsert.)*

**Files:**
- Create: `src/marwie_bot/features/reputation/role_sync.py`
- Modify: `src/marwie_bot/features/reputation/repository.py`
- Modify: `src/marwie_bot/features/reputation/service.py`
- Modify: `src/marwie_bot/features/reputation/cog.py`
- Modify: `src/marwie_bot/features/control_plane/executor.py`
- Modify: `src/marwie_bot/runtime.py`
- Create: `tests/test_stage5_durability_migrations.py`

**Interfaces:**
- Produces:
  - `ReputationRoleSyncService(resources: ResourceService, features: FeatureConfigService)` with `async def sync_member(self, member: discord.Member, points: int) -> None`
  - `SQLAlchemyReputationRepository.add_event(..., session: AsyncSession | None = None) -> int` using dialect-safe atomic `INSERT ... ON CONFLICT (guild_id, user_id) DO UPDATE SET total_points = total_points + :points`

- [ ] **Step 1: Write failing tests in `tests/test_stage5_durability_migrations.py`**
  - Fire 10 concurrent `award(...)` calls against file-backed SQLite for one `(guild_id, user_id)`: assert final `reputation_totals.total_points` equals the exact sum of all 10 awards (zero lost updates).
  - Fire 5 concurrent `award_message(...)` calls within the 10-minute cooldown window: assert exactly ONE award is granted and 4 return `None`.
  - Verify `ControlActionExecutor._adjust_reputation` invokes `ReputationRoleSyncService.sync_member(...)` directly without calling `bot.get_cog("ReputationCog")`.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_stage5_durability_migrations.py -k reputation -v`
- [ ] **Step 3: Implement atomic upsert, cooldown lock, `ReputationRoleSyncService`, and remove `_sync_roles` cross-cog call**
- [ ] **Step 4: Run focused tests and `scripts/verify.py`**

---

### Task 2 (5B): Migration `20261119_0011_feature_durability_columns.py` + Quiz Atomicity & Close Recovery

**Files:**
- Create: `migrations/versions/20261119_0011_feature_durability_columns.py`
- Modify: `src/marwie_bot/db/models.py`
- Modify: `src/marwie_bot/features/quizzes/{repository,service,views,cog}.py`
- Modify: `tests/test_stage5_durability_migrations.py`

**Interfaces:**
- Produces:
  - `QuizService.submit_answer_with_reward(message_id, guild_id, user_id, answer_index, *, reputation: ReputationService, database: Database) -> QuizAnswerOutcome | None` (re-checks `session.status == "open" AND session.closes_at > now` inside `unit_of_work`, handles `IntegrityError` inside a real outer-transaction `begin_nested()` savepoint, and calls Task 1's atomic reputation upsert in the exact same `unit_of_work`)
  - Conditional `UPDATE quiz_sessions SET status='closed', closed_at=:now WHERE id=:id AND status='open'` preventing concurrent answer/close races
  - `QuizAnswerView(on_answer: Callable[[discord.Interaction, int], Awaitable[None]])`
  - `_scheduler_cycle()` returns an explicit retry deadline (`now + _CLOSE_RETRY_DELAY`) whenever an unannounced closed session failed pre-delivery so `_scheduler_worker` wakes up even when no other open quizzes exist; treats ambiguous Discord transport errors as `interrupted` without blind duplicate spam

- [ ] **Step 1: Write failing tests in `tests/test_stage5_durability_migrations.py`**
  - **Downgrade cascade preservation test:** Seed `quiz_sessions` + child `quiz_answers`, upgrade to `20261119_0011`, downgrade back to `20261119_0010` using native `op.drop_column`, and explicitly assert all seeded `quiz_answers` row IDs are STILL present (proving zero SQLite batch-recreate `ON DELETE CASCADE` wipe!).
  - **Legacy backfill test:** Upgrade from `20261119_0010` with pre-existing closed `quiz_sessions` and pre-existing `ai_update_items`; assert legacy closed quizzes get `result_posted_at` backfilled (preventing historical channel spam), posted AI items get `delivery_status='posted'`, and unposted legacy AI items get `delivery_status='legacy_unposted'` (preventing sudden ancient feed floods).
  - **Mid-transaction rollback & savepoint test:** Inject a failure inside `reputation.award(...)` during a correct quiz answer. Assert BOTH `quiz_answers` (written after savepoint release) AND `reputation_events`/`reputation_totals` roll back cleanly (zero savepoint leakage!).
  - **Duplicate click & answer-vs-close race test:** Submit concurrent answers for the same `(session_id, user_id)` and concurrent answer vs close; assert zero duplicate points and zero answers accepted after close.
  - **Close announcement retry wake test:** Close a due quiz when `channel.send` raises a clear pre-delivery failure with zero other open quizzes; assert `_scheduler_cycle()` returns a bounded retry wake timestamp and retries cleanly; assert an ambiguous transport timeout marks the session announcement `interrupted` instead of blindly resending.
  - **View injection test:** `QuizAnswerView` calls its injected callback without touching `bot.get_cog(...)`.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_stage5_durability_migrations.py -k quiz -v`
- [ ] **Step 3: Implement migration `0011`, ORM updates, atomic quiz workflow, injected `QuizAnswerView`, and `guild_job_state` checkpoint (syncing resets from BOTH `/quiz schedule` and Control `SET_QUIZ_SCHEDULE`)**
  - Use native `op.add_column` and native `op.drop_column` (supported on SQLite 3.35+ and PostgreSQL) for all new nullable columns; use `op.batch_alter_table` ONLY on `showcase_spotlights` (which has zero referencing child tables) after deduplicating any duplicate `(guild_id, thread_id)` rows.
- [ ] **Step 4: Run focused tests and `scripts/verify.py`**

---

### Task 3 (5C): AI Updates Delivery Recovery & Per-Source Fault Isolation

**Files:**
- Modify: `src/marwie_bot/features/ai_updates/repository.py`
- Modify: `src/marwie_bot/features/ai_updates/cog.py`
- Modify: `tests/test_stage5_durability_migrations.py`

**Interfaces:**
- Produces:
  - `delivery_status`: `"pending" | "posted" | "failed" | "interrupted" | "legacy_unposted"` with `delivery_attempts` counter (max 3 automatic retries for clear pre-delivery errors; ambiguous transport timeouts marked `"interrupted"` without blind resend).
  - `record_fetch_error(source_id, error_text, *, now)` leaving `last_checked_at` untouched when HTTP fetch fails.

- [ ] **Step 1: Write failing tests in `tests/test_stage5_durability_migrations.py`**
  - Simulate clear pre-delivery `discord.Forbidden` / HTTP 500 on `destination.send` on first poll, succeeding on second poll: assert item retries cleanly and updates `delivery_status = "posted"` with `posted_message_id`.
  - Simulate ambiguous `TimeoutError` during `destination.send`: assert item is marked `delivery_status = "interrupted"` and NOT blindly re-posted on the next poll.
  - Simulate HTTP fetch failure on source 1 while source 2 succeeds: assert source 1 does NOT advance `last_checked_at` (records `last_error` instead) and source 2 still polls cleanly.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_stage5_durability_migrations.py -k ai_updates -v`
- [ ] **Step 3: Implement `ai_updates/repository.py` and `ai_updates/cog.py` fixes**
- [ ] **Step 4: Run focused tests and `scripts/verify.py`**

---

### Task 4 (5D): Moderation Intent-First Audit Durability & Live Permission Recheck

**Files:**
- Modify: `src/marwie_bot/features/moderation/{repository,service,cog}.py`
- Modify: `tests/test_stage5_durability_migrations.py`

**Interfaces:**
- Uses `shared/authorization.py` (`require_member_permissions`, `require_bot_permissions`) inside `_ready_member_action` and `unban` right before Discord mutations execute.
- Intent-first durability: persists `ModerationCase` with `delivery_status = "pending"` BEFORE calling Discord `timeout`/`kick`/`ban`/`unban`, then marks `delivery_status = "applied"` on success or `"failed"` on Discord error so a crash right after a Discord ban always leaves a durable audit record (and analytics counts only `delivery_status = 'applied'`).

- [ ] **Step 1: Write failing tests in `tests/test_stage5_durability_migrations.py`**
  - Simulate a moderator losing `ban_members` or `moderate_members` before execution: assert `PermissionDeniedError` prevents the Discord call and creates zero case rows.
  - Simulate crash / failure after `member.timeout(...)` succeeds before finalization: assert the durable `"pending"` audit row already exists in `moderation_cases` with operator-critical `MODERATION_AUDIT_FINALIZE_FAILED` log; simulate Discord `Forbidden` error and assert the case transitions cleanly to `"failed"` (excluded from applied analytics counts).
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_stage5_durability_migrations.py -k moderation -v`
- [ ] **Step 3: Implement intent-first moderation audit durability and live permission rechecks**
- [ ] **Step 4: Run focused tests and `scripts/verify.py`**

---

### Task 5 (5E): Tickets, Voice, Showcase, Coworking Cleanup + Full Explicit-Session `PageSaveExecutor` & Remove Ambient `_ManagedAsyncSession`

**Files:**
- Modify: `src/marwie_bot/features/tickets/{repository,service,views,cog}.py`
- Modify: `src/marwie_bot/features/voice/cog.py`
- Modify: `src/marwie_bot/features/showcase/{repository,cog}.py`
- Modify: `src/marwie_bot/features/coworking/{repository,cog}.py`
- Modify: `src/marwie_bot/features/control_plane/{executor,page_save_executor}.py`
- Modify: `src/marwie_bot/features/quizzes/repository.py` and `src/marwie_bot/features/ai_updates/repository.py` (optional `session: AsyncSession | None = None` for Control page saves)
- Modify: `src/marwie_bot/db/session.py`
- Modify: `tests/test_control_stage3_reconciliation.py` (update old `database.transaction` assertion to `database.unit_of_work`)
- Modify: `tests/test_architecture_contracts.py`
- Modify: `tests/test_stage5_durability_migrations.py`

**Interfaces:**
- Produces:
  - `TicketPanelView(on_open=...)`, `TicketControlsView(on_claim=..., on_close=..., on_reopen=...)`, `TicketTypeView(types, on_select=...)` with zero `get_cog(...)` lookups; single active ticket per `(guild_id, opener_id)` guarded via per-`(guild_id, opener_id)` lock BEFORE channel creation AND inside `reopen_ticket`!
  - Showcase reserves `ShowcaseSpotlight(posted_message_id=None)` under `uq_showcase_spotlights_guild_thread` BEFORE calling `destination.send(...)`, attaching `posted_message_id` after send so concurrent runs cannot double-spotlight!
  - `PageSaveExecutor` resolves Discord actors BEFORE opening `unit_of_work`, checks `page_revision` cleanly inside a per-guild save lock against concurrent edits, runs all DB-only actions (`resources`, `features`, `tickets`, `quizzes`, `ai_sources`) through explicit `session` inside `async with database.unit_of_work() as session:`, and syncs `SET_QUIZ_SCHEDULE` resets with `guild_job_state`!
  - `Database` in `src/marwie_bot/db/session.py` deletes `_ManagedAsyncSession`, `_ambient_session`, and `_rob_defer_commit` completely (retaining `session()`, `read_session()`, and `unit_of_work()`).

- [ ] **Step 1: Write failing tests in `tests/test_stage5_durability_migrations.py`**
  - **Ticket transcript honesty & single-active-ticket race:** Close a ticket when `TICKET_LOGS` is missing/fails -> honest warning; attempt concurrent `create_ticket` or `reopen_ticket` when user already has an active ticket -> blocked cleanly.
  - **Ticket view injection:** Assert `TicketPanelView`, `TicketControlsView`, `TicketTypeView` invoke injected callbacks without `get_cog`.
  - **Voice mute guard:** Emit `VoiceCog.on_voice_state_update` with `before.channel is after.channel` -> zero DB/config calls.
  - **Showcase reservation, isolation & checkpoint:** Assert thread is reserved in DB before `destination.send(...)`, concurrent spotlight attempts do not double-post, `weekly_loop` persists `showcase.weekly_spotlight` in `guild_job_state`, and guild 1 error is isolated from guild 2.
  - **Pomodoro outcome tracking:** Assert completed timer records `completed_at` and `delivery_status = "sent"` (or `"failed"` on `discord.HTTPException`).
  - **Explicit `PageSaveExecutor` rollback & concurrency:** Verify `tests/test_control_page_save_atomicity.py` and `tests/test_control_stage3_reconciliation.py` pass cleanly using explicit `unit_of_work(session)` across resources, features, tickets, quizzes, and AI sources with `_ManagedAsyncSession` completely deleted.
- [ ] **Step 2: Run focused tests and verify failure**
- [ ] **Step 3: Implement all Task 5 changes and delete `_ManagedAsyncSession` / `_rob_defer_commit`**
- [ ] **Step 4: Set ALL legacy anti-pattern ratchet allowlists in `tests/test_architecture_contracts.py` to `frozenset()`**
- [ ] **Step 5: Run Stage 5 full verification gate**
  - Run: `.venv/bin/python scripts/verify.py`
  - Update `docs/superpowers/plans/2026-11-19-critical-path.md` marking Stage 5 `[x]`.
