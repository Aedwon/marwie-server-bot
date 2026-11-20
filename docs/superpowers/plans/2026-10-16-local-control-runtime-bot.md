# Local Control Runtime Bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Mac-hosted Rob-bot a real always-on Control worker that drains local SQLite actions and keeps snapshots fresh without changing hosted webhook rollback behavior.

**Architecture:** Add explicit `CONTROL_WORKER_MODE` configuration with `webhook` as the backward-compatible default and `always_on` for local production. In `always_on` mode, `ControlPlaneCog` owns one cancellable background loop: it checks the durable queue about once per second and, when 60 seconds have elapsed, refreshes connected-guild snapshots in the same loop. Existing drain locking, action execution, permission checks, startup recovery and post-action refresh remain authoritative.

**Tech Stack:** Python 3.12+, discord.py, asyncio, Pydantic Settings, SQLAlchemy, pytest/pytest-asyncio, Ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-10-16-local-control-runtime.md`

## Global Constraints

- Bot changes belong only to the `main` production line.
- Preserve the unrelated `.visual-companion/` files exactly.
- `CONTROL_WORKER_MODE` supports only `webhook` and `always_on`; absent configuration behaves as `webhook`.
- The recurring Control loop runs only in `always_on` mode.
- Never run Control background work when `ENABLE_BACKGROUND_TASKS=false`; existing `CUTOVER_READ_ONLY` already forces that setting off in `MarwieBot`.
- Preserve existing `_drain_lock`, live actor permission checks, action idempotency, fresh-state mutation gating and post-action snapshot refresh.
- Empty queue polls are reads only and must not emit per-poll logs.
- Vercel/Neon/webhook rollback behavior remains supported.
- No schema change is authorized.
- Do not commit or push unless separately authorized.

## Review Focus

- Missing/invalid worker mode defaults safely to webhook or fails validation. Task 1 tests this.
- Webhook rollback must create no recurring local Control loop. Task 2 tests this.
- Background tasks disabled, including cutover read-only, must create no recurring Control work. Task 2 tests this.
- An unexpected queue or heartbeat exception must be logged and the loop must continue after a bounded delay. Task 2 tests this.
- Cog unload/reload must cancel the single owned task so duplicate loops cannot survive. Task 2 tests this.

---

### Task 1: Explicit Control worker mode

**Files:**
- Modify: `src/marwie_bot/config/settings.py`
- Modify: `.env.example`
- Create: `tests/test_control_local_worker.py`

**Interfaces:**
- Produces: `Settings.control_worker_mode: Literal["webhook", "always_on"] = "webhook"`.

- [ ] **Step 1: Write failing settings tests**

Assert that settings default to `webhook`, accept `CONTROL_WORKER_MODE=always_on`, and reject unsupported values.

- [ ] **Step 2: Verify RED**

Run: `pytest tests/test_control_local_worker.py -q`
Expected: FAIL because the setting does not exist.

- [ ] **Step 3: Implement the setting**

Add the typed setting and document `CONTROL_WORKER_MODE=webhook` in `.env.example`. Do not infer mode from database URL or webhook presence.

- [ ] **Step 4: Verify GREEN**

Run: `pytest tests/test_control_local_worker.py -q`
Expected: PASS.

---

### Task 2: One always-on Control loop

**Files:**
- Modify: `src/marwie_bot/features/control_plane/cog.py`
- Modify: `tests/test_control_local_worker.py`
- Modify: `tests/test_control_wake_cleanup.py` only if the new setting must be populated in existing fixtures.

**Interfaces:**
- Consumes: `Settings.control_worker_mode`.
- Produces: one owned `ControlPlaneCog._control_worker_loop() -> None` task.
- Preserves: `_drain_actions() -> int` and `_drain_lock`.

- [ ] **Step 1: Write failing lifecycle and behavior tests**

Cover all of these in focused tests:
- `always_on` starts exactly one recurring loop after initial startup work;
- `webhook` starts no recurring loop;
- `enable_background_tasks=False` starts none;
- each normal iteration drains queued actions;
- heartbeat refreshes every connected guild when 60 seconds are due, not on every one-second iteration;
- one guild snapshot failure does not prevent the remaining guilds from refreshing;
- an unexpected drain/heartbeat exception is logged and a later iteration still runs;
- empty polls do not generate per-poll logs;
- repeated `on_ready` does not create a duplicate loop;
- `cog_unload()` cancels the owned task.

Use patched sleep/monotonic-time primitives so tests do not wait real seconds.

- [ ] **Step 2: Verify RED**

Run: `pytest tests/test_control_local_worker.py tests/test_control_wake_cleanup.py -q`
Expected: FAIL because the recurring loop does not exist.

- [ ] **Step 3: Implement the minimum single-loop worker**

After `_initialize_ready()` finishes notification-view registration, startup queue recovery and initial snapshots, start one task only when mode is `always_on`. The loop calls `_drain_actions()`, refreshes all connected guild snapshots when the 60-second monotonic heartbeat deadline is due, then sleeps about one second. Isolate per-guild heartbeat failures. Catch unexpected iteration failures, log context, sleep before retrying, and continue. Keep the existing Discord webhook listener for `webhook` mode.

- [ ] **Step 4: Add clean shutdown**

Implement `cog_unload()` to cancel and clear the one owned Control task. Do not add a second heartbeat task.

- [ ] **Step 5: Verify GREEN**

Run: `pytest tests/test_control_local_worker.py tests/test_control_wake_cleanup.py -q`
Expected: PASS.

---

### Task 3: Bot verification and local runtime readiness

**Files:**
- Modify: `docs/operations/local-bot-hosting.md` only if the existing runbook needs the new non-secret worker-mode setting documented.
- No secret production file is committed.

- [ ] **Step 1: Run focused Control regression tests**

Run: `pytest tests/test_control_local_worker.py tests/test_control_wake_cleanup.py tests/test_control_plane_repository.py tests/test_control_plane_validation.py -q`
Expected: PASS.

- [ ] **Step 2: Run normal Python gates**

Run separately: `pytest`, `ruff check .`, `ruff format --check .`, `mypy src tests`, and `python -m compileall -q src tests migrations tools main.py`.
Expected: all exit 0; report any pre-existing unrelated failure instead of widening scope.

- [ ] **Step 3: Verify scope**

Run: `git diff --check` and `git status --short`.
Expected: only approved Control runtime docs/config/tests/source plus pre-existing unrelated files.

- [ ] **Step 4: Prepare local activation**

After the web plan is also green, set the non-secret `CONTROL_WORKER_MODE=always_on` in the external bot production env without printing other env values. Service restart remains an explicit operator `launchctl` step. Hosted rollback remains `webhook`.
