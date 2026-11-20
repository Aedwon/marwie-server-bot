# Normative Engineering Spec: Foundations, Data Collection, and Data Display

Date: 2026-11-19
Status: approved (decisions D1 through D7 locked in `docs/superpowers/decisions/2026-11-19-foundations-data-and-display.md`)
Audience: Planning, implementing, and reviewing agents
Human companion doc: `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`

---

## 1. Scope, Boundaries, and Defaults

### 1.1 Production Line Ownership

Follow `AGENTS.md` branch ownership strictly:

- `main`: owns Python runtime (`src/marwie_bot/`), Alembic migrations (`migrations/`), Python tests (`tests/`), command manual (`docs/commands.md`), and the versioned Control snapshot/export producer.
- `web/rob-bot-site-production`: owns website and Control UI/API (`api/`, `docs-site/`, `web-tests/`).
- Never merge `main` and `web/rob-bot-site-production`. Exchange data solely through versioned database contracts and shared JSON test fixtures.
- Preserve existing uncommitted local-control-runtime work (`CONTROL_WORKER_MODE=always_on`) without regressing `CONTROL_WORKER_MODE=webhook` compatibility.

### 1.2 Draft Policy Defaults (Pending Owner Sign-Off)

Until a decision log in `docs/superpowers/decisions/` promotes these from `draft` to `accepted`, treat the following six defaults as provisional parameters that an implementation plan MUST re-verify before coding:

- **D1 (Passive scope):** Tier A authoritative feature metrics first; Tier B guild-level hourly rollups (message count, active channel count, observed voice minutes) in allowlisted public channels only; zero persistent per-user behavioral timelines.
- **D2 (Retention):** 90-day hourly passive rollups, 365-day daily rollups, indefinite non-anonymous feature ledgers, explicit separate retention policy for anonymous content.
- **D3 (Telemetry durability):** Bounded in-memory aggregation with periodic batched SQLite flush and explicit coverage gap tracking; Tier A business writes remain strictly transactional.
- **D4 (Discord visuals):** Discord-native embeds, interactive invoker-bound views, pagination, and Unicode sparklines; zero image-rendering dependencies in Phases 1 and 2.
- **D5 (Audience & confirmation):** `/analytics` remains `manage_guild` ephemeral; universal slash-command confirmation remains active.
- **D6 (Control transport):** Local shared SQLite contract first; hosted Vercel/Neon push sync deferred.

### 1.3 Module Design Vocabulary

Use these terms precisely in all plans, code reviews, and module docstrings:

- **Module**: any unit with one **interface** and one **implementation**.
- **Interface**: every contract a caller depends on (types, invariants, ordering rules, error modes, configuration, performance bounds).
- **Seam**: the location where an interface lives and an **adapter** can be swapped (for example, Discord gateway adapter, repository adapter, clock adapter).
- **Depth**: behavior leverage behind a small interface. Prefer deep workflow and query modules over thin pass-through wrappers.

---

## 2. Layer 1: Foundational Coding Patterns

Every new module MUST obey Sections 2.1 through 2.8. Existing features migrate incrementally per Section 5.

### 2.1 Feature Package Layout and Ownership

Every non-trivial feature under `src/marwie_bot/features/<domain>/` uses this separation (a small feature may combine files until roles need independent tests):

| File | Owns | Must avoid |
| --- | --- | --- |
| `cog.py` | Discord commands, listeners, guild/channel resolution, reply sending, wiring into workflows. | Direct SQL, multi-step state machines, inline embed layout for complex reports. |
| `service.py` (or `workflow.py`) | Deep domain operations, invariant validation, transaction boundaries, orchestration of persistence + explicit side-effect adapters. | Importing `discord.Interaction` or formatting Discord embeds. |
| `repository.py` | SQLAlchemy reads and writes, dialect-safe atomic statements, mapping ORM models to frozen `slots=True` dataclasses. | Calling Discord APIs or swallowing integrity/constraint failures silently. |
| `render.py` | Pure functions mapping typed DTOs + resolved display labels + explicit timestamps to `discord.Embed`, strings, or page payloads. | Any I/O, DB access, or `datetime.now()` calls (accept explicit timestamps). |
| `views.py` | `discord.ui.View` / `Modal` classes accepting explicit workflow/renderer dependencies via constructor injection. | Looking up cogs via `bot.get_cog("...")` or reaching into private `_methods`. |
| `models.py` (optional) | Feature-owned ORM models inheriting from `marwie_bot.db.base.Base`, registered in `marwie_bot.db.registry`. | Unregistered models invisible to Alembic metadata. |

### 2.2 Composition Root and Dependency Wiring

- Construct shared infrastructure once in `MarwieBot.setup_hook()` inside a typed `BotRuntime` container attached to `bot.runtime`:
  - `database: Database`
  - `settings: Settings`
  - `clock: Clock` (UTC callable returning timezone-aware `datetime`)
  - `resources: ResourceService` (backed by shared cache)
  - `features: FeatureConfigService` (backed by shared cache)
  - `analytics: AnalyticsQueryService`
  - `telemetry: TelemetryCollector` (Phase 2)
  - `domain_services`: shared workflow services needed across cogs and Control (for example `ReputationService`, `TicketService`, `QuizService`, `RoleSyncAdapter`).
