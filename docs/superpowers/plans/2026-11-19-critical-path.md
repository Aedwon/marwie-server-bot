# Critical Path: Foundations, Data Collection, and Data Display

Date: 2026-11-19
Status: completed
Specs:
- Human overview: `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- Agent normative spec: `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`
Decisions: `docs/superpowers/decisions/2026-11-19-foundations-data-and-display.md`

## Operating Principles

- **Layered orchestration (standing policy in `SUBAGENTS.md`):**
  - **Operations Manager (main thread, Gemini 4 Neon XHigh):** owns specs, plans, rulings, critical path, and reviewing stage reports; does zero implementation directly.
  - **Stage Orchestrators (`antigravity / gemini-4-neon`, `thought_level: "high"`):** one orchestrator per stage; delegates tasks to Implementors and Bulk workers, verifies every result, and reports concise pass/fail summaries upstream.
  - **Implementors (`antigravity / gemini-4-hydrogen`, `thought_level: "high"`):** write code, migrations, tests, and command docs task by task.
  - **Bulk (`antigravity / gemini-3.8-flash`, `thought_level: "medium"`):** run verification suites, mechanical edits, broad file reads/crawling (always verified; never used for design, debugging, or security).
  - **Cross-vendor Audits (outside the chain, sequential only):** `codex / gpt-6.2-sol` (`reasoningEffort: "high"`) for plan critiques; `codex / gpt-6.2-astra` / `gpt-6-astra` rarely for final adversarial audits. Never used to implement or fix.
- **Right-sized for reality:** One 1,700-member community with low activity on local macOS SQLite (with PostgreSQL portability preserved). Avoid heavyweight queues, external brokers, image renderers, or premature abstractions.
- **Root causes over workarounds:** Eliminate ambient `ContextVar` transactions, unconfigured SQLite PRAGMAs, cross-cog private calls, confirmation check bypasses, mutable `closed_at` analytics, and silent AI feed dedupe drops cleanly.
- **Top-down planning first:** All stage plans (Stages 0 through 6) are written and critiqued by GPT-6.2 Sol High BEFORE any source code changes begin.
- **One stage at a time:** Each stage executes via its Stage Orchestrator using TDD and passes full mechanical verification (`scripts/verify.py`) before the next stage starts.
- **Live DB safety:** `./data/marwie.db` is the live local production database. All tests and migration checks MUST run against isolated temp databases, never `./data/marwie.db`.
- **Branch discipline:** All work here lives on `main` (Discord bot runtime). Website UI changes for `web/rob-bot-site-production` stay decoupled behind the versioned `schema_version: 2` JSON contract and golden fixtures.

## Dependency Graph

```mermaid
flowchart LR
    S0["Stage 0\nHarness, Linters,\nArch Contracts"] --> S1["Stage 1\nDB Parity, UoW,\nBotRuntime, Config"]
    S1 --> S2["Stage 2\nAnalytics Read Model,\nTicket Slice, Export v2"]
    S2 --> S3["Stage 3\nPassive Telemetry\nHourly/Daily + Coverage"]
    S2 --> S4["Stage 4\nDiscord Display\nRenderers & Views"]
    S3 --> S4
    S1 --> S5["Stage 5\nRisk-Ordered Feature\nMigrations & Cleanup"]
    S4 --> S5
    S4 --> S6["Stage 6\nFinal Verification\n& Sol High Review"]
    S5 --> S6
