# Stage 0 & Stage 1 Implementation Plan: Guardrails and Core Foundations

> **For agentic workers:** Execute tasks strictly in order using TDD (write failing test -> confirm expected failure -> write smallest passing implementation -> run focused tests -> run verification gates). Never run `alembic upgrade head` against `./data/marwie.db`.

Date: 2026-11-19
Status: locked (critiqued by GPT-6.2 Sol High; ready for Stage Orchestrator execution)
Critical path: `docs/superpowers/plans/2026-11-19-critical-path.md`
Specs:
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`
Decisions: `docs/superpowers/decisions/2026-11-19-foundations-data-and-display.md`

**Goal:** Establish mechanical agentic-era engineering guardrails (linters, fresh-interpreter architecture contract tests, unified safe verification) and core bot foundations (ORM registry, SQLite FK/WAL/busy_timeout + Postgres parity, canonical `UTCDateTime`, explicit `unit_of_work`, `guild_job_state`, typed atomic config without unsafe transaction caching, conditional Control queue claiming, approval-time command check re-execution + unified errors, and `BotRuntime` composition root with safe shutdown ordering).

**Architecture:** All shared persistence, configuration, and domain services are constructed once in `BotRuntime` during `MarwieBot.setup_hook()`. Repositories accept an optional explicit `AsyncSession` so workflows own transaction boundaries directly without relying on ambient `ContextVar` deferral. SQLite connections set `PRAGMA foreign_keys=ON` and `PRAGMA busy_timeout=5000` before transactions begin (plus WAL mode on writable file DBs), and `UTCDateTime` stores fixed-precision space-separated UTC strings (`YYYY-MM-DD HH:MM:SS.ffffff`) matching both SQLAlchemy `DateTime` and the local Control Node SQLite adapter.

**Tech Stack:** Python 3.12, discord.py 2.6, SQLAlchemy 2.0 async, Alembic 1.16, aiosqlite, asyncpg, Pydantic Settings, pytest, ruff, mypy.

## Global Constraints

- Preserve all uncommitted local-control-runtime work (`CONTROL_WORKER_MODE=always_on`, `tests/test_control_local_worker.py`).
- Never touch or run migrations against `./data/marwie.db` (live production database).
- Keep all code portable between SQLite and PostgreSQL.
- Keep `main` bot-only; do not modify `api/`, `docs-site/`, or `web-tests/`.
- Do not commit or push unless explicitly requested by the owner.
- All prose follows `AGENTS.md` (plain language, no em dashes, use `instead of` for contrasts).

---

## File Table

| Path | Action | Purpose |
| --- | --- | --- |
| `pyproject.toml` | modify | Add `"."` to pytest `pythonpath`; expand Ruff rules (`SIM, RUF, ASYNC, DTZ, PIE, PT, T20`) with per-file CLI print allowances |
| `alembic.ini` | modify | Add `path_separator = os` to eliminate Alembic deprecation warnings |
| `src/marwie_bot/db/registry.py` | create | Centralized ORM model import registry so `Base.metadata` always includes every table |
| `src/marwie_bot/db/migrations.py` | modify | Pass explicit DB URL via `config.attributes["explicit_database_url"]` so ambient `DATABASE_URL` cannot override programmatic test upgrades |
| `migrations/env.py` | modify | Import `marwie_bot.db.registry` and honor `explicit_database_url` -> `-x url` -> `DATABASE_URL` -> `alembic.ini` |
| `tests/test_architecture_contracts.py` | create | Mechanical checks: ORM registry completeness, Alembic-vs-ORM schema parity, zero SQLAlchemy in cogs/views/renderers, `docs/commands.md` parity, shrinking anti-pattern ratchets |
| `scripts/verify.py` | create | Single verification runner executing pytest, `TZ=Asia/Manila` suite, ruff check/format, mypy, compileall, and temp-DB `alembic upgrade head` |
| `src/marwie_bot/db/types.py` | create | Canonical `UTCDateTime` SQLAlchemy TypeDecorator (`YYYY-MM-DD HH:MM:SS.ffffff` on SQLite, `TIMESTAMPTZ` on Postgres), `utc_now()`, `ensure_utc()`, `format_rfc3339_utc()` |
| `src/marwie_bot/db/helpers.py` | create | Portable idempotent `ensure_guild(session, guild_id)` helper |
| `src/marwie_bot/db/session.py` | modify | Set SQLite `foreign_keys`, `busy_timeout`, `WAL`/`synchronous=NORMAL` PRAGMAs before transactions begin; add `read_session()` and explicit `unit_of_work()` |
| `src/marwie_bot/db/models.py` | modify | Add `GuildJobState` ORM model; declare composite hot-path indexes matching migration `0008` |
| `src/marwie_bot/features/control_plane/models.py` | modify | Declare composite index `ix_control_actions_status_created_id` matching migration `0008` |
| `src/marwie_bot/db/job_state.py` | create | `JobStateRecord`, `JobStateRepository`, `SQLAlchemyJobStateRepository` with optional explicit `session` |
| `migrations/versions/20261119_0008_foundations_indexes_job_state.py` | create | Online-only migration: backfill missing `guilds` rows, verify `PRAGMA foreign_key_check`, create `guild_job_state`, add 8 composite indexes, append `.000000` to legacy 19-char SQLite `YYYY-MM-DD HH:MM:SS` timestamps while preserving existing microseconds |
| `src/marwie_bot/features/configuration/schemas.py` | create | Single source of truth for typed validated feature settings (`ReputationThresholds`, `ReputationConfig`, `QuizFeatureConfig`, `MessageLogsConfig`, `AnonymousQuestionsConfig`, `AnalyticsFeatureConfig`) |
| `src/marwie_bot/features/configuration/repository.py` | modify | Add atomic `patch_config(...)` (handling first-row creation and concurrent patches), optional `session` support, and shared `ensure_guild` usage |
| `src/marwie_bot/features/configuration/service.py` | modify | Route `update_config` through atomic `patch_config`; keep fresh DB reads (defer read-only listener eligibility cache to Stage 3 to prevent deferred-commit rollback or cross-process staleness) |
| `src/marwie_bot/features/reputation/cog.py` | modify | Consume `ReputationThresholds` from `configuration/schemas.py` and shared services from `bot.runtime` |
| `src/marwie_bot/features/control_plane/snapshot.py` | modify | Consume `ReputationThresholds` from `configuration/schemas.py` |
| `src/marwie_bot/features/control_plane/executor.py` | modify | Consume `ReputationThresholds` from `configuration/schemas.py` |
| `src/marwie_bot/features/control_plane/repository.py` | modify | Replace SQLite-unsafe `FOR UPDATE SKIP LOCKED` claim with dialect-safe conditional `UPDATE ... WHERE status='queued'` in fresh retry transactions plus stale-claim inspection helper |
| `src/marwie_bot/shared/errors.py` | modify | Add unified operational error hierarchy (`DomainValidationError`, `PermissionDeniedError`, `ResourceNotConfiguredError`, `ExternalDeliveryError`) |
| `src/marwie_bot/shared/authorization.py` | create | Shared live guild-state authorization and bot-permission verification helpers (`require_all=True` default) |
| `src/marwie_bot/shared/confirmations.py` | modify | Capture and re-run original `command.checks` inside `CommandConfirmationView.approve()` before calling `original_callback` |
| `src/marwie_bot/runtime.py` | create | `BotRuntime` composition root holding single shared instances of DB, settings, clock, config/resources, job state, and domain services |
| `src/marwie_bot/bot.py` | modify | Build `self.runtime` in `setup_hook()`; align `MarwieCommandTree.on_error` with `build_failure_message` + error reference; fix `close()` to unload cogs/workers BEFORE disposing `self.database` |
| `src/marwie_bot/features/*/cog.py` (including `ai_updates/cog.py` and `moderation/compromise_trap.py`) | modify | Read shared services from `bot.runtime` in `setup(bot)` instead of constructing duplicate `ResourceService`/`FeatureConfigService` instances |
| `tests/test_db_foundations.py` | create | Tests for SQLite PRAGMAs, WAL, `UTCDateTime` under `TZ=Asia/Manila`, `unit_of_work` atomicity, `ensure_guild`, `GuildJobState`, and migration `0008` clean + upgrade paths |
| `tests/test_config_foundations.py` | create | Tests for typed schemas, atomic `patch_config` concurrent with `set_enabled`, and shared cache hit/invalidation |
| `tests/test_authorization_and_errors.py` | create | Tests for unified error hierarchy, error-reference formatting, and live permission recheck |
| `tests/test_runtime_composition.py` | create | Tests proving `MarwieBot.setup_hook()` wires shared cached services across all extensions |
| Existing test files with FK-violating fixtures (for example `tests/test_analytics_workflows_wave9.py`) and lint cleanups | modify | Seed valid parent rows for `PRAGMA foreign_keys=ON` and resolve new Ruff rule findings |

---

## Stage 0: Guardrails, Linters, and Verification Harness

### Task 1: Central ORM Registry, Safe `migrations/env.py`, and Tool Config

**Files:**
- Create: `src/marwie_bot/db/registry.py`
- Modify: `migrations/env.py`
- Modify: `src/marwie_bot/db/migrations.py`
- Modify: `alembic.ini`
- Modify: `pyproject.toml`
- Test: `tests/test_database_url.py`

**Interfaces:**
- Produces: `marwie_bot.db.registry.load_all_models() -> None` (and module-level imports registering all ORM tables on `Base.metadata`).
- Produces: `migrations/env.py` URL precedence:
  1. `config.attributes["explicit_database_url"]` (set by `upgrade_database(url)`).
  2. `-x url=...` CLI override.
  3. Programmatic `config.set_main_option("sqlalchemy.url", ...)` whenever it differs from the raw `sqlalchemy.url` stored in the ini file (protecting direct Alembic fixtures such as `tests/test_build_help_cleanup_wave11.py` even when CI sets `DATABASE_URL`).
  4. `os.environ["DATABASE_URL"]` (for CLI `alembic upgrade head` runs).
  5. Raw `sqlalchemy.url` in the config file.
- Produces: SQLite `PRAGMA foreign_keys=ON` and `PRAGMA busy_timeout=5000` set on the migration engine `connect` event (before `BEGIN`) in `migrations/env.py`.

- [ ] **Step 1: Write failing tests in `tests/test_database_url.py`**
  - Add `test_migrations_env_registers_control_plane_models()`: assert `control_actions` and `control_guild_snapshots` exist in `Base.metadata.tables` via a fresh Python subprocess importing `marwie_bot.db.registry`.
  - Add `test_upgrade_database_and_direct_config_ignore_ambient_database_url_env(tmp_path, monkeypatch)`: set `DATABASE_URL` to a separate unused path (`ignored.db`), run BOTH `await upgrade_database(f"sqlite:///{tmp_path / 'target.db'}")` AND a direct `Config("alembic.ini")` + `set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{tmp_path / 'direct.db'}")` off the running loop via `asyncio.to_thread`, and assert `target.db` and `direct.db` upgraded while `ignored.db` was never created.
  - Add `test_alembic_cli_honors_database_url_env_safely(tmp_path)`: write a **disposable temporary `tmp_alembic.ini`** pointing at `tmp_path / "fallback.db"`, then invoke `alembic -c <tmp_alembic.ini> upgrade head` with `DATABASE_URL=sqlite+aiosqlite:///{tmp_path}/cli.db`. On RED, `fallback.db` gets touched instead of `cli.db` (zero risk of touching `./data/marwie.db`). On GREEN, `cli.db` is upgraded to head and `fallback.db` is never created.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/python -m pytest tests/test_database_url.py -v`
  - Expected: FAIL cleanly against disposable temp DBs only.
- [ ] **Step 3: Implement Task 1 changes**
  - Create `src/marwie_bot/db/registry.py` importing `marwie_bot.db.models` and `marwie_bot.features.control_plane.models`.
  - Update `migrations/env.py` to import `marwie_bot.db.registry`, implement the 5-step URL precedence, and attach SQLite `PRAGMA foreign_keys=ON` + `PRAGMA busy_timeout=5000` on `connect` before `BEGIN`.
  - Update `src/marwie_bot/db/migrations.py` to set `config.attributes["explicit_database_url"] = normalized`.
  - Add `path_separator = os` in `alembic.ini`.
  - Update `pyproject.toml`: `pythonpath = [".", "src"]`.
- [ ] **Step 4: Verify Task 1**
  - Run: `.venv/bin/pytest tests/test_database_url.py tests/test_local_hosting.py tests/test_build_help_cleanup_wave11.py -v`
  - Expected: PASS with zero Alembic `path_separator` warnings.

---

### Task 2: Tighten Ruff Rules and Clean Up Existing Lint Findings

**Files:**
- Modify: `pyproject.toml`
- Modify: existing `src/` and `tests/` files flagged by the expanded Ruff rule set (~12 to 15 small targeted fixes, including the `ASYNC240` blocking `Path` call in an async function, `PIE807`, `RUF059`, `SIM*`, `PT*`, `RUF043`)

**Interfaces:**
- Produces: `[tool.ruff.lint]` selecting `["E", "F", "I", "B", "UP", "SIM", "RUF", "ASYNC", "DTZ", "PIE", "PT", "T20"]` with `ignore = ["E501"]` and `[tool.ruff.lint.per-file-ignores]` allowing `T201` in `scripts/*.py` and `tools/*.py`.

- [ ] **Step 1: Update `pyproject.toml` Ruff lint rules and run `.venv/bin/ruff check .`**
  - Confirm exact list of findings across `src/` and `tests/`.
- [ ] **Step 2: Fix every genuine finding cleanly without lazy `# noqa` suppression**
  - Fix the `ASYNC240` blocking path check in async code properly (offload via `asyncio.to_thread` or synchronous helper outside async hot path as appropriate).
  - Fix `SIM*`, `PIE807`, `RUF059`, `RUF043`, `PT011`, `PT018`, and `RUF001` cleanly.
  - Format the approved agent spec markdown (`docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`) with `.venv/bin/ruff format`.
- [ ] **Step 3: Verify Task 2**
  - Run: `.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest -q && .venv/bin/mypy src tests`
  - Expected: All 4 commands exit 0.

---

### Task 3: Automated Architectural Contract Tests

**Files:**
- Create: `tests/test_architecture_contracts.py`

**Interfaces:**
- Produces: automated pytest contract suite enforcing repo architecture mechanically on every run.

- [ ] **Step 1: Write `tests/test_architecture_contracts.py`**
  - `test_all_orm_models_registered_in_db_registry`: runs in a **fresh Python subprocess** (`subprocess.run([sys.executable, "-c", ...])`) so earlier pytest imports cannot mask unregistered models; imports `marwie_bot.db.registry`, snapshots `Base.metadata.tables`, then walks and imports every module under `src/marwie_bot` and asserts zero new ORM tables appear.
  - `test_alembic_head_matches_orm_tables_and_columns(tmp_path)`: runs `upgrade_database` on `tmp_path / "parity.db"` and inspects SQLite `sqlite_master` + `PRAGMA table_info(...)` to assert every table and column in `Base.metadata` exists in the migrated database and no orphaned tables exist outside `alembic_version`.
  - `test_no_sqlalchemy_imports_in_cogs_views_or_renderers`: AST-parses all `src/marwie_bot/features/**/{cog,views,render}.py` files and asserts zero `sqlalchemy` imports.
  - `test_all_slash_commands_documented_in_commands_manual`: instantiates `MarwieBot` with an in-memory SQLite DB and loads all `EXTENSIONS` (no Discord network call, `sync_commands=False`, `enable_background_tasks=False`), walks `bot.tree.walk_commands()`, collects all leaf `app_commands.Command` qualified names, parses `## \`/<name>\`` headings in `docs/commands.md`, and asserts exact set equality!
  - `test_legacy_antipattern_ratchets`: AST/regex checks pinning the exact current legacy sites so zero NEW violations can enter the repo, with ratchets shrinking to empty across Stages 1 to 5:
    - `_DEFAULT_THRESHOLDS` allowed only in `configuration/schemas.py` (initially listing legacy files until Task 7 removes them).
    - `get_cog(` in `views.py` allowed only in `tickets/views.py` and `quizzes/views.py` (removed in Stage 5).
    - `_sync_roles` cross-cog call allowed only in `control_plane/executor.py` (removed in Stage 5).
    - `_rob_defer_commit` allowed only in `db/session.py` (removed in Stage 5).