- Each extension's `setup(bot)` reads dependencies from `bot.runtime` instead of constructing duplicate `ResourceService` / `FeatureConfigService` / repository instances.
- Cross-feature communication uses typed interfaces on `bot.runtime` (for example, calling a shared `RoleSyncService` instead of `bot.get_cog("ReputationCog")._sync_roles(...)`).
- Persistent views (`TicketPanelView`, `TicketControlsView`, `QuizAnswerView`, `NotificationRoleView`, `AnonPanelView`, `AnonReplyView`) receive their typed workflow callbacks at registration time in `setup(bot)` or `cog_load()`.

### 2.3 Explicit Session and Transaction Ownership

Replace the ambient `ContextVar` session pattern (`_ManagedAsyncSession._rob_defer_commit` in `src/marwie_bot/db/session.py`) for all new and refactored workflows:

```python
class Database:
    @asynccontextmanager
    async def read_session(self) -> AsyncIterator[AsyncSession]: ...

    @asynccontextmanager
    async def unit_of_work(self) -> AsyncIterator[AsyncSession]:
        """Opens one transaction, commits on clean exit, rolls back on exception."""
```

Normative rules:

1. **Workflow owns the transaction.** A multi-write workflow opens `async with database.unit_of_work() as session:` and passes `session` explicitly to each participating repository method.
2. **Repository methods accept optional `session: AsyncSession | None = None`.** When `session` is passed, the repository executes SQL against it and calls `flush()` only when generated keys are needed; it leaves `commit()` and `rollback()` to the caller. When `session` is `None`, the repository opens a short local session/transaction for single-operation callers.
3. **Zero Discord network I/O inside an open DB transaction.** Resolve Discord prerequisites before opening `unit_of_work`, or commit a pending/recorded intent before calling Discord and record the delivery outcome in a second short transaction.
4. **Zero concurrent task sharing of one `AsyncSession`.** Never use `asyncio.gather()` against one shared `AsyncSession`. Parallel reads each open their own `read_session()`.
5. **Atomic invariants in SQL, not read-then-write.**
   - Totals/counters (such as `reputation_totals` and hourly telemetry buckets) use atomic SQL upserts (`INSERT ... ON CONFLICT DO UPDATE SET total = total + :delta`).
   - Uniqueness invariants (quiz answers, dedupe keys, active ticket guard, control idempotency keys) rely on database unique constraints and explicit `IntegrityError` handling inside a savepoint (`begin_nested()`).
   - Queue claiming uses a dialect-safe conditional update (`UPDATE control_actions SET status='claimed', claimed_by=:w, claimed_at=:now WHERE id = :id AND status = 'queued'`) and verifies `rowcount == 1`, ensuring atomic claiming on both SQLite and PostgreSQL.
6. Retain existing `Database.transaction()` only as a temporary compatibility bridge for unmigrated Control page-save code until Phase 3 migrates `PageSaveExecutor` to explicit `session` passing, then remove `_ManagedAsyncSession` ambient deferral.

### 2.4 Schema Registry, SQLite/Postgres Parity, and UTC Timestamp Contract

1. **Centralized ORM model registry.** Create `src/marwie_bot/db/registry.py` importing every ORM model module (`marwie_bot.db.models`, `marwie_bot.features.control_plane.models`, and any future feature `models.py`). Both `migrations/env.py` and test fixtures import `marwie_bot.db.registry` so `Base.metadata` is always complete.
2. **SQLite connection PRAGMAs.** In `Database.__init__`, attach a SQLAlchemy `connect` listener for all SQLite engines:
   - `PRAGMA foreign_keys=ON` (always, after pre-migration orphan audit on existing DBs).
   - `PRAGMA busy_timeout=5000` (5 seconds bounded wait to absorb local Control + bot overlap).
   - `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL` for file-backed writable SQLite connections (skip WAL on `:memory:` and `read_only=True`).
   - Keep `PRAGMA query_only=ON` when `read_only=True`.
3. **Foreign keys and guild ownership.**
   - Every guild-owned table has `guild_id BIGINT NOT NULL` and either references `guilds.guild_id` or participates in an explicit cleanup policy documented in its migration.
   - Provide one shared idempotent `ensure_guild(session, guild_id)` helper (`INSERT ... ON CONFLICT DO NOTHING`) called before inserting into FK-constrained guild tables so enabling `PRAGMA foreign_keys=ON` never fails on fresh guilds.
   - Before adding any new `guilds.guild_id` foreign key in a migration, backfill missing `guilds` rows from existing guild IDs and audit child tables for orphan rows first.
   - Child tables referencing a parent row (such as `ticket_events.ticket_id -> tickets.id`) validate matching `guild_id` in repository writes and enforce referential integrity via `ON DELETE CASCADE` where appropriate.
4. **Composite indexes matching real queries.** Add migrations for missing hot-path indexes:
   - `quiz_answers (guild_id, answered_at)`
   - `tickets (guild_id, created_at)` and `tickets (guild_id, closed_at)`
   - `ticket_events (guild_id, event, created_at)`
   - `reputation_events (guild_id, user_id, kind, created_at)`
   - `moderation_cases (guild_id, created_at)` and `moderation_cases (guild_id, target_id, created_at)`
   - `control_actions (status, created_at, id)`
