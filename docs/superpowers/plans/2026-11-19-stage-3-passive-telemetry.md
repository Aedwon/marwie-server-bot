# Stage 3 Implementation Plan: Privacy-Bounded Passive Guild Telemetry

> **For agentic workers:** Execute tasks strictly in order using TDD (write failing test -> confirm expected failure -> write smallest passing implementation -> run focused tests -> run `scripts/verify.py`). Never run `alembic upgrade head` against `./data/marwie.db`.

Date: 2026-11-19
Status: locked (critiqued by GPT-6.2 Sol High; ready for Stage Orchestrator execution)
Critical path: `docs/superpowers/plans/2026-11-19-critical-path.md`
Depends on: `docs/superpowers/plans/2026-11-19-stage-2-analytics-and-export.md` (Stage 2 complete; migration `20261119_0009` applied)
Specs:
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`

**Goal:** Add lean, opt-in, privacy-bounded passive guild telemetry (hourly message counts and observed voice minutes, atomic complete-UTC-day 90-day hourly -> 365-day daily rollups, positive coverage tracking with honest `complete` / `partial` / `unavailable` status) designed cleanly for a 1,700-member low-activity server on local SQLite, and surface it through `AnalyticsService`.

**Architecture:** Discord listeners (`on_message`, `on_voice_state_update`) perform O(1) cached channel eligibility checks (rejecting private channels AND private threads, invalidated on channel/role updates and Control/Discord config writes) and update one single bounded in-memory `TelemetryCollector` without hitting the database. One flush loop inside `AnalyticsCog` flushes aggregated hourly deltas and extends positive `healthy` coverage spans every 15 seconds (plus on disconnect and graceful shutdown) using dialect-portable atomic SQL upserts (`sa.case` for max where needed, zero unrendered `peak_voice_members`/`member_count_sample` bloat). Disconnect hooks immediately stop transient voice accrual so offline time never becomes phantom voice minutes.

**Tech Stack:** Python 3.12, discord.py 2.6, SQLAlchemy 2.0 async, Alembic, SQLite WAL / PostgreSQL portable upserts.

## Global Constraints

- `intents.message_content` and `intents.members` remain disabled/unrequired for telemetry.
- Zero `user_id` or message text is EVER written to `guild_activity_hourly`, `guild_activity_daily`, or `telemetry_coverage`.
- Default-deny channel filter: passive collection is off (`passive_enabled=False`) unless explicitly enabled for a guild; sensitive channels (moderation, message logs, bot logs, tickets, ticket category, anonymous, compromise trap, ignored channels) are always excluded regardless of allowlist, AND `@everyone` `view_channel=True` is required even in `allowlist_mode="explicit"` to prevent accidentally enabling telemetry on private staff channels.
- Listener read performance: use a dedicated, read-only, short-TTL (15s) per-guild channel-eligibility cache strictly inside passive `on_message` and `on_voice_state_update` handlers (never shared with Control snapshots, page revisions, or write preflights), invalidated after committed `/setup telemetry` writes.
- Passive telemetry MUST NEVER block slash commands, moderation actions, or Control queue draining.
- Retention: 90 days for `guild_activity_hourly`, rolled up into `guild_activity_daily` retained for 365 days.
- Keep `on_voice_state_update` fast by exiting immediately on `before.channel == after.channel`.
- Update `docs/commands.md` if any setup command option is added or changed.

---

## File Table

| Path | Action | Purpose |
| --- | --- | --- |
| `src/marwie_bot/features/analytics/telemetry_models.py` | create | ORM models: `GuildActivityHourly`, `GuildActivityDaily`, `TelemetryCoverage` using `UTCDateTime` |
| `src/marwie_bot/db/registry.py` | modify | Register `marwie_bot.features.analytics.telemetry_models` |
| `migrations/versions/20261119_0010_passive_guild_telemetry.py` | create | Revises `20261119_0009`; create `guild_activity_hourly`, `guild_activity_daily`, `telemetry_coverage` tables and indexes |
| `src/marwie_bot/features/analytics/telemetry_repository.py` | create | Portable atomic SQL upserts for hourly deltas, atomic complete-UTC-day rollup + pruning, positive `healthy` + `downtime_gap` + `degraded_drops` coverage interval recording, and range reads |
| `src/marwie_bot/features/analytics/telemetry_filter.py` | create | Pure default-deny channel/thread eligibility evaluator (rejecting private threads and non-public channels) + sensitive resource key exclusion set + 15s read-only listener cache with invalidation |
| `src/marwie_bot/features/analytics/telemetry_collector.py` | create | Single bounded in-memory `TelemetryCollector` (message counter deltas, transient voice presence tracker, hour-boundary splitting, disconnect freeze, cap & drop accounting, positive coverage flush & startup reconciliation) |
| `src/marwie_bot/features/analytics/cog.py` | modify | Attach passive `on_message`, `on_voice_state_update`, `on_disconnect`, `on_guild_channel_update`, `on_guild_role_update`, `on_ready` reconciliation, and single 15s flush/daily-rollup loop (honoring `enable_background_tasks` and `cutover_read_only`) |
| `src/marwie_bot/features/control_plane/cog.py` | modify | Invalidate passive listener eligibility cache after Control `set_feature` / `set_resource` / `set_log_exclusions` / `save_page` actions complete |
| `src/marwie_bot/features/analytics/repository.py` | modify | Query `guild_activity_hourly`, `guild_activity_daily`, and `telemetry_coverage` to populate `human_messages`, `voice_member_minutes`, and `CoverageSummary` in `RangeReport` |
| `src/marwie_bot/features/analytics/service.py` | modify | Integrate passive bucket series and coverage summaries into `range_report()` and `dashboard()` |
| `src/marwie_bot/features/configuration/cog.py` | modify | Add `/setup telemetry` (manage_guild / administrator) to toggle guild passive telemetry and configure allowlist mode or allowed channels cleanly |
| `src/marwie_bot/runtime.py` | modify | Construct and expose `telemetry_repo` and `telemetry_collector` on `BotRuntime`; flush on `bot.close()` |
| `src/marwie_bot/bot.py` | modify | Trigger graceful `runtime.telemetry_collector` final flush before closing database in `MarwieBot.close()` |
| `docs/commands.md` | modify | Document `/setup telemetry` accurately (syntax, permissions, privacy rules, examples) |
| `tests/test_passive_telemetry.py` | create | Tests for migration `0009`, default-deny channel filter, zero-PII schema check, hour-splitting voice accounting, `before.channel == after.channel` early exit, batch flush & backpressure drop accounting, restart downtime gap reconciliation, 90d/365d rollup & pruning, and `RangeReport` coverage integration |

---

## Tasks

### Task 1: Telemetry ORM Models, Registry Registration, and Migration `20261119_0010`

**Files:**
- Create: `src/marwie_bot/features/analytics/telemetry_models.py`
- Modify: `src/marwie_bot/db/registry.py`
- Create: `migrations/versions/20261119_0010_passive_guild_telemetry.py`
- Create: `tests/test_passive_telemetry.py`

**Interfaces:**
- Produces ORM tables (pruned to rendered metrics only; unrendered `peak_voice_members` and `member_count_sample` deferred):
  - `guild_activity_hourly(guild_id, bucket_start, human_messages, voice_member_minutes, updated_at)` PK `(guild_id, bucket_start)`
  - `guild_activity_daily(guild_id, bucket_day, human_messages, voice_member_minutes, hours_covered, updated_at)` PK `(guild_id, bucket_day)`
  - `telemetry_coverage(id, guild_id, metric_family, window_start, window_end, status, dropped_events, detail)` with index `ix_telemetry_coverage_guild_family_start` on `(guild_id, metric_family, window_start)`

- [ ] **Step 1: Write failing tests in `tests/test_passive_telemetry.py`**
  - Verify migration `20261119_0010` applies cleanly on both fresh SQLite DB and DB upgraded from `20261119_0009`.
  - Privacy schema assertion: inspect all columns of `guild_activity_hourly`, `guild_activity_daily`, and `telemetry_coverage` and assert NONE of `"user_id"`, `"author_id"`, `"content"`, `"message_id"`, or `"channel_id"` exist.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_passive_telemetry.py -v`