```

## Stage Sequence

### Stage 0: Engineering Guardrails, Linters, and Verification Harness
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green; `docs/superpowers/plans/2026-11-19-stage-0-1-foundations.md`)
- **Why first:** Every subsequent edit must run under strict linting, strict typing, safe temp-DB migrations, and automated architectural contract tests so no agent can introduce regressions or touch live `./data/marwie.db`.
- **Delivers:**
  - Fix `pyproject.toml` (`pythonpath = [".", "src"]`, expanded Ruff lint rules tuned cleanly: `E, F, I, B, UP, SIM, RUF, ASYNC, DTZ, PIE, PT, T20`, strict mypy).
  - Fix `alembic.ini` (`path_separator = os`) and `migrations/env.py` (central ORM registry `marwie_bot.db.registry`, SQLite `foreign_keys=ON` + `busy_timeout=5000` before `BEGIN`, safe `DATABASE_URL` precedence that protects direct programmatic Alembic fixtures and never mutates `./data/marwie.db`).
  - Create `tests/test_architecture_contracts.py` enforcing: fresh-interpreter ORM model registration, zero SQLAlchemy imports in cogs/views/renderers, Alembic-vs-ORM schema parity on a clean temp DB, command manual parity with `docs/commands.md`, and shrinking anti-pattern ratchets.
  - Create `scripts/verify.py` single verification entry point.
- **Unlocks:** Safe, mechanically verified implementation across Stages 1 through 5.

### Stage 1: Core Database, Transaction, and Runtime Foundations
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green; `docs/superpowers/plans/2026-11-19-stage-0-1-foundations.md`)
- **Depends on:** Stage 0
- **Why second:** Data collection and feature migrations all depend on explicit transactions, SQLite FK/WAL/busy_timeout, canonical UTC timestamps compatible with local Control Node, typed atomic config separated from operational job state, approval-time permission rechecks, and shared runtime services with safe shutdown order.
- **Delivers:**
  - `src/marwie_bot/db/types.py` (`UTCDateTime` storing `YYYY-MM-DD HH:MM:SS.ffffff` on SQLite matching SQLAlchemy + local Node Control, `TIMESTAMPTZ` on Postgres, `format_rfc3339_utc` for JSON exports) and `src/marwie_bot/db/helpers.py` (`ensure_guild`).
  - SQLite PRAGMAs set before `BEGIN` (`foreign_keys=ON`, `busy_timeout=5000`, `journal_mode=WAL` + `synchronous=NORMAL` on writable file DBs; `query_only=ON` preserved for cutover read-only) + fix legacy test fixtures violating real FKs + optional `TEST_POSTGRES_URL` parity suite.
  - Explicit `Database.read_session()` and `Database.unit_of_work()`.
  - Online-only Alembic migration `20261119_0008_foundations_indexes_job_state.py`: backfill missing `guilds` rows, verify `PRAGMA foreign_key_check`, add 8 composite hot-path indexes, add `guild_job_state` table, append `.000000` to legacy 19-char SQLite `YYYY-MM-DD HH:MM:SS` timestamps while preserving existing microseconds, plus consistent-backup upgrade rehearsal.
  - Typed feature setting schemas (`src/marwie_bot/features/configuration/schemas.py`), atomic `patch_config` (handling first-row creation and concurrent patches; no unsafe Stage 1 transaction cache), and `JobStateRepository`.
  - `BotRuntime` composition root (`src/marwie_bot/runtime.py`) wired into `MarwieBot.setup_hook()` and consumed by all extension `setup(bot)` hooks (including `AIUpdatesCog`), plus fixed `MarwieBot.close()` shutdown ordering (unload cogs/workers before disposing DB).
  - Unified error taxonomy (`src/marwie_bot/shared/errors.py`), live authorization helper (`src/marwie_bot/shared/authorization.py`, `require_all=True`), approval-time re-execution of original `command.checks` in `CommandConfirmationView.approve()`, and dialect-safe conditional `claim_next` in fresh retry transactions with stale-claim visibility.
- **Unlocks:** All analytics queries, telemetry writes, and atomic feature workflows.

### Stage 2: Authoritative Analytics Read Model, Ticket Slice, and Control Export v2
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green; `docs/superpowers/plans/2026-11-19-stage-2-analytics-and-export.md`)
- **Depends on:** Stage 1
- **Why third:** Proves the entire query -> render -> export vertical slice on real existing business data (starting with fixing ticket closure/reopen accuracy) before adding any new passive listeners.
- **Delivers:**
  - `src/marwie_bot/features/analytics/models.py` (`RangeReport`, `MetricBucket`, `RatioValue`, `CoverageSummary`).
  - `src/marwie_bot/features/analytics/repository.py` + upgraded `AnalyticsService` / `AnalyticsQueryService`: event-based ticket counts (`ticket_events` opened/closed/reopened + distinct closed + backlog + median close seconds), exact numerator/denominator quiz accuracy, published-only anonymous counts (zero `user_id` access), moderation & reputation breakdowns, UTC bucket series for `1d`, `3d`, `7d`, `2w`, `1m`, `all`.
  - Shared `src/marwie_bot/shared/formatting.py` (safe truncation, timestamps, durations, sparklines, `PaginatedEmbedView`) and `src/marwie_bot/features/analytics/render.py`.
  - Weekly analytics checkpoint moved to `guild_job_state` with per-guild fault isolation.
  - Backward-compatible `schema_version: 2` analytics payload published by `ControlPlaneCog._refresh_snapshot`, verified with `page_revisions` isolation and golden JSON fixture tests under `TZ=Asia/Manila`.
- **Unlocks:** Rich Discord display and future web Control v2 charts without branch coupling.

### Stage 3: Privacy-Bounded Passive Guild Telemetry
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green; `docs/superpowers/plans/2026-11-19-stage-3-passive-telemetry.md`)
- **Depends on:** Stage 2
- **Why fourth:** Keeps passive collection cleanly layered on top of proven `unit_of_work`, WAL/busy_timeout, cached config, `guild_job_state`, and `RangeReport` coverage plumbing.
- **Delivers:**
  - Alembic migration `20261119_0010_passive_guild_telemetry.py`: `guild_activity_hourly`, `guild_activity_daily`, `telemetry_coverage`.
  - `TelemetryCollector` + `TelemetryWriter` (15s batched atomic upserts, bounded cap, retry budget, drop accounting, `on_ready` downtime gap detection + transient voice seeding, 90d hourly -> 365d daily rollup & pruning).
  - Default-deny channel privacy filter (opt-in per guild, never reading message content, never storing `user_id`, excluding private/staff/ticket/anonymous/log channels).
  - Early `before.channel == after.channel` guard on voice events.
  - Integration into `AnalyticsQueryService` distinguishing `None` (unavailable), `0` (measured zero), and `partial` (gaps/drops).
- **Unlocks:** Full community activity trends in `/analytics` and Control export.

### Stage 4: Upgraded Discord Display Layer
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green; `docs/superpowers/plans/2026-11-19-stage-4-discord-display.md`)
- **Depends on:** Stages 2 and 3
- **Why fifth:** Once both authoritative business facts and passive guild telemetry exist in `RangeReport`, all Discord data displays can be upgraded cleanly on pure `render.py` builders and `PaginatedEmbedView`.
- **Delivers:**
  - Interactive `/analytics [range]` with invoker-bound range buttons (`1d`, `3d`, `7d`, `2w`, `1m`, `All`), category tabs (`Overview`, `Operations`, `Community`, `Activity`), sparklines, and coverage footer.
  - Pure `reputation/render.py`: tie-consistent competition ranking across `/rank`, `/profile`, and paginated `/leaderboard`; distinct compact `/rank` card vs detailed `/profile`.
  - Pure `moderation/render.py`: paginated `/history` (no 10-case hard cap).
  - Pure `configuration/render.py`: `/setup status` displaying both resources (with stale flags) and feature flags/overrides.
  - Updated `docs/commands.md` verified by automated command manual parity tests.
- **Unlocks:** Polished, consistent, testable operator and member UX in Discord.

### Stage 5: Risk-Ordered Feature Migrations and Anti-Pattern Eradication
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green; `docs/superpowers/plans/2026-11-19-stage-5-feature-migrations.md`)
- **Depends on:** Stage 1 (and Stage 4 for shared renderers)
- **Why sixth:** Eliminates every remaining legacy anti-pattern in strict risk order without stalling the core data/display improvements.
- **Delivers:**
  1. **Reputation & Role Sync (5A, before Quizzes):** Atomic SQL upsert on `reputation_totals` + race-safe cooldown serialization; extract shared `ReputationRoleSyncService` (removing `get_cog("ReputationCog")._sync_roles`).
  2. **Quizzes (5B):** Single `unit_of_work` for `quiz_answers` + atomic reputation points; `result_posted_at` migration for restart-safe close announcements; `last_posted_at` in `guild_job_state`; injected `QuizAnswerView` callback.
  3. **AI Updates (5C):** `delivery_status` + `last_error` migration separating delivery from dedupe; `last_checked_at` updated only on successful fetch; per-source fault isolation.
  4. **Moderation (5D):** Audit durability for `/timeout`, `/kick`, `/ban`, `/unban`; live permission/hierarchy recheck right before execution.
  5. **Tickets, Voice, Showcase, Coworking, Anonymous, Control (5E):** Injected callbacks replacing `get_cog("TicketsCog")` in `tickets/views.py`; honest transcript-log status; Showcase `last_posted_at` in `guild_job_state` + per-guild fault isolation + unique `(guild_id, thread_id)`; Pomodoro `completed_at`/`delivery_status`; migrate `PageSaveExecutor` to explicit `unit_of_work(session)` and delete `_ManagedAsyncSession` ambient `_rob_defer_commit`.
  6. **Zero-ratchet lock:** Set all legacy anti-pattern allowlists in `tests/test_architecture_contracts.py` to empty.
- **Unlocks:** Uniform, clean, anti-pattern-free codebase across every feature.

### Stage 6: Final End-to-End Verification and Independent Code Review
- **Status:** `[x]` Completed and verified via `scripts/verify.py` (all 7 gates green, multi-round GPT-6.2 Sol High adversarial audits resolved; `docs/superpowers/plans/2026-11-19-stage-6-final-verification.md`)
- **Depends on:** All prior stages
- **Delivers:**
  - Full `scripts/verify.py` green pass + upgrade test against an isolated copy of production revision `20260909_0007`.
  - Independent code review by GPT-6.2 Sol High on the final diff.
  - Final operations report summarizing what changed, verification output, and safe deployment/restart instructions (never restarting the live LaunchAgent or pushing without explicit owner instruction).

## Explicitly Out of Scope (Anti-Scope-Creep Guardrails)

- No changes to `web/rob-bot-site-production` files (`api/`, `docs-site/`, `web-tests/`) during this `main` rollout.
- No PNG/matplotlib/Pillow chart rendering in Discord.
- No enabling Discord privileged intents (`members`, `presences`, or requiring `message_content` for analytics).
- No per-user passive message or voice behavioral tracking.
- No semantic `/ask-community` RAG work.
- No hosted Vercel/Neon telemetry push worker.
- No committing, pushing, or restarting the live macOS LaunchAgent unless explicitly requested by the owner.