5. **Canonical UTC timestamp storage and comparison.**
   - Define a shared SQLAlchemy `TypeDecorator` `UTCDateTime` in `src/marwie_bot/db/types.py`.
   - On write: reject or normalize naive datetimes to UTC, and serialize SQLite timestamps in one canonical fixed-precision space-separated UTC format (`YYYY-MM-DD HH:MM:SS.ffffff`, always 6 fractional digits, UTC) for all bot-owned tables (`moderation_cases`, `tickets`, `ticket_events`, `quiz_*`, `reputation_*`, `anonymous_*`, `ai_update_*`, `pomodoro_sessions`, `showcase_spotlights`, `compromised_account_incidents`, `guild_job_state`, `guild_activity_*`, `telemetry_coverage`). On PostgreSQL, store native `TIMESTAMPTZ`.
   - Shared Control tables (`control_sessions`, `control_actions`, `control_guild_snapshots`) remain compatible with local Node SQLite `CURRENT_TIMESTAMP` SQL comparisons (`YYYY-MM-DD HH:MM:SS` precision where compared with `<= CURRENT_TIMESTAMP`) and are NEVER modified by bot-table microsecond normalization migrations.
   - On JSON/API export (Control snapshots and read models): always serialize UTC timestamps as RFC 3339 strings ending in `Z` (`YYYY-MM-DDTHH:MM:SS.ffffffZ`).
   - On read: always return timezone-aware `datetime` with `tzinfo=UTC`.
   - Every new timestamp column uses Python-generated canonical UTC values (`default=utc_now`) alongside server defaults so SQLite string ordering (`>=`, `<`, `ORDER BY`) is strictly monotonic with chronological order across both SQLite and PostgreSQL.
   - For legacy 19-character rows written by SQLite `CURRENT_TIMESTAMP` (`YYYY-MM-DD HH:MM:SS`), append `.000000` in an idempotent migration while preserving all existing microsecond fractions, and verify same-second boundary ordering and Node SQLite write-gate compatibility in tests.

### 2.5 Typed Configuration vs Operational State

Separate **human-edited configuration** from **bot-managed operational checkpoints**:

1. **Typed feature settings.** Define immutable validated config schemas per feature (for example `ReputationConfig(builder=50, contributor=150, mentor=500)`, `QuizConfig(interval_hours=None)`, `MessageLogsConfig(ignored_channel_ids=())`, `AnalyticsConfig(passive_enabled=False, allowed_channel_ids=(), report_cadence_hours=168)`).
   - Single parser/validator per feature used by cogs, services, Control validation, and `GuildSnapshotBuilder`. Remove duplicate `_DEFAULT_THRESHOLDS` definitions.
2. **Atomic config updates.** `FeatureConfigRepository` MUST update `enabled` and `config_json` independently or inside a single guarded transaction using row locking / compare-and-patch so concurrent writes never clobber an `enabled` toggle or drop sibling keys.
3. **Operational checkpoints table.** Introduce `guild_job_state` (keyed by `(guild_id, job_key)`) storing `last_run_at`, `last_success_at`, `next_run_at`, `cursor_json`, `status`, and `last_error`.
   - Move `last_reported_at` (analytics), `last_posted_at` (quizzes, showcase), and per-guild scheduler watermarks out of `feature_flags.config_json` into `guild_job_state`.
   - Editing a feature's settings in Discord or Control can never overwrite or reset a job watermark, and job runs never dirty configuration snapshots or page revisions.
4. **Shared configuration ownership and listener read cache.**
   - Single shared `ResourceService` and `FeatureConfigService` instances live on `bot.runtime` so every cog and Control executor shares one ownership seam without cross-process or uncommitted-transaction cache staleness.
   - Control snapshots, page revision checks, and write preflights always read fresh committed state from SQLite/PostgreSQL.
   - High-frequency passive telemetry listeners (`on_message`, `on_voice_state_update` in Phase 2 / Stage 3) use a dedicated, read-only, short-TTL (15s) channel-eligibility filter cache invalidated after committed writes, avoiding any transaction-rollback cache hazard.

### 2.6 Authorization, Confirmation, and Error-Handling Seam

1. **Preserve confirmation policy.** Keep `install_command_confirmations` behavior (explicit Approve/Decline for slash commands) unless owner decision D5 changes it.
2. **Live authorization recheck on execution.** `CommandConfirmationView.approve()` MUST re-execute the wrapped command's original `app_commands` checks against the live approval interaction before invoking `original_callback`. In addition, before any privileged mutation runs (whether invoked from an approved slash command button, a persistent view button, or a Control action), execute shared `AuthorizationService` checks against current live guild state:
   - Caller still present in guild with required Discord permissions.
   - Feature still enabled (where applicable).
   - Bot still holds required channel/guild permissions and Discord role hierarchy (`validate_moderation_target` / role position checks).
3. **Unified error taxonomy.** Standardize all operational failures on a small shared hierarchy in `src/marwie_bot/shared/errors.py`:
   - `DomainValidationError(UserFacingCommandError)`: invalid input or invariant violation.
   - `PermissionDeniedError(UserFacingCommandError)`: missing caller or bot permission / hierarchy check.
   - `ResourceNotConfiguredError(UserFacingCommandError)`: missing or stale Discord channel/role mapping.
   - `ExternalDeliveryError`: Discord or HTTP failure with structured `retryable: bool`, `stage: str`, and safe user message.
   - Unexpected exceptions always generate an 8-char uppercase `error_reference`, log structured context (`command`/`action_id`, `guild_id`, `user_id`, `error_reference`), and return one consistent safe user message across slash commands, views, and Control.

### 2.7 Background Workers and Recovery Contract

Every background worker or scheduled task MUST satisfy:

1. **Honor `ENABLE_BACKGROUND_TASKS` and `CUTOVER_READ_ONLY`.** Never start background tasks or write state when disabled.
2. **Per-guild and per-source fault isolation.** Wrap each guild or feed iteration in its own `try/except Exception:` logging `guild_id`/`source_id` so one failure never aborts remaining guilds or kills the loop.
3. **Clean cancellation on unload.** Every task cancels cleanly in `cog_unload()` and awaits cancellation with `suppress(asyncio.CancelledError)`.
4. **Explicit interrupted state & idempotent delivery.** Multi-step external workflows persist durable intent (`in_progress` / `pending_delivery` / `posted` / `failed` / `interrupted`) following the `CompromisedAccountIncident` pattern. On startup, reconcile known Discord objects where verifiable; mark ambiguous external sends as `interrupted` instead of blindly duplicating public messages.