- [ ] **Step 3: Implement `telemetry_models.py`, register in `db/registry.py`, write migration `20261119_0010`**
- [ ] **Step 4: Verify Task 1**
  - Run: `.venv/bin/pytest tests/test_passive_telemetry.py tests/test_architecture_contracts.py -v`
  - Expected: PASS (ORM registry + Alembic parity contracts remain green).

---

### Task 2: Default-Deny Channel & Thread Privacy Filter (`telemetry_filter.py`)

**Files:**
- Create: `src/marwie_bot/features/analytics/telemetry_filter.py`
- Modify: `tests/test_passive_telemetry.py`

**Interfaces:**
- Produces:
  - `SENSITIVE_RESOURCE_KEYS: frozenset[ResourceKey]` (moderation log, message log, bot log, ticket panel, ticket logs, ticket category, anon questions, anon messages panel/submissions/audit log, compromised account trap)
  - `is_channel_eligible(*, channel_id: int, category_id: int | None, is_private_thread: bool, everyone_can_view: bool, analytics_config: AnalyticsFeatureConfig, ignored_log_channel_ids: frozenset[int], sensitive_channel_ids: frozenset[int], sensitive_category_ids: frozenset[int]) -> bool`
  - `ListenerEligibilityCache(resources, features, *, ttl_seconds=15.0)` with explicit `.invalidate(guild_id)` called on `/setup telemetry`, Discord channel/role permission updates, and Control config/resource writes.