- [ ] **Step 2: Run and verify `tests/test_architecture_contracts.py`**
  - Run: `.venv/bin/pytest tests/test_architecture_contracts.py -v`
  - Expected: All contract tests PASS (and if `docs/commands.md` or schema parity reveals any real mismatch, fix the root cause immediately!).

---

### Task 4: Unified Safe Verification Runner (`scripts/verify.py`)

**Files:**
- Create: `scripts/verify.py`

**Interfaces:**
- Produces: `.venv/bin/python scripts/verify.py` running all 7 verification gates using an isolated temp directory for Alembic migration verification.

- [ ] **Step 1: Implement `scripts/verify.py`**
  - Executes sequentially using `sys.executable` (the active venv Python):
    1. `pytest`
    2. `TZ=Asia/Manila` pytest on timezone-sensitive test modules (`tests/test_analytics*.py`, `tests/test_control*.py`, `tests/test_database_url.py`, `tests/test_db_foundations.py` if present)
    3. `ruff check .`
    4. `ruff format --check .`
    5. `mypy src tests`
    6. `python -m compileall -q src tests migrations main.py`
    7. Clean temp-DB `alembic upgrade head` inside `tempfile.TemporaryDirectory()` with `DATABASE_URL=sqlite+aiosqlite:///<tmp>/verify.db`
  - Exits non-zero immediately on the first failed gate and prints clear gate summary.