### 2.8 Testing Standards

- Unit tests test pure workflows, validators, and renderers with in-memory fakes or pure DTOs.
- Persistence and migration tests MUST run against **file-backed SQLite created via `alembic upgrade head`** (not solely `Base.metadata.create_all`), verifying real foreign keys, WAL concurrency, unique constraints, and UTC window boundaries.
- Critical schema, transaction, upsert, and conditional-claim tests MUST support running against PostgreSQL when `TEST_POSTGRES_URL` is configured, and CI validates clean SQLite migrations + full verification gates.

---

## 3. Layer 2: Data Collection Architecture

### 3.1 Tier A: Authoritative Business Facts

All operational metrics derive from canonical persisted facts with unambiguous semantics:

| Domain | Canonical source | Exact metric definitions & required durability fixes |
| --- | --- | --- |
| **Tickets** | `ticket_events` + `tickets` | `tickets_opened`: count of `ticket_events` where `event = 'opened'` in `[start, end)`. `tickets_closed`: count of `ticket_events` where `event = 'closed'` in `[start, end)`. Also expose `tickets_closed_distinct` (distinct `ticket_id` closed in window), `tickets_reopened`, `open_backlog` (point-in-time `status IN ('open', 'claimed')`), and median/p90 time-to-claim and time-to-close computed from `ticket_events`. Never derive historical closure counts from mutable `tickets.closed_at`. Fix transcript feedback so missing log channel or failed upload reports `closed_without_transcript_log` honestly. Enforce single active ticket per `(guild_id, opener_id)` safely before creating a Discord channel, cleaning up or recording orphan channels on failure. |
| **Quizzes** | `quiz_sessions`, `quiz_answers`, `reputation_events` | `quiz_answers`: count in `[start, end)`. `quiz_correct`: count where `is_correct = true`. Always carry both `correct` and `total` so accuracy is computed per-window as `correct / total` (`None` when `total == 0`). Persist `quiz_answers` and `reputation_events` + `reputation_totals` in **one explicit `unit_of_work` transaction** so a correct answer cannot commit without its points. Track `result_posted_at` on `quiz_sessions` so a failed close announcement can be retried once without double-closing. |
| **Moderation** | `moderation_cases`, `compromised_account_incidents` | `moderation_cases`: count grouped by `action` (`warn`, `timeout`, `kick`, `ban`, `unban`, `compromise_trap`). Separate moderation metrics from reputation permanently. Record a `pending` or reconciled audit entry so a DB failure after Discord timeout/kick/ban is logged loudly with recovery context. |
| **Reputation** | `reputation_events`, `reputation_totals` | `reputation_events`: count and net points grouped by `kind` (`community_message`, `quiz_correct`, `staff_award`). Make message cooldown check + event insert + `reputation_totals` upsert race-safe using atomic upsert and cooldown serialization per `(guild_id, user_id)`. |
| **Anonymous systems** | `anonymous_questions`, `anonymous_messages` | Track `status` / `published_at` (`message_id IS NOT NULL`) so analytics counts published anonymous posts separately from failed/aborted attempts. Keep author identity strictly confined to anonymous feature repositories and permission-gated staff audit paths; analytics queries NEVER select or join `user_id` from anonymous tables. |
| **AI Updates** | `ai_update_sources`, `ai_update_items` | Separate `delivery_status` (`pending`, `posted`, `failed`) from `dedupe_key`. Only suppress re-posting when `delivery_status = 'posted'` (or explicitly skipped/expired); failed Discord sends can retry with bounded attempts. Update `last_checked_at` only on successful HTTP fetch + parse; record `last_error_at` and `last_error` on fetch failure. |
| **Showcase & Coworking** | `showcase_spotlights`, `pomodoro_sessions`, optional `lfg_posts` | Record `completed_at` and `delivery_status` on `pomodoro_sessions`. Persist `showcase_spotlights` with unique `(guild_id, thread_id)` guard so concurrent/restart runs cannot double-spotlight. |

### 3.2 Tier B: Privacy-Bounded Passive Guild Telemetry

Passive telemetry captures high-level community pulse without profiling individuals or reading message text.

#### Privacy and Intent Invariants

- `intents.message_content` MUST NOT be required for telemetry. `on_message` counts message events using guild ID, channel ID, author `bot` flag, and timestamp only.
- `intents.members` MUST NOT be enabled for telemetry. Never infer total member growth from incomplete `guild.members` cache samples. (If member counts are desired later, read the `guild.member_count` integer only, and never store member profiles.)
- Zero persistent per-user activity rows (`user_id` is NEVER written to passive telemetry tables).
- Default-deny channel filter: passive telemetry is opt-in per guild (`AnalyticsConfig.passive_enabled`) and counts only channels satisfying ALL of:
  1. Channel is NOT mapped to `MODERATION_LOG`, `MESSAGE_LOG`, `BOT_LOG`, `TICKET_PANEL`, `TICKET_LOGS`, `ANON_QUESTIONS`, `ANON_MESSAGES_PANEL`, `ANON_MESSAGES_SUBMISSIONS`, `ANON_MESSAGES_AUDIT_LOG`, or `COMPROMISED_ACCOUNT_TRAP`.
  2. Channel is NOT under `TICKET_CATEGORY`.
  3. Channel is NOT in `message_logs.ignored_channel_ids` or `analytics.excluded_channel_ids`.
  4. `@everyone` has `view_channel=True` (enforced even when `allowlist_mode="explicit"`, preventing accidental telemetry on private staff channels), AND either `channel_id in analytics.allowed_channel_ids` (in `"explicit"` mode) or `allowlist_mode == "public_non_sensitive"`.