- [ ] **Step 1: Write failing unit tests for every privacy exclusion rule**
  - `passive_enabled=False` -> always `False`.
  - `is_private_thread=True` -> always `False` even when parent channel is public and allowlisted.
  - Any sensitive mapped channel (audit log, ticket log, anonymous submissions, trap channel) -> always `False` even if explicitly placed in `allowed_channel_ids`.
  - Any channel under `TICKET_CATEGORY` -> always `False`.
  - Any channel in `message_logs.ignored_channel_ids` or `analytics.excluded_channel_ids` -> always `False`.
  - `allowlist_mode="explicit"`: `True` only when `everyone_can_view=True` AND `channel_id in allowed_channel_ids` AND none of the exclusions match (private channels remain excluded even if explicitly allowlisted).
  - `allowlist_mode="public_non_sensitive"`: `True` only when `everyone_can_view=True` and none of the exclusions match.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_passive_telemetry.py -k filter -v`
- [ ] **Step 3: Implement `src/marwie_bot/features/analytics/telemetry_filter.py`**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 3: Atomic `SQLAlchemyTelemetryRepository` (Upserts, Positive Coverage, Atomic Daily Rollup & Pruning)

**Files:**
- Create: `src/marwie_bot/features/analytics/telemetry_repository.py`
- Modify: `tests/test_passive_telemetry.py`

**Interfaces:**
- Produces:
  - `HourlyActivityDelta(guild_id, bucket_start, human_messages, voice_member_minutes)`
  - `SQLAlchemyTelemetryRepository(database: Database)` with:
    - `flush_hourly_deltas(deltas: Sequence[HourlyActivityDelta], *, now: datetime, session=None) -> int` (dialect-safe `ON CONFLICT (guild_id, bucket_start) DO UPDATE`, adding `human_messages` and `voice_member_minutes` cleanly on both SQLite and PostgreSQL)
    - `extend_healthy_coverage(guild_id, metric_family, window_start, window_end, *, session=None) -> None` (records or extends contiguous positive `healthy` coverage spans so pre-opt-in, pruned, or disconnected time can NEVER masquerade as measured zero!)
    - `record_coverage(guild_id, metric_family, window_start, window_end, status, *, dropped_events=0, detail=None, session=None) -> None`
    - `rollup_and_prune(now: datetime, *, hourly_retention_days: int = 90, daily_retention_days: int = 365) -> tuple[int, int]` (rolls up ONLY complete UTC days strictly before `cutoff_midnight_utc` and deletes rolled-up hourly rows inside **one atomic `unit_of_work`**!)
    - `hourly_series(guild_id, start, end) -> list[HourlyActivityRow]`
    - `daily_series(guild_id, start, end) -> list[DailyActivityRow]`
    - `coverage_windows(guild_id, metric_family, start, end) -> list[CoverageWindowRow]`

- [ ] **Step 1: Write failing file-backed migrated SQLite tests in `tests/test_passive_telemetry.py`**
  - Test repeated `flush_hourly_deltas` on the same `(guild_id, bucket_start)` adds message/voice deltas atomically.
  - Test `rollup_and_prune` rolls up ONLY complete UTC days strictly older than 90 days into `guild_activity_daily` atomically (leaving partial boundary day untouched in hourly), deletes rolled-up hourly rows in the same transaction, and deletes daily rows older than 365 days without touching recent rows.
  - Test positive coverage computation: pre-opt-in days with zero `healthy` coverage rows report `status == "unavailable"` and `human_messages is None` (NOT measured zero!); covered days with zero messages report `status == "complete"` and `human_messages == 0`; days partially covered or containing `downtime_gap` / `degraded_drops` report `status == "partial"` with accurate `covered_ratio`.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_passive_telemetry.py -k repository -v`