- [ ] **Step 2: Verify `scripts/verify.py`**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: All 7 gates exit 0; `./data/marwie.db` mtime is unchanged by the migration check.

---

## Stage 1: Core Database, Transaction, and Runtime Foundations

### Task 5: `UTCDateTime`, `ensure_guild`, SQLite PRAGMAs, and Explicit `read_session` / `unit_of_work`

**Files:**
- Create: `src/marwie_bot/db/types.py`
- Create: `src/marwie_bot/db/helpers.py`
- Modify: `src/marwie_bot/db/session.py`
- Modify: existing tests with FK-violating synthetic fixtures (discovered immediately once `PRAGMA foreign_keys=ON` activates)
- Create: `tests/test_db_foundations.py`

**Interfaces:**
- Produces:
  - `utc_now() -> datetime`
  - `ensure_utc(value: datetime) -> datetime`
  - `format_rfc3339_utc(value: datetime) -> str` (`YYYY-MM-DDTHH:MM:SS.ffffffZ` for JSON/API outputs)
  - `UTCDateTime(TypeDecorator[datetime])` storing `YYYY-MM-DD HH:MM:SS.ffffff` on SQLite (matching SQLAlchemy `DateTime` and local Node Control's `SQLITE_UTC_TIMESTAMP` regex) and native `TIMESTAMPTZ` on PostgreSQL
  - `async def ensure_guild(session: AsyncSession, guild_id: int) -> None`
  - `Database.read_session() -> AsyncIterator[AsyncSession]`
  - `Database.unit_of_work() -> AsyncIterator[AsyncSession]`

- [ ] **Step 1: Write failing tests in `tests/test_db_foundations.py`**
  - Test `UTCDateTime` writes fixed-precision `YYYY-MM-DD HH:MM:SS.ffffff` on SQLite for bot-owned tables, parses space-separated (`YYYY-MM-DD HH:MM:SS`, `YYYY-MM-DD HH:MM:SS.ffffff`) and ISO `T...Z` inputs into UTC-aware `datetime`, preserves existing microseconds, and compares monotonically at same-second boundaries (`>=` / `<`) against SQLAlchemy `DateTime(timezone=True)` bounds.
  - Test Control shared-table timestamp compatibility: verify `ControlGuildSnapshot.updated_at` and `ControlSession.expires_at` written at matching precision work cleanly with local Control Node's `SQLITE_UTC_TIMESTAMP` regex and same-second `updated_at <= CURRENT_TIMESTAMP` / `expires_at > CURRENT_TIMESTAMP` SQLite queries (preventing same-second `.000000 > ''` write-gate rejection!).
  - Test `Database` on file-backed SQLite sets `isolation_level = None` on `connect` with explicit `BEGIN` on SQLAlchemy `begin` (the official SQLAlchemy async-SQLite transaction recipe), enables `PRAGMA foreign_keys = 1` before `BEGIN`, `PRAGMA busy_timeout = 5000`, `PRAGMA journal_mode = wal`, rejects FK violations (`IntegrityError`), and preserves `PRAGMA query_only = 1` when `read_only=True`.
  - Test `Database.unit_of_work()` commits multi-table writes atomically, rolls back completely on exception (INCLUDING rolling back inner `session.begin_nested()` savepoints cleanly, proving zero savepoint leakage!), and never sets `_ambient_session` (so concurrent tasks opening separate `read_session()`/`unit_of_work()` do not share a session).
  - Test `ensure_guild(session, guild_id)` is idempotent under repeated calls and safe inside `unit_of_work()`.
  - Include an optional `TEST_POSTGRES_URL` pytest mark/fixture exercising the critical migration, `UTCDateTime`, and `unit_of_work` rollback invariants on PostgreSQL whenever `TEST_POSTGRES_URL` is configured.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_db_foundations.py -v`
  - Expected: FAIL (`marwie_bot.db.types` missing).
- [ ] **Step 3: Implement `types.py`, `helpers.py`, and `session.py` upgrades**
  - In `src/marwie_bot/db/session.py`: attach SQLite `connect` listener setting `dbapi_connection.isolation_level = None`, executing `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, `PRAGMA journal_mode=WAL` + `PRAGMA synchronous=NORMAL` (for writable file-backed DBs) BEFORE any transaction begins, keeping `PRAGMA query_only=ON` when `read_only=True`, plus a `begin` listener emitting explicit `BEGIN` so nested savepoints (`begin_nested()`) roll back properly with the outer transaction!
  - In `src/marwie_bot/features/control_plane/repository.py`: ensure `ControlGuildSnapshot.updated_at` writes second-aligned UTC (`datetime.now(UTC).replace(microsecond=0)`) so same-second `updated_at <= CURRENT_TIMESTAMP` in local Node Control (`api/action.js`, `api/page-save.js`) always evaluates True.
  - Add `read_session()` and `unit_of_work()` using `self.session_factory()` directly (no `ContextVar` ambient binding!).
- [ ] **Step 4: Run full pytest suite and fix any legacy test fixtures that violated real FKs**
  - Run: `.venv/bin/pytest -v`
  - For any test failing with `FOREIGN KEY constraint failed` (such as `tests/test_analytics_workflows_wave9.py` inserting `ModerationCase` without `Guild` or `QuizAnswer` without `QuizQuestion`/`QuizSession`), seed valid parent rows so those tests also validate real relational integrity.
- [ ] **Step 5: Verify Task 5**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: PASS.

---

### Task 6: Migration `20261119_0008_foundations_indexes_job_state.py`, `GuildJobState`, and Composite Indexes

**Files:**
- Modify: `src/marwie_bot/db/models.py`
- Modify: `src/marwie_bot/features/control_plane/models.py`
- Create: `src/marwie_bot/db/job_state.py`
- Create: `migrations/versions/20261119_0008_foundations_indexes_job_state.py`
- Modify: `tests/test_db_foundations.py`

**Interfaces:**
- Produces:
  - ORM model `GuildJobState` (`guild_job_state` table, PK `(guild_id, job_key)`).
  - `JobStateRecord(guild_id, job_key, last_run_at, last_success_at, next_run_at, cursor, status, last_error, updated_at)`.
  - `SQLAlchemyJobStateRepository.get(guild_id, job_key, *, session=None)` and `.upsert(..., session=None)`.
  - Online-only migration `20261119_0008` (revises `20260909_0007`) adding `guild_job_state`, backfilling missing `guilds` rows across FK-constrained tables (`guild_resources`, `feature_flags`, `moderation_cases`) and guild-scoped tables, creating 8 composite hot-path indexes, and appending `.000000` ONLY to legacy 19-char SQLite `YYYY-MM-DD HH:MM:SS` timestamps on **bot-owned feature tables** (explicitly excluding `control_sessions`, `control_actions`, and `control_guild_snapshots` so Node's `CURRENT_TIMESTAMP` comparisons are never altered, while preserving existing fractional microseconds). Timestamp normalization rollback is documented as backup-based; schema downgrade drops the 8 indexes and `guild_job_state` cleanly.

- [ ] **Step 1: Write failing tests in `tests/test_db_foundations.py`**
  - Test upgrading a temp SQLite database from revision `20260909_0007` (with FKs temporarily off during legacy seeding to simulate pre-FK production state) containing:
    - an orphan `guild_id` in `moderation_cases` and `feature_flags` (tables carrying real `guilds` FKs!) not yet present in `guilds`
    - legacy 19-char SQLite timestamps (`'2026-08-28 12:00:00'`) AND existing microsecond timestamps (`'2026-08-28 12:00:00.123456'`)
    - Control snapshot (`control_guild_snapshots.updated_at`) and session (`control_sessions.expires_at`) rows
    Proves upgrading to `head` succeeds with `PRAGMA foreign_keys=ON`, `PRAGMA foreign_key_check` returns zero rows, missing `guilds` rows are backfilled, all 8 composite indexes exist, 19-char rows become `'2026-08-28 12:00:00.000000'`, existing `.123456` rows remain untouched, same-second `>=` queries match legacy rows cleanly, Node SQLite `CURRENT_TIMESTAMP` comparisons pass, and downgrade (`20260909_0007`) + re-upgrade (`head`) succeeds cleanly.
  - Consistent-backup rehearsal test: create a full `20260909_0007` SQLite snapshot using SQLite online backup API into `tmp_path / "backup_rehearsal.db"`, upgrade the copy to `head`, and verify `PRAGMA foreign_key_check` + `PRAGMA integrity_check` are clean.
  - Test `SQLAlchemyJobStateRepository` round-trip `get`/`upsert` both standalone and inside `unit_of_work(session)` (verifying rollback discards uncommitted job state).
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_db_foundations.py -v`
  - Expected: FAIL (`marwie_bot.db.job_state` missing).
- [ ] **Step 3: Implement `GuildJobState`, `job_state.py`, ORM index declarations, and migration `20261119_0008`**
  - Ensure all timestamp columns in `GuildJobState` use `UTCDateTime` with `default=utc_now`.
  - Document in migration `20261119_0008` docstring that execution is online-only and timestamp normalization rollback uses a pre-upgrade SQLite backup.
  - Ensure migration `20261119_0008` is portable across SQLite and PostgreSQL (`if bind.dialect.name == "sqlite":` guards SQLite timestamp normalization, and `WHERE NOT EXISTS` guards `guilds` backfill).
  - Implement clean `downgrade()` dropping the 8 indexes and `guild_job_state`.
- [ ] **Step 4: Verify Task 6**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: PASS (including `test_alembic_head_matches_orm_tables_and_columns`).

---

### Task 7: Typed Feature Settings Schemas and Atomic Config Patching

**Files:**
- Create: `src/marwie_bot/features/configuration/schemas.py`
- Modify: `src/marwie_bot/features/configuration/repository.py`
- Modify: `src/marwie_bot/features/configuration/service.py`
- Modify: `src/marwie_bot/features/reputation/cog.py`
- Modify: `src/marwie_bot/features/control_plane/snapshot.py`
- Modify: `src/marwie_bot/features/control_plane/executor.py`
- Modify: `tests/test_architecture_contracts.py` (tighten `_DEFAULT_THRESHOLDS` ratchet to zero legacy copies!)
- Create: `tests/test_config_foundations.py`

**Interfaces:**
- Produces:
  - `ReputationThresholds(builder: int = 50, contributor: int = 150, mentor: int = 500)` with `.from_config(config)` and `.to_dict()`, validating strictly increasing positive integers.
  - `QuizFeatureConfig.from_config(config)`
  - `MessageLogsConfig.from_config(config)`
  - `AnonymousQuestionsConfig.from_config(config)`
  - `AnalyticsFeatureConfig.from_config(config)`
  - `FeatureConfigRepository.patch_config(guild_id, feature, values, *, session=None) -> FeatureConfigRecord`
  - Note: Do NOT add a general config/resource TTL cache in Stage 1. Keeping fresh DB reads eliminates deferred-commit rollback staleness while `PageSaveExecutor` still runs on `_ManagedAsyncSession` and keeps revision checks and cross-process local Control reads 100% fresh. A dedicated read-only listener eligibility cache for passive telemetry belongs strictly in Stage 3.

- [ ] **Step 1: Write failing tests in `tests/test_config_foundations.py`**
  - Test schema validation for `ReputationThresholds` (valid defaults, invalid non-increasing values raise `ValueError`), `MessageLogsConfig`, `QuizFeatureConfig`, `AnonymousQuestionsConfig`, and `AnalyticsFeatureConfig`.
  - Test `patch_config` first-row creation (when no `feature_flags` row exists yet for `(guild_id, feature)`), verifying `guilds` row creation, `enabled=True` default, and exact persisted keys.
  - Test `patch_config` updates `config_json` keys WITHOUT reverting an `enabled=False` flag set concurrently.
  - Test two simultaneous `patch_config` calls updating disjoint keys (`{"a": 1}` and `{"b": 2}`) on a file-backed SQLite database preserve BOTH keys (using a per-`(guild_id, feature)` lock / guarded transaction with row refresh).
  - Test `patch_config(..., session=session)` participates cleanly in `unit_of_work` rollback.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_config_foundations.py -v`
  - Expected: FAIL (`configuration.schemas` missing).
- [ ] **Step 3: Implement schemas, atomic `patch_config`, and optional `session` support**
  - Update `reputation/cog.py`, `control_plane/snapshot.py`, and `control_plane/executor.py` to import `ReputationThresholds` from `configuration/schemas.py`, deleting duplicate `_DEFAULT_THRESHOLDS` dicts.
  - Update `tests/test_architecture_contracts.py` ratchet so `_DEFAULT_THRESHOLDS` has zero legacy allowlist entries.
- [ ] **Step 4: Verify Task 7**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: PASS.

---

### Task 8: Dialect-Safe Conditional `claim_next` and Stale-Claim Visibility in `SQLAlchemyControlRepository`

**Files:**
- Modify: `src/marwie_bot/features/control_plane/repository.py`
- Modify: `tests/test_control_plane_repository.py`

**Interfaces:**
- Preserves: `SQLAlchemyControlRepository.claim_next(worker_id: str) -> ControlActionRecord | None`
- Produces: `SQLAlchemyControlRepository.mark_stale_claims_interrupted(older_than: datetime) -> list[ControlActionRecord]` (surfaces interrupted `claimed` actions as `failed` with explicit `interrupted_claim` error reference without ever replaying ambiguous Discord mutations automatically).
- Guarantee: atomic claim on both SQLite and PostgreSQL via conditional `UPDATE ... WHERE id = :id AND status = 'queued'` in fresh retry transactions with zero writes when queue is empty.

- [ ] **Step 1: Write failing concurrency and stale-claim tests in `tests/test_control_plane_repository.py`**
  - Using a file-backed migrated SQLite DB with two independent `Database` handles and an `asyncio.Barrier(2)` / test hook forcing both workers to observe the **exact same candidate `id`** before attempting the conditional `UPDATE`, prove that exactly one worker claims the row, the losing worker retries in a fresh session/transaction and cleanly claims the next queued row (or returns `None`), and the winning worker returns the record only after commit succeeds.
  - Test empty queue `claim_next` performs zero write transactions.
  - Test `mark_stale_claims_interrupted` transitions stale `claimed` rows to `failed` with a clear operator message and leaves `queued`/`completed` rows untouched.
- [ ] **Step 2: Run focused test and verify behavior**
  - Run: `.venv/bin/pytest tests/test_control_plane_repository.py -v`
- [ ] **Step 3: Implement conditional `UPDATE` claim (fresh session per retry attempt, capturing record before commit and returning after commit) and `mark_stale_claims_interrupted`**
- [ ] **Step 4: Verify Task 8**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: PASS.

---

### Task 9: Unified Error Taxonomy, Approval-Time Command Check Re-Execution, and Live Authorization Seam

**Files:**
- Modify: `src/marwie_bot/shared/errors.py`
- Create: `src/marwie_bot/shared/authorization.py`
- Modify: `src/marwie_bot/shared/confirmations.py`
- Modify: `src/marwie_bot/bot.py`
- Create: `tests/test_authorization_and_errors.py`

**Interfaces:**
- Produces:
  - `DomainValidationError(UserFacingCommandError)`
  - `PermissionDeniedError(UserFacingCommandError)`
  - `ResourceNotConfiguredError(UserFacingCommandError)`
  - `ExternalDeliveryError(UserFacingCommandError)` with `stage: str`, `retryable: bool`
  - `require_live_guild_member(guild: discord.Guild, user_id: int) -> discord.Member`
  - `require_member_permissions(member: discord.Member, *permissions: str, require_all: bool = True) -> None`
  - `require_bot_permissions(guild: discord.Guild, *permissions: str, channel: discord.abc.GuildChannel | None = None) -> discord.Member`
  - `CommandConfirmationView.approve()` re-runs all captured `command.checks` against the live approval `interaction` before invoking `original_callback`.

- [ ] **Step 1: Write failing tests in `tests/test_authorization_and_errors.py`**
  - Test `build_failure_message` returns safe user-facing messages for all `UserFacingCommandError` subclasses and generic message + error reference for unexpected exceptions.
  - Test `MarwieCommandTree.on_error` includes error reference and uses `build_failure_message`.
  - **Approval bypass regression test:** Wrap an `@app_commands.checks.has_permissions(manage_guild=True)` command with `install_command_confirmations`, invoke it while the member has `manage_guild=True`, then revoke `manage_guild` BEFORE clicking Approve. Assert `approve()` blocks execution, does NOT invoke `original_callback`, and sends a permission-denied ephemeral reply.
  - Test `require_member_permissions` defaults to `require_all=True` (rejecting when only 1 of 2 required permissions is held) and supports `require_all=False` explicitly.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_authorization_and_errors.py -v`
  - Expected: FAIL (`DomainValidationError` / `shared.authorization` missing; approval check bypass fails).
- [ ] **Step 3: Implement `errors.py`, `authorization.py`, approval-time `command.checks` re-execution in `confirmations.py`, and align `MarwieCommandTree.on_error`**
- [ ] **Step 4: Verify Task 9**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: PASS.

---

### Task 10: `BotRuntime` Composition Root, Extension Wiring (Including AI Updates), and Safe Shutdown Order

**Files:**
- Create: `src/marwie_bot/runtime.py`
- Modify: `src/marwie_bot/bot.py`
- Modify: `setup(bot)` in ALL 17 DB-backed extensions (`ai_updates`, `analytics`, `announcements`, `anonymous_messages`, `anonymous_questions`, `configuration`, `control_plane`, `coworking`, `live_announcements`, `message_logs`, `moderation`, `moderation/compromise_trap`, `quizzes`, `reputation`, `showcase`, `tickets`, `voice`)
- Create: `tests/test_runtime_composition.py`

**Interfaces:**
- Produces:
  - `BotRuntime` dataclass with `BotRuntime.create(database: Database, settings: Settings, *, clock: Callable[[], datetime] = utc_now) -> BotRuntime`
  - `MarwieBot.runtime: BotRuntime | None` initialized in `setup_hook()` before loading `EXTENSIONS`
  - Helper `require_runtime(bot: commands.Bot, cog_name: str) -> BotRuntime`
  - Safe `MarwieBot.close()`: calls `await super().close()` (unloading cogs and awaiting background task cancellation) BEFORE closing `self.database` and clearing `self.runtime`.

- [ ] **Step 1: Write failing tests in `tests/test_runtime_composition.py`**
  - Create `MarwieBot` with temp migrated SQLite DB, `sync_commands=False`, `enable_background_tasks=False`.
  - Run `await bot.setup_hook()` and assert:
    - `bot.runtime is not None`
    - All 18 extensions loaded cleanly (including `AIUpdatesCog`).
    - Every cog that holds `.resources` references the exact same `bot.runtime.resources` instance (`cog.resources is bot.runtime.resources`).
    - Every cog that holds `.features` references the exact same `bot.runtime.features` instance (`cog.features is bot.runtime.features`).
    - `AIUpdatesCog.repository is bot.runtime.ai_sources` and `ControlPlaneCog`'s executor shares `bot.runtime.ai_sources`.
  - **Shutdown order test:** Spy on `cog_unload` and `database.close()` during `await bot.close()`; assert every cog unloads BEFORE `database.close()` is called.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_runtime_composition.py -v`
  - Expected: FAIL (`marwie_bot.runtime` missing).
- [ ] **Step 3: Implement `BotRuntime`, fix `MarwieBot.close()` shutdown order, and wire all extension `setup(bot)` functions**
  - Keep existing cog `__init__` signatures backward-compatible so unit tests constructing cogs directly continue working cleanly.
- [ ] **Step 4: Verify Task 10**
  - Run: `.venv/bin/python scripts/verify.py`
  - Expected: PASS.

---

### Task 11: Stage 0 & Stage 1 Final Verification and Critical Path Update

**Files:**
- Modify: `docs/superpowers/plans/2026-11-19-critical-path.md` (check off Stage 0 and Stage 1 with verification summary)

- [ ] **Step 1: Run full verification suite**
  - Run: `.venv/bin/python scripts/verify.py`
  - Confirm exit code 0 across all 7 gates, zero warnings from Alembic, zero edits to `./data/marwie.db`.
- [ ] **Step 2: Update Critical Path status checkboxes**
  - Mark Stage 0 and Stage 1 `[x]` in `docs/superpowers/plans/2026-11-19-critical-path.md`.

---

## Stop Conditions

Stop and report to the owner if:
- Any migration step encounters unexpected data corruption or irreversible ambiguity that could affect production `./data/marwie.db`.
- Any external secret, Discord Developer Portal change, or LaunchAgent restart is needed.
- An architectural invariant conflicts with existing production Control contracts in a non-backward-compatible way.