#### Schema: Hourly and Daily Rollups + Coverage

Add these portable tables via Alembic migration in Phase 2:

1. **`guild_activity_hourly`**
   - Primary key: `(guild_id, bucket_start)` where `bucket_start` is truncated to UTC hour (`YYYY-MM-DD HH:00:00.000000` in SQLite via `UTCDateTime`, native `TIMESTAMPTZ` in PostgreSQL; serialized as `YYYY-MM-DDTHH:00:00.000000Z` in JSON exports).
   - Columns:
     - `guild_id BIGINT NOT NULL`
     - `bucket_start UTCDateTime NOT NULL`
     - `human_messages INTEGER NOT NULL DEFAULT 0`
     - `voice_member_minutes INTEGER NOT NULL DEFAULT 0`
     - `updated_at UTCDateTime NOT NULL`
   - *(Pruned after review: unrendered `peak_voice_members` and `member_count_sample` deferred until a concrete display requires them.)*
2. **`guild_activity_daily`** (rolled up atomically per complete UTC day before 90-day hourly pruning; retained 365 days)
   - Primary key: `(guild_id, bucket_day)` (UTC midnight).
   - Same aggregate columns plus `hours_covered INTEGER NOT NULL`.
3. **`telemetry_coverage`**
   - Primary key: `id` (autoincrement); composite index `(guild_id, metric_family, window_start)`.
   - Columns:
     - `guild_id BIGINT NOT NULL`
     - `metric_family VARCHAR(40) NOT NULL` (`messages`, `voice`, `business_events`)
     - `window_start UTCDateTime NOT NULL`
     - `window_end UTCDateTime NOT NULL`
     - `status VARCHAR(24) NOT NULL` (`healthy`, `degraded_drops`, `downtime_gap`, `disabled`)
     - `dropped_events INTEGER NOT NULL DEFAULT 0`
     - `detail VARCHAR(200) NULL`

#### Bounded Write Path (`TelemetryCollector` & `TelemetryWriter`)

- `TelemetryCollector` holds an in-memory bounded map of pending hourly deltas keyed by `(guild_id, bucket_start)` (maximum configurable cap, default 4,096 pending keys) plus transient in-memory voice session state `dict[tuple[int, int], VoicePresence]` (`(guild_id, user_id) -> {channel_id, joined_at, last_accounted_at}`).
- `on_message` performs an O(1) cached eligibility check and increments an integer in memory. Zero awaits, zero DB calls.
- `on_voice_state_update` exits immediately when `before.channel == after.channel` (fixing the mute/deafen DB lookup bug). On join/move/leave across eligible channels, it updates transient memory and credits elapsed whole/fractional minutes to the appropriate UTC hourly bucket(s).
- `TelemetryWriter` runs one background loop flushing pending deltas every 15 seconds (and on graceful `bot.close()`) in one short batched `unit_of_work` using atomic `INSERT ... ON CONFLICT (guild_id, bucket_start) DO UPDATE SET human_messages = human_messages + :delta, ...`.
- **Backpressure & failure semantics:**
  - If a flush fails (for example SQLite lock timeout), retain deltas in memory up to a bounded retry budget (default 4 retries / 60s).
  - If the retry budget or memory cap is exceeded, drop the stale delta batch, increment `dropped_events`, record a `degraded_drops` row in `telemetry_coverage`, and log one rate-limited warning.
  - Passive telemetry MUST NEVER block slash commands, moderation actions, or Control queue draining.
- **Restart & reconnect reconciliation:**
  - On `on_ready`, close any prior open coverage interval at the last persisted heartbeat (`last_healthy_at`), record a `downtime_gap` coverage span between `last_healthy_at` and `now` if downtime exceeds 2 minutes, and seed transient voice occupancy from current `guild.voice_channels` members starting at `now`.
  - Unknown offline voice time and missed offline messages remain explicitly unknown (marked by `downtime_gap`, never fabricated).

---

## 4. Layer 3: Read-Model and Display Architecture

### 4.1 Shared Analytics Read Model (`src/marwie_bot/features/analytics/models.py`)

Both Discord commands and the Control export MUST consume one shared typed read model produced by `AnalyticsQueryService`:

```python
type RangeKey = Literal["1d", "3d", "7d", "2w", "1m", "all"]
type CoverageStatus = Literal["complete", "partial", "unavailable"]


@dataclass(frozen=True, slots=True)
class RatioValue:
    numerator: int
    denominator: int

    @property
    def rate(self) -> float | None:
        return (self.numerator / self.denominator) if self.denominator else None


@dataclass(frozen=True, slots=True)
class CoverageSummary:
    status: CoverageStatus
    covered_ratio: float  # 0.0 to 1.0
    gap_count: int
    dropped_events: int
    note: str | None = None


@dataclass(frozen=True, slots=True)
class MetricBucket:
    period_start: datetime  # UTC-aware
    period_end: datetime  # UTC-aware
    moderation_cases: int
    tickets_opened: int
    tickets_closed: int  # event-based transitions
    tickets_reopened: int
    quiz_answers: int
    quiz_correct: int
    anonymous_questions: int  # published only
    anonymous_messages: int  # published only
    reputation_events: int
    human_messages: int | None  # None when passive telemetry unavailable
    voice_member_minutes: int | None


@dataclass(frozen=True, slots=True)
class RangeReport:
    range_key: RangeKey
    bucket_granularity: Literal["hour", "6hour", "day", "week"]
    period_start: datetime
    period_end: datetime
    generated_at: datetime
    coverage: dict[str, CoverageSummary]  # keys: "business_events", "messages", "voice"
    totals: MetricBucket  # aggregated over full range
    quiz_accuracy: RatioValue
    tickets_closed_distinct: int
    open_ticket_backlog: int
    ticket_median_close_seconds: int | None
    series: tuple[MetricBucket, ...]
```