- [ ] **Step 3: Implement `src/marwie_bot/features/analytics/telemetry_repository.py`**
  - Use SQLAlchemy dialect insert helpers (`sqlite_insert` / `pg_insert` selected by `session.bind.dialect.name`) and ANSI `sa.case` where conditional updates are needed so SQLite and PostgreSQL behave identically.
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 4: Single Bounded `TelemetryCollector`, Transient Voice Tracker, and Disconnect/Startup Reconciliation

**Files:**
- Create: `src/marwie_bot/features/analytics/telemetry_collector.py`
- Modify: `src/marwie_bot/runtime.py`
- Modify: `src/marwie_bot/bot.py`
- Modify: `src/marwie_bot/features/analytics/cog.py`
- Modify: `src/marwie_bot/features/control_plane/cog.py`
- Modify: `tests/test_passive_telemetry.py`

**Interfaces:**
- Produces:
  - `TelemetryCollector(repository, job_state, *, clock=utc_now, max_pending_keys=4096, max_flush_retries=4)` with:
    - `record_human_message(guild_id: int, at: datetime) -> None` (synchronous O(1), zero DB calls)
    - `on_voice_join(guild_id: int, user_id: int, channel_id: int, at: datetime) -> None`
    - `on_voice_leave(guild_id: int, user_id: int, at: datetime) -> None`
    - `on_disconnect(at: datetime) -> None` (credits live voice elapsed time up to `at` and clears transient voice sessions immediately so gateway downtime NEVER accrues phantom voice minutes!)
    - `seed_voice_occupancy(guild_id: int, active_members: Sequence[tuple[int, int]], at: datetime) -> None`
    - `reconcile_startup(guild_ids: Sequence[int], now: datetime, *, gap_threshold_seconds: int = 120) -> None` (checks `guild_job_state` `telemetry.heartbeat`, records `downtime_gap` if offline > 2 minutes)
    - `flush_once(active_guild_ids: Sequence[int]) -> int` (credits active voice elapsed minutes up to `now`, flushes pending hourly deltas AND extends positive `healthy` coverage spans for enabled guilds in one short `unit_of_work`, updates `telemetry.heartbeat`, handles retry budget and `degraded_drops` cleanly)
    - `shutdown_flush(active_guild_ids: Sequence[int]) -> None` (freezes voice accrual and performs one final best-effort flush before DB close)

