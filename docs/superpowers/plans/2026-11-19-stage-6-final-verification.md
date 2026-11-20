# Stage 6 Implementation Plan: Final Verification, Upgrade Parity, and Independent Audit

> **For agentic workers:** No new features are added in Stage 6. Only verification, upgrade-safety proofs, independent GPT-6.2 Sol High final code review, and fixing any real bugs uncovered by that review. Never touch `./data/marwie.db`, never commit or push, and never restart the live macOS LaunchAgent unless the owner explicitly asks.

Date: 2026-11-19
Status: locked (critiqued by GPT-6.2 Sol High; ready for Stage Orchestrator execution)
Critical path: `docs/superpowers/plans/2026-11-19-critical-path.md`
Depends on: Stages 0 through 5 complete
Specs:
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`

**Goal:** Prove end-to-end correctness, clean upgrade and cascade-safe downgrade parity from production revision `20260909_0007` through `20261119_0011`, cross-runtime Node Control consumer compatibility under `TZ=UTC` and `TZ=Asia/Manila`, optional PostgreSQL upsert/rollback verification when configured, zero architectural violations, and pass an independent final adversarial audit before handing back to the owner.

**Tech Stack:** Python 3.12, SQLite 3.53+, Alembic, pytest, ruff, mypy, `scripts/verify.py`.

## Global Constraints

- Never modify or run migrations against `./data/marwie.db`.
- If testing upgrade compatibility against existing production schema/data layout, copy the schema or construct a dedicated revision `20260909_0007` fixture inside `tmp_path`.
- Run every verification command fresh after the final edit (per `verification-before-completion`).
- Keep `main` bot-only; verify `git status` shows zero unintended edits under `api/`, `docs-site/`, or `web-tests/`.

---

## Tasks

### Task 1: Full Multi-Migration Upgrade & Downgrade Round-Trip Verification

**Files:**
- Verify / extend: `tests/test_db_foundations.py`

- [ ] **Step 1: Verify full Alembic upgrade chain on isolated temp SQLite database**
  - Upgrade temp DB to `20260909_0007`.
  - Seed realistic multi-guild records (including tickets with open/close/reopen events, legacy second-precision timestamps, quiz answers, moderation cases, reputation totals, AI sources, control snapshots/actions, and an orphan `guild_id` row not yet in `guilds`).
  - Upgrade to `head` (`20261119_0011`).
  - Verify `PRAGMA foreign_key_check` returns zero violations across the entire database.
  - Verify all existing seeded records remain intact, `AnalyticsService.dashboard()` returns exact expected totals and ranges, and `downgrade` -> `upgrade` cleanly succeeds on a separate temp DB while retaining all seeded child `quiz_answers` IDs.
  - Run `tests/fixtures/analytics_v2_snapshot.json` through the real Node Control consumer (`docs-site/control-analytics.js` read-only via `node`) under BOTH `TZ=UTC` and `TZ=Asia/Manila` to verify cross-runtime parsing and rendering.
  - Run PostgreSQL upsert and rollback parity tests whenever `TEST_POSTGRES_URL` is configured.

---

### Task 2: Complete Verification Suite Execution

- [ ] **Step 1: Run `.venv/bin/python scripts/verify.py`**
  - Confirm exit code 0 across all 7 gates:
    1. Full `pytest` (all existing + new unit, integration, concurrency, and architecture contract tests)
    2. `TZ=Asia/Manila` timezone boundary test pass
    3. `ruff check .` (expanded agentic-era rules, zero violations)
    4. `ruff format --check .` (zero unformatted files)
    5. `mypy src tests` (zero errors)
    6. `python -m compileall -q src tests migrations main.py`
    7. Clean temp-DB `alembic upgrade head` (zero touches to `./data/marwie.db`)
- [ ] **Step 2: Verify branch cleanliness**
  - Run `git status --short` and `git diff --stat`.
  - Confirm zero unintended changes in `api/`, `docs-site/`, `web-tests/`, or `./data/marwie.db`.

---

### Task 3: Independent Final Code Review by GPT-6.2 Sol High

- [ ] **Step 1: Dispatch GPT-6.2 Sol High (`delegate_task`, `codex` / `gpt-6.2-sol` / `high`) to review the full diff against the approved specs and `AGENTS.md`**
- [ ] **Step 2: Triage every finding**
  - Fix any genuine bug, race condition, migration edge case, or spec mismatch immediately via TDD.
  - Decline scope-creep suggestions with explicit justification.
- [ ] **Step 3: Re-run `.venv/bin/python scripts/verify.py` after any final fix**
  - Confirm fresh exit code 0 with zero skipped checks.

---

### Task 4: Critical Path Closure and Operations Handoff

**Files:**
- Modify: `docs/superpowers/plans/2026-11-19-critical-path.md`

- [ ] **Step 1: Mark Stage 6 `[x]` in `docs/superpowers/plans/2026-11-19-critical-path.md`**
- [ ] **Step 2: Deliver concise final Operations Report to the owner**
  - Plain language summary of what changed across Stages 0 through 6.
  - Exact verification commands and actual results.
  - Explicit next-step checklist for the owner (reviewing git diff, committing when ready, backing up `./data/marwie.db` before restarting the local macOS LaunchAgent, and optional follow-up PR on `web/rob-bot-site-production` to adopt the `schema_version: 2` per-metric charts).