Query invariants:

1. Half-open UTC intervals `[period_start, period_end)` everywhere.
2. Bucket boundaries align cleanly to UTC hours (`1d` = 24x1h, `3d` = 12x6h, `7d` = 7x1d, `2w` = 14x1d, `1m` = 30x1d, `all` = up to 12 uniform or calendar-week buckets bounded by earliest persisted data).
3. Ratios (`quiz_accuracy`) ALWAYS aggregate `sum(numerator) / sum(denominator)`, NEVER average bucket percentages.
4. `None` strictly represents `unavailable` (not collected or disabled). `0` strictly represents a measured zero during covered collection.
5. Never sum unlike metric families into a single unlabeled counter.

### 4.2 Discord Presentation Layer

All Discord display upgrades live behind pure `render.py` modules and invoker-bound `views.py` controls:

1. **Shared formatting primitives (`src/marwie_bot/shared/formatting.py`).**
   - Safe field/description truncation respecting Discord limits (256 title, 4096 description, 1024 field value, 25 fields, 6000 total embed chars).
   - Canonical timestamp formatting (`<t:UNIX:f>`, `<t:UNIX:R>`), duration formatting (`1h 24m`), percentage formatting (`78% (14/18)`), and compact Unicode sparklines (`▁▂▃▄▅▆▇█`) rendered purely from bucket arrays.
   - Standard pagination view (`PaginatedEmbedView`) bound to `invoker_id`, 120s timeout, deterministic Previous/Next buttons with page indicator (`Page 1 of 4`), disabling buttons cleanly on timeout.
2. **`/analytics` interactive upgrade.**
   - Supports optional `range` parameter (`1d`, `3d`, `7d`, `2w`, `1m`, `all`, default `7d`) and interactive view controls:
     - Range selector buttons (`1d`, `3d`, `7d`, `2w`, `1m`, `All`).
     - Category tabs: **Overview** (key operations + activity pulse), **Operations** (moderation breakdown, ticket lifecycle + backlog + median close time), **Community** (quizzes + accuracy + reputation + anonymous published counts), **Activity** (hourly/daily message & voice rollups + sparklines + coverage report).
   - Scheduled weekly report in `#analytics` uses the exact same `RangeReport("7d")` and pure renderer.
   - Displays coverage footer explicitly whenever `status != "complete"` (for example, `Partial coverage: 1 outage gap (18m) in passive telemetry`).
3. **Display consistency fixes across existing commands.**
   - **`/leaderboard` + `/rank` + `/profile`:** Use dense/standard competition rank matching `ReputationRepository.rank()` (`#1, #1, #3` on ties instead of `1, 2, 3`), add pagination to `/leaderboard`, and distinguish `/rank` (compact tier progress bar + next threshold) from `/profile` (full activity breakdown across reputation kinds + quiz accuracy where available).
   - **`/history`:** Paginate all moderation cases for a member using `PaginatedEmbedView` (default 5 cases/page) instead of hard-capping at 10.
   - **`/setup status`:** Render both configured resources (marking stale Discord IDs) AND all `FeatureName` enabled/disabled states + key setting summaries (fixing the current mismatch with its command description).

### 4.3 Control Plane Export Contract (Cross-Branch Interface)

Publish inside `control_guild_snapshots.snapshot_json["analytics"]`:

```json
{
  "schema_version": 2,
  "generated_at": "2026-11-19T10:30:00.000000Z",
  "default_range": "7d",
  "period_start": "2026-11-12T10:30:00.000000Z",
  "period_end": "2026-11-19T10:30:00.000000Z",
  "moderation_cases": 4,
  "tickets_opened": 9,
  "tickets_closed": 8,
  "quiz_answers": 42,
  "quiz_accuracy": 0.7619,
  "anonymous_questions": 3,
  "reputation_events": 110,
  "coverage": {
    "business_events": {"status": "complete", "covered_ratio": 1.0, "gap_count": 0, "dropped_events": 0, "note": null},
    "messages": {"status": "unavailable", "covered_ratio": 0.0, "gap_count": 0, "dropped_events": 0, "note": "Passive telemetry disabled"},
    "voice": {"status": "unavailable", "covered_ratio": 0.0, "gap_count": 0, "dropped_events": 0, "note": "Passive telemetry disabled"}
  },
  "ranges": {
    "1d": {
      "range_key": "1d",
      "bucket_granularity": "hour",
      "period_start": "2026-11-18T10:00:00.000000Z",
      "period_end": "2026-11-19T10:00:00.000000Z",
      "generated_at": "2026-11-19T10:30:00.000000Z",
      "moderation_cases": 1,
      "tickets_opened": 2,
      "tickets_closed": 2,
      "tickets_reopened": 0,
      "tickets_closed_distinct": 2,
      "open_ticket_backlog": 1,
      "ticket_median_close_seconds": 1840,
      "quiz_answers": 10,
      "quiz_correct": 8,
      "quiz_accuracy": 0.8,
      "anonymous_questions": 1,
      "anonymous_messages": 4,
      "reputation_events": 25,
      "human_messages": null,
      "voice_member_minutes": null,
      "coverage": {
        "business_events": {"status": "complete", "covered_ratio": 1.0, "gap_count": 0, "dropped_events": 0, "note": null},
        "messages": {"status": "unavailable", "covered_ratio": 0.0, "gap_count": 0, "dropped_events": 0, "note": "Passive telemetry disabled"},
        "voice": {"status": "unavailable", "covered_ratio": 0.0, "gap_count": 0, "dropped_events": 0, "note": "Passive telemetry disabled"}
      },
      "series": [
        {
          "period_start": "2026-11-18T10:00:00.000000Z",
          "period_end": "2026-11-18T11:00:00.000000Z",
          "moderation_cases": 0,
          "tickets_opened": 1,
          "tickets_closed": 0,
          "tickets_reopened": 0,
          "quiz_answers": 4,
          "quiz_correct": 3,
          "quiz_accuracy": 0.75,
          "anonymous_questions": 0,
          "anonymous_messages": 1,
          "reputation_events": 7,
          "human_messages": null,
          "voice_member_minutes": null
        }
      ]
    },
    "3d": {},
    "7d": {},
    "2w": {},
    "1m": {},
    "all": {}
  }
}
```