- [ ] **Step 1: Write failing tests in `tests/test_passive_telemetry.py`**
  - Test voice session crossing a UTC hour boundary (`10:45` to `11:20`) splits minutes accurately: 15 minutes into `10:00` bucket, 20 minutes into `11:00` bucket.
  - Test `on_disconnect` stops voice accrual immediately so 30 minutes of offline time produces zero phantom voice minutes.
  - Test backpressure: simulate repository raising `OperationalError` 5 consecutive times; verify deltas retry up to `max_flush_retries`, then drop cleanly, record `degraded_drops` with `dropped_events > 0`, and recover on the next healthy flush without crashing the loop.
  - Test cap protection: exceeding `max_pending_keys` drops new keys gracefully and increments drop counters.
  - Test startup reconciliation: when `telemetry.heartbeat` is 15 minutes old, `reconcile_startup` writes a `downtime_gap` coverage row for `[last_healthy_at, now)` and seeds live voice members starting at `now`.
  - Test `AnalyticsCog.on_voice_state_update` exits immediately when `before.channel == after.channel`.
  - Test privacy cache invalidation on Discord `on_guild_channel_update`, `on_guild_role_update`, and Control action completion.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_passive_telemetry.py -k collector -v`
- [ ] **Step 3: Implement `telemetry_collector.py` and wire into `BotRuntime`, `MarwieBot.close()`, `AnalyticsCog`, and `ControlPlaneCog`**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 5: Wire Passive Telemetry and Coverage Into `AnalyticsService` + `/setup telemetry`

**Files:**
- Modify: `src/marwie_bot/features/analytics/repository.py`
- Modify: `src/marwie_bot/features/analytics/service.py`
- Modify: `src/marwie_bot/features/configuration/cog.py`
- Modify: `docs/commands.md`
- Modify: `tests/test_passive_telemetry.py`

**Interfaces:**
- Produces:
  - `/setup telemetry enabled:<bool> [mode:explicit|public_non_sensitive] [add_channel:<TextChannel|VoiceChannel>] [remove_channel:<TextChannel|VoiceChannel>]` (Administrator only)
  - `RangeReport` populates `human_messages` and `voice_member_minutes` from `guild_activity_hourly` (and `guild_activity_daily` for `all`/historical windows beyond 90 days) when enabled, and `None` when unavailable.
  - `RangeReport.coverage["messages"]` and `coverage["voice"]` accurately report `unavailable` (when disabled), `partial` (when any `downtime_gap` or `degraded_drops` overlaps `[start, end)`), or `complete` (when healthy with zero gaps/drops).

- [ ] **Step 1: Write failing integration tests in `tests/test_passive_telemetry.py`**
  - Guild with `passive_enabled=False`: `RangeReport.totals.human_messages is None`, `coverage["messages"].status == "unavailable"`.
  - Guild with `passive_enabled=True` and healthy coverage but zero messages: `totals.human_messages == 0`, `coverage["messages"].status == "complete"`.
  - Guild with `passive_enabled=True`, 12 messages, and a 30-minute `downtime_gap`: `totals.human_messages == 12`, `coverage["messages"].status == "partial"`, `gap_count == 1`.
  - Test `/setup telemetry` updates `AnalyticsFeatureConfig` atomically without clobbering `enabled` flag or sibling keys.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_passive_telemetry.py -k "coverage or setup_telemetry" -v`
- [ ] **Step 3: Implement repository/service passive merge, `/setup telemetry`, and update `docs/commands.md`**
- [ ] **Step 4: Run Stage 3 full verification gate**
  - Run: `.venv/bin/python scripts/verify.py` (confirms command manual parity test passes for `/setup telemetry` too!)
  - Update `docs/superpowers/plans/2026-11-19-critical-path.md` marking Stage 3 `[x]`.