Contract invariants:

1. **Backward compatibility:** Top-level legacy 7-day keys (`period_start`, `period_end`, `moderation_cases`, `tickets_opened`, `tickets_closed`, `quiz_answers`, `quiz_accuracy`, `anonymous_questions`, `reputation_events`) AND the same flat keys inside each `ranges[key]` object and each `series[]` bucket remain populated so existing `web/rob-bot-site-production` builds continue rendering with zero breakage before the web UI upgrades to per-metric charts.
2. **Independent freshness:** `analytics.generated_at` and `analytics.coverage` are separate from `control_guild_snapshots.updated_at`. A fresh config heartbeat MUST NOT imply fresh analytics if analytics collection was degraded or cached.
3. **Revision isolation:** `page_revisions.py` MUST NOT hash `snapshot["analytics"]` into any page revision key. Analytics ticks MUST NEVER trigger optimistic-concurrency conflicts on Control settings saves.
4. **Snowflake safety:** Every Discord ID exported in any snapshot or analytics JSON is serialized as a base-10 string (`"123456789012345678"`).
5. **Independent website promotion:** Updating `docs-site/control-analytics.js` to render per-metric selectable series (stopping the sum of unlike counters) and coverage indicators happens in a separate PR on `web/rob-bot-site-production` after `main` exports `schema_version: 2`, validated with shared golden JSON fixtures committed on each line.

---

## 5. Phased Delivery Blueprint & Completion Criteria

Each phase gets its own implementation plan in `docs/superpowers/plans/` and ships independently.

### Phase 1: Foundations + Ticket Analytics Vertical Slice

**Deliverables:**
- `src/marwie_bot/db/registry.py` + `migrations/env.py` importing all ORM models.
- `src/marwie_bot/db/types.py` (`UTCDateTime`) + SQLite PRAGMAs (`foreign_keys=ON`, `busy_timeout=5000`, `WAL` for writable file DBs) + `Database.read_session()` / `Database.unit_of_work()`.
- Alembic migration adding composite indexes + `guild_job_state` table + legacy SQLite timestamp normalization where needed.
- `BotRuntime` composition root in `src/marwie_bot/bot.py` with shared cached `ResourceService` and `FeatureConfigService`, typed settings parsers, atomic config updates, and explicit invalidation.
- Unified error hierarchy in `src/marwie_bot/shared/errors.py` + live authorization recheck seam.
- **Vertical slice:** `AnalyticsQueryService` + `RangeReport` + event-based Ticket Analytics (counting `ticket_events`, computing distinct closures, reopens, backlog, and median close time) + `features/analytics/render.py` + `schema_version: 2` export in `ControlPlaneCog._refresh_snapshot`.

**Phase 1 completion criteria (all MUST pass):**
- File-backed migrated SQLite test proves: reopening a closed ticket preserves the historical closure count in `tickets_closed` and increments `tickets_reopened`.
- File-backed migrated SQLite test under `TZ=Asia/Manila` proves UTC boundary inclusion `[start, end)` works identically for SQL-defaulted and Python-written rows.
- Concurrent SQLite connection test proves WAL + `busy_timeout` handles overlapping bot and Control reads/writes cleanly, and conditional `claim_next` prevents double-claiming.
- `page_revisions` test proves changing `snapshot["analytics"]` leaves every page revision hash unchanged.
- `alembic upgrade head` succeeds on a clean database and on a database upgraded from existing revision `20260909_0007`.

### Phase 2: Passive Telemetry Pilot + Display Upgrade

**Deliverables:**
- Alembic migration adding `guild_activity_hourly`, `guild_activity_daily`, and `telemetry_coverage`.
- `TelemetryCollector`, `TelemetryWriter`, privacy channel eligibility filter, transient voice session tracker with `before.channel == after.channel` early exit, startup/shutdown reconciliation, and daily rollup + 90d/365d pruning job.
- `src/marwie_bot/shared/formatting.py` (truncation, timestamps, sparklines, `PaginatedEmbedView`).
- Interactive `/analytics` view (range selector + category tabs + coverage display), tie-consistent paginated `/leaderboard`, distinct `/rank` vs `/profile` renderers, paginated `/history`, and complete `/setup status` showing feature flags and overrides.
- Update `docs/commands.md` for all command parameter or behavior changes.

**Phase 2 completion criteria (all MUST pass):**
- Privacy test proves zero `user_id` or message content enters `guild_activity_hourly`, `guild_activity_daily`, or `telemetry_coverage`, and excluded/private/ticket/anonymous channels produce zero increments.
- Backpressure test proves a simulated DB write failure drops/coalesces telemetry cleanly after the retry budget, records `degraded_drops` in `telemetry_coverage`, and does not block concurrent business writes.
- Restart test proves downtime > 2 minutes records a `downtime_gap` row and marks affected `RangeReport.coverage` as `partial` instead of `complete`.
- Voice test proves mute/deafen (`before.channel == after.channel`) performs zero DB calls and zero workspace creation.
- All Discord renderers pass pure unit tests verifying Discord embed character/field limits and exact tie-rank consistency between `/rank` and `/leaderboard`.
- Golden JSON fixture exported from Python validates against the `schema_version: 2` contract (zero unstringified snowflakes, explicit `None` vs `0`, backward-compatible legacy keys).

### Phase 3: Risk-Ordered Feature Migrations

Migrate remaining features onto Layer 1 patterns in strict risk order:

1. **Quizzes:** Atomic `unit_of_work` combining `quiz_answers` insert + `reputation_events`/`reputation_totals` award; explicit `result_posted_at` for restart-safe close announcements; move `last_posted_at` to `guild_job_state`.
2. **AI Updates:** Separate `delivery_status` from `dedupe_key` so failed Discord sends retry without silent drops; advance `last_checked_at` only on successful fetch; add per-source fault isolation.
3. **Moderation:** Audit durability for `/timeout`, `/kick`, `/ban`, `/unban`; extract `moderation/render.py` for audit embeds, DMs, and paginated `/history`.
4. **Reputation:** Atomic SQL upsert for `reputation_totals` + race-safe cooldown guard; move role sync out of `ReputationCog._sync_roles` into a shared `ReputationRoleSyncService` called by both `ReputationCog` and `ControlActionExecutor`.
5. **Tickets, Voice, Showcase, Coworking, Anonymous:** Move multi-step workflows out of cogs; replace `get_cog()` view lookups with injected callbacks; add `completed_at`/`delivery_status` to Pomodoro; add per-guild fault isolation to Showcase loop; migrate `PageSaveExecutor` off ambient `_ManagedAsyncSession` and remove ambient commit deferral.

**Phase 3 completion criteria:**
- Zero references to `_rob_defer_commit`, `get_cog("TicketsCog")`, `get_cog("ReputationCog")`, or duplicate `_DEFAULT_THRESHOLDS` remain in `src/marwie_bot/`.
- Simulated mid-workflow failure tests prove quiz answer rollback rolls back reputation, failed AI Discord send does not permanently suppress item delivery, and per-guild loop exceptions do not halt sibling guilds.

---

## 6. Verification Gates (Required for Every Implementation PR)

Run and report actual command output for all gates:

```bash
pytest
ruff check .
ruff format --check .
mypy src tests
python -m compileall -q src tests migrations main.py
alembic upgrade head
```

Additional mandatory checks when touching timestamps, Control snapshots, or SQLite/Postgres persistence:

```bash
TZ=Asia/Manila pytest tests/test_analytics*.py tests/test_control*.py
```

When `TEST_POSTGRES_URL` is available, run the migration and persistence parity test suite against PostgreSQL as well.

---

## 7. Context Pointers (Load Only for Matching Branches)

| When your task touches... | Read these files first |
| --- | --- |
| Bot startup, intents, extensions, error tree | `src/marwie_bot/bot.py`, `src/marwie_bot/config/settings.py`, `src/marwie_bot/shared/confirmations.py`, `src/marwie_bot/shared/errors.py` |
| Sessions, transactions, SQLite PRAGMAs, migrations | `src/marwie_bot/db/session.py`, `src/marwie_bot/db/models.py`, `migrations/env.py` |
| Resource mappings, feature flags, `/setup status` | `src/marwie_bot/config/resources.py`, `src/marwie_bot/features/configuration/service.py`, `src/marwie_bot/features/configuration/repository.py`, `src/marwie_bot/features/configuration/cog.py` |
| Analytics queries, embeds, scheduled reports | `src/marwie_bot/features/analytics/service.py`, `src/marwie_bot/features/analytics/cog.py`, `tests/test_analytics_workflows_wave9.py` |
| Control snapshot export, page saves, revisions | `src/marwie_bot/features/control_plane/cog.py`, `src/marwie_bot/features/control_plane/snapshot.py`, `src/marwie_bot/features/control_plane/page_revisions.py`, `src/marwie_bot/features/control_plane/page_save_executor.py`, `src/marwie_bot/features/control_plane/repository.py` |
| Web Control analytics consumer (on `web/rob-bot-site-production` only) | `docs-site/control-analytics.js`, `api/_lib/control.js`, `web-tests/control-analytics-workflows.test.js` |
| Risk-ordered feature migrations (Phase 3) | `src/marwie_bot/features/tickets/{cog,service,repository,views}.py`, `src/marwie_bot/features/quizzes/{cog,service,repository}.py`, `src/marwie_bot/features/ai_updates/{cog,repository}.py`, `src/marwie_bot/features/reputation/{cog,service,repository}.py`, `src/marwie_bot/features/voice/cog.py`, `src/marwie_bot/features/moderation/{cog,compromise_trap}.py` |
