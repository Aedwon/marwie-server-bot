# Stage 2 Implementation Plan: Authoritative Analytics Read Model, Ticket Slice, and Control Export v2

> **For agentic workers:** Execute tasks strictly in order using TDD (write failing test -> confirm expected failure -> write smallest passing implementation -> run focused tests -> run `scripts/verify.py`). Never run `alembic upgrade head` against `./data/marwie.db`.

Date: 2026-11-19
Status: locked (critiqued by GPT-6.2 Sol High; ready for Stage Orchestrator execution)
Critical path: `docs/superpowers/plans/2026-11-19-critical-path.md`
Depends on: `docs/superpowers/plans/2026-11-19-stage-0-1-foundations.md` (Stage 0 and Stage 1 complete)
Specs:
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`

**Goal:** Build one authoritative, multi-range analytics read model backed by canonical feature facts (starting with event-based ticket analytics that survive ticket reopens), shared pure formatting primitives, fault-isolated weekly reporting tracked in `guild_job_state`, and the backward-compatible `schema_version: 2` Control export payload verified with golden JSON fixtures.

**Architecture:** One single `AnalyticsService` delegates SQL reads to `SQLAlchemyAnalyticsRepository` and produces typed, immutable `RangeReport` and `AnalyticsDashboardV2` DTOs over exact rolling half-open UTC intervals ending at `now` (`1d` = `[now-24h, now)` in 24x1h slices, `3d` = `[now-72h, now)` in 12x6h slices, `7d` = `[now-168h, now)` in 7x24h slices, `2w` = `[now-14d, now)` in 14x24h slices, `1m` = `[now-30d, now)` in 30x24h slices, `all` = `[earliest, now)` in 1..12 contiguous slices). Both `features/analytics/render.py` (Discord) and `ControlPlaneCog._refresh_snapshot` (Control export) consume these exact DTOs. Existing `AnalyticsService.weekly()` preserves `[now-168h, now)` parity identically.

**Tech Stack:** Python 3.12, SQLAlchemy 2.0 async, discord.py 2.6, pytest, ruff, mypy.

## Global Constraints

- Half-open UTC intervals `[period_start, period_end)` everywhere.
- Never compute historical ticket closures from mutable `tickets.closed_at`; always count `ticket_events` rows (`event = 'opened'`, `'closed'`, and `event IN ('open', 'reopened')` to capture both historical reopen events written by `TicketService.reopen()` as `'open'` and any future `'reopened'` events).
- Always preserve ratio numerator (`quiz_correct`) and denominator (`quiz_answers`) separately; compute `quiz_accuracy = correct / total` per window (`None` when `total == 0`).
- Never select or join `user_id` from `anonymous_questions` or `anonymous_messages` inside analytics queries.
- Count only published anonymous records (`message_id IS NOT NULL`; explicitly document published count as `message_id IS NOT NULL`).
- Never sum unlike metric families into a combined counter.
- Keep `page_revisions` completely independent of `snapshot["analytics"]`.
- Never modify `api/`, `docs-site/`, or `web-tests/` on `main`.
- Keep all prose aligned with `AGENTS.md` (plain language, no em dashes, use `instead of`).

---

## File Table

| Path | Action | Purpose |
| --- | --- | --- |
| `src/marwie_bot/features/analytics/models.py` | create | Typed read-model DTOs (`RangeKey`, `CoverageStatus`, `RatioValue`, `CoverageSummary`, `MetricBucket`, `RangeReport`, `AnalyticsDashboardV2`) and JSON serializers |
| `src/marwie_bot/features/analytics/repository.py` | create | `AnalyticsRepository` protocol and `SQLAlchemyAnalyticsRepository` querying canonical business tables and UTC buckets cleanly across SQLite and PostgreSQL |
| `src/marwie_bot/features/analytics/service.py` | modify | Upgrade single `AnalyticsService` producing `RangeReport`, `AnalyticsDashboardV2`, and backward-compatible `WeeklyAnalytics` |
| `src/marwie_bot/shared/formatting.py` | create | Pure Discord formatting helpers (safe truncation, Discord timestamps, duration formatting, ratio formatting, Unicode sparklines, `PaginatedEmbedView`) |
| `src/marwie_bot/features/analytics/render.py` | create | Pure Discord embed renderers for weekly reports and multi-range category summaries |
| `src/marwie_bot/features/analytics/cog.py` | modify | Use `render.py`, move `last_reported_at` checkpoint to `guild_job_state` (with one-time fallback read of legacy `feature_flags.config_json["last_reported_at"]`), add per-guild fault isolation to `automation_loop` |
| `src/marwie_bot/runtime.py` | modify | Wire `SQLAlchemyAnalyticsRepository` and upgraded `AnalyticsService` into `BotRuntime` |
| `src/marwie_bot/features/control_plane/cog.py` | modify | Publish `schema_version: 2` `analytics` payload via `runtime.analytics.dashboard(guild.id)` while preserving legacy top-level 7-day keys |
| `migrations/versions/20261119_0009_ticket_events_backfill.py` | create | Idempotent migration backfilling baseline `opened` / `closed` `ticket_events` rows ONLY for legacy `tickets` rows missing matching `ticket_events` (separate revision `20261119_0009` ahead of Stage 3's `20261119_0010`) |
| `tests/fixtures/analytics_v2_snapshot.json` | create | Golden JSON fixture proving backward-compatible `schema_version: 2` snapshot shape for Control consumers |
| `tests/test_analytics_read_model.py` | create | Comprehensive migrated file-backed SQLite tests for ticket reopen survival, exact UTC bucket alignment, ratio aggregation, anonymous privacy/published filtering, and `TZ=Asia/Manila` boundaries |
| `tests/test_formatting_and_analytics_render.py` | create | Pure unit tests for `shared/formatting.py` (truncation, sparklines, durations, pagination bounds) and `analytics/render.py` |
| `tests/test_analytics_control_export.py` | create | Tests for `schema_version: 2` export contract, legacy key compatibility, `page_revisions` invariance, stringified snowflakes, and golden fixture verification |
| `tests/test_analytics_workflows_wave9.py` | modify | Ensure ticket tests seed `ticket_events` cleanly alongside `tickets` while preserving all existing weekly contract assertions |

---

## Tasks

### Task 1: Analytics Read-Model DTOs and UTC Bucket Planner (`features/analytics/models.py`)

**Files:**
- Create: `src/marwie_bot/features/analytics/models.py`
- Test: `tests/test_analytics_read_model.py`

**Interfaces:**
- Produces:
  - `RangeKey = Literal["1d", "3d", "7d", "2w", "1m", "all"]`
  - `RANGE_KEYS: tuple[RangeKey, ...] = ("1d", "3d", "7d", "2w", "1m", "all")`
  - `CoverageStatus = Literal["complete", "partial", "unavailable"]`
  - `RatioValue(numerator: int, denominator: int)` with `.rate -> float | None`
  - `CoverageSummary(status, covered_ratio, gap_count, dropped_events, note=None)` with `.to_dict()`
  - `MetricBucket(...)` with `.quiz_accuracy -> RatioValue` and `.to_dict()`
  - `RangeReport(...)` with `.to_dict()` exposing both flat backward-compatible keys and v2 fields (`range_key`, `bucket_granularity`, `generated_at`, `tickets_reopened`, `tickets_closed_distinct`, `open_ticket_backlog`, `ticket_median_close_seconds`, `quiz_correct`, `anonymous_messages`, `human_messages`, `voice_member_minutes`, `coverage`, `series`)
  - `AnalyticsDashboardV2(ranges: dict[RangeKey, RangeReport], generated_at: datetime, default_range: RangeKey = "7d")` with `.to_snapshot() -> dict[str, Any]`
  - `plan_buckets(range_key: RangeKey, now: datetime, earliest: datetime | None = None) -> tuple[str, list[tuple[datetime, datetime]]]`

- [ ] **Step 1: Write failing unit tests for `plan_buckets`, `RatioValue`, `RangeReport.to_dict()`, and `AnalyticsDashboardV2.to_snapshot()`**
  - Verify exact bucket counts and UTC alignment: `1d` = 24x1h, `3d` = 12x6h, `7d` = 7x1d, `2w` = 14x1d, `1m` = 30x1d, `all` = 1..12 contiguous buckets covering `[earliest, now)`.
  - Verify `RatioValue(0, 0).rate is None` and `RatioValue(3, 4).rate == 0.75`.
  - Verify `AnalyticsDashboardV2.to_snapshot()` contains `schema_version == 2`, top-level legacy 7-day keys, `default_range == "7d"`, `generated_at` ending in `Z`, and all 6 keys under `ranges`.
- [ ] **Step 2: Run focused tests and confirm failure**
  - Run: `.venv/bin/pytest tests/test_analytics_read_model.py -v`
  - Expected: FAIL (`marwie_bot.features.analytics.models` missing).
- [ ] **Step 3: Implement `src/marwie_bot/features/analytics/models.py`**
  - Use `ensure_utc` from `marwie_bot.db.types` and format ISO timestamps consistently with `Z` suffix (`YYYY-MM-DDTHH:MM:SS.ffffffZ`).
- [ ] **Step 4: Run focused tests and verify PASS**
  - Run: `.venv/bin/pytest tests/test_analytics_read_model.py -v`

---

### Task 2: Canonical Event-Based `SQLAlchemyAnalyticsRepository` and `AnalyticsService` Upgrade

**Files:**
- Create: `src/marwie_bot/features/analytics/repository.py`
- Modify: `src/marwie_bot/features/analytics/service.py`
- Modify: `src/marwie_bot/runtime.py`
- Modify: `tests/test_analytics_workflows_wave9.py`
- Modify: `tests/test_analytics_read_model.py`

**Interfaces:**
- Produces:
  - `AnalyticsRepository` protocol and `SQLAlchemyAnalyticsRepository(database: Database)`
  - `AnalyticsService.weekly(guild_id: int, now: datetime | None = None) -> WeeklyAnalytics` (backward-compatible)
  - `AnalyticsService.range_report(guild_id: int, range_key: RangeKey = "7d", now: datetime | None = None) -> RangeReport`
  - `AnalyticsService.dashboard(guild_id: int, now: datetime | None = None) -> AnalyticsDashboardV2`
  - `TicketOperationalSummary(opened: int, closed_events: int, closed_distinct: int, reopened: int, open_backlog: int, median_close_seconds: int | None)`

- [ ] **Step 1: Write failing file-backed migrated SQLite tests in `tests/test_analytics_read_model.py`**
  - **Ticket reopen survival test:** Create a ticket via `SQLAlchemyTicketRepository`, close it, then reopen it (which clears `tickets.closed_at` to `None`). Assert `range_report(guild_id, "7d")` reports `tickets_opened == 1`, `tickets_closed == 1`, `tickets_closed_distinct == 1`, `tickets_reopened == 1`, `open_ticket_backlog == 1`, and `ticket_median_close_seconds is not None`.
  - **Ratio denominator test:** Seed bucket 1 with 1/1 correct (100%) and bucket 2 with 0/3 correct (0%). Assert range `quiz_accuracy == RatioValue(1, 4)` (`0.25`, NOT the broken bucket average `0.50`).
  - **Anonymous privacy and publication test:** Seed one unpublished `AnonymousQuestion(message_id=None)` and one published `AnonymousQuestion(message_id=999)`, plus one published `AnonymousMessage(kind='post', message_id=1001)`. Assert `anonymous_questions == 1`, `anonymous_messages == 1`, and verify repository query never references `user_id`.
  - **Breakdown and cross-guild isolation test:** Seed rows for guild 1 and guild 2 across moderation, tickets, quizzes, anonymous, and reputation; verify guild 1 report excludes guild 2 completely.
  - **Timezone boundary test:** Run under `TZ=Asia/Manila` verifying exact `[period_start, period_end)` inclusion/exclusion at microsecond edges.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_analytics_read_model.py -v`
  - Expected: FAIL (`repository.py` / `range_report` missing).
- [ ] **Step 3: Implement `repository.py` and upgrade `service.py`**
  - For a 1,700-member low-activity server, fetch guild-scoped timestamps/minimal scalar columns within `[earliest_window_start, period_end)` in one short `read_session()` per query and bucket them cleanly in Python using exact `UTCDateTime` values (avoiding giant dialect-specific `CASE WHEN` SQL matrices that scan the same table 80 times!).
  - Compute `ticket_median_close_seconds` by pairing each `closed` `ticket_events` row inside `[period_start, period_end)` with that ticket's `opened` event (or `tickets.created_at`) **even when the ticket was opened BEFORE `period_start`**, using `statistics.median`. Also test cross-window open-before-window / close-inside-window pairing explicitly!
  - Create dedicated idempotent migration `migrations/versions/20261119_0009_ticket_events_backfill.py` (revises `20261119_0008`) backfilling missing baseline `opened` / `closed` `ticket_events` for any legacy `tickets` row lacking them (zero data loss, clean no-op downgrade).
  - Return `human_messages = None`, `voice_member_minutes = None`, and `coverage["messages"].status == "unavailable"` / `coverage["voice"].status == "unavailable"` until Stage 3 wires passive telemetry.
  - Keep `WeeklyAnalytics` intact and backed by the same canonical repository so `tickets_closed` reflects `ticket_events` closures even on `weekly()`.
  - Wire the repository-backed `AnalyticsService` in `BotRuntime.create()`.
- [ ] **Step 4: Run focused tests + existing wave9 tests**
  - Run: `TZ=Asia/Manila .venv/bin/pytest tests/test_analytics_read_model.py tests/test_analytics_workflows_wave9.py -v`
  - Expected: PASS.

---

### Task 3: Shared Discord Formatting Primitives (`shared/formatting.py`) and `analytics/render.py`

**Files:**
- Create: `src/marwie_bot/shared/formatting.py`
- Create: `src/marwie_bot/features/analytics/render.py`
- Create: `tests/test_formatting_and_analytics_render.py`

**Interfaces:**
- Produces in `src/marwie_bot/shared/formatting.py`:
  - `truncate_text(text: str, limit: int) -> str`
  - `discord_timestamp(value: datetime, style: Literal["f", "F", "d", "D", "t", "T", "R"] = "f") -> str`
  - `format_duration(seconds: int | None) -> str` (for example `"1h 24m"`, `"42s"`, `"Unavailable"`)
  - `format_ratio(ratio: RatioValue, *, empty_label: str = "No answers") -> str` (for example `"75% (3/4)"`)
  - `render_sparkline(values: Sequence[int | None]) -> str` (8-level Unicode `▁▂▃▄▅▆▇█`, `"·"` for missing buckets, `"-"` for empty series)
  - `PaginatedEmbedView(discord.ui.View)` bound to `invoker_id`, `pages: Sequence[discord.Embed]`, `timeout: float = 120.0`, deterministic Prev/Next buttons disabling cleanly on timeout or single-page lists
- Produces in `src/marwie_bot/features/analytics/render.py`:
  - `AnalyticsCategory = Literal["overview", "operations", "community", "activity"]`
  - `render_weekly_analytics_embed(report: RangeReport) -> discord.Embed`
  - `render_analytics_embed(report: RangeReport, *, category: AnalyticsCategory = "overview") -> discord.Embed`

- [ ] **Step 1: Write failing pure unit tests in `tests/test_formatting_and_analytics_render.py`**
  - Test `truncate_text` respects exact limits including edge cases (`limit <= 3`, empty string).
  - Test `format_duration` (`None`, `0`, `45`, `125`, `3660`, `90000`).
  - Test `render_sparkline` (all zeros, monotonic climb, mixed `None` and ints, empty input).
  - Test `PaginatedEmbedView` rejects clicks from non-invoker users, clamps page index cleanly, disables Prev on page 0 and Next on last page, and disables all items on timeout.
  - Test `render_analytics_embed` for all 4 categories (`overview`, `operations`, `community`, `activity`), verifying Discord field length limits (`<= 1024`), description limits (`<= 4096`), total embed length (`<= 6000`), coverage footer shown when `status != "complete"`, and explicit `"Not enabled"` label when passive metrics are `None` vs `"0"` when covered zero.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_formatting_and_analytics_render.py -v`
  - Expected: FAIL (`shared.formatting` / `analytics.render` missing).
- [ ] **Step 3: Implement `shared/formatting.py` and `features/analytics/render.py`**
- [ ] **Step 4: Run focused tests and verify PASS**
  - Run: `.venv/bin/pytest tests/test_formatting_and_analytics_render.py -v`

---

### Task 4: Analytics Cog Checkpoint Migration (`guild_job_state`) and Per-Guild Fault Isolation

**Files:**
- Modify: `src/marwie_bot/features/analytics/cog.py`
- Modify: `tests/test_analytics_read_model.py`

**Interfaces:**
- Uses `job_state: JobStateRepository` with `job_key = "analytics.weekly_report"`.
- Preserves compatibility with legacy `feature_flags.config_json["last_reported_at"]` as a fallback if no `guild_job_state` row exists yet so upgrading never triggers a duplicate immediate weekly post!

- [ ] **Step 1: Write failing tests in `tests/test_analytics_read_model.py`**
  - Test `_post_weekly_if_due` stores checkpoint in `guild_job_state` (NOT `feature_flags.config_json`), respects legacy `feature_flags.config_json["last_reported_at"]` on first run after upgrade, and renders using `render_weekly_analytics_embed`.
  - Test `automation_loop` isolates exceptions per guild: if guild 1 raises `discord.HTTPException` or `RuntimeError`, guild 2 still receives its weekly report and guild 1's failure is recorded in `guild_job_state.last_error`.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_analytics_read_model.py -v`
- [ ] **Step 3: Update `src/marwie_bot/features/analytics/cog.py`**
  - Remove inline `_embed` method; delegate to `render_weekly_analytics_embed`.
  - Read/write `analytics.weekly_report` checkpoint in `guild_job_state`.
  - Wrap each guild inside `automation_loop` with `try/except Exception:` logging `guild_id`.
- [ ] **Step 4: Run focused tests and verify PASS**
  - Run: `.venv/bin/pytest tests/test_analytics_read_model.py -v`

---

### Task 5: Control Export v2 Contract and Golden Fixture Verification

**Files:**
- Modify: `src/marwie_bot/features/control_plane/cog.py`
- Create: `tests/fixtures/analytics_v2_snapshot.json`
- Create: `tests/test_analytics_control_export.py`

**Interfaces:**
- Produces: `snapshot["analytics"]` serialized from `AnalyticsDashboardV2.to_snapshot()` containing `schema_version: 2`, independent `generated_at` and `coverage`, backward-compatible top-level 7-day keys, and `ranges` (`1d`, `3d`, `7d`, `2w`, `1m`, `all`) with backward-compatible flat keys + v2 fields.

- [ ] **Step 1: Write failing tests in `tests/test_analytics_control_export.py`**
  - Test `ControlPlaneCog._refresh_snapshot` writes `schema_version == 2`, all 6 ranges, legacy top-level 7-day keys matching `ranges["7d"]`, zero forbidden PII keys (`user_id`, `author_id`, `question`, `content`), and zero raw integer snowflakes inside exported JSON.
  - Test `build_page_revisions(snapshot)` produces the exact same revision hashes before and after `snapshot["analytics"]` changes (proving analytics ticks never trigger Control save conflicts).
  - Test golden fixture contract against `tests/fixtures/analytics_v2_snapshot.json` verifying deterministic keys, ISO-8601 `Z` timestamps under `TZ=Asia/Manila`, `None` vs `0` semantics, and backward compatibility with the keys read by `web/rob-bot-site-production:docs-site/control-analytics.js`.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_analytics_control_export.py -v`
- [ ] **Step 3: Update `ControlPlaneCog._refresh_snapshot` and generate golden fixture**
  - Use `self.analytics.dashboard(guild.id)` (injected from `bot.runtime.analytics`) in `ControlPlaneCog._refresh_snapshot`.
  - Commit deterministic golden fixture at `tests/fixtures/analytics_v2_snapshot.json`.
- [ ] **Step 4: Run Stage 2 full verification gate**
  - Run: `.venv/bin/python scripts/verify.py`
  - Update `docs/superpowers/plans/2026-11-19-critical-path.md` marking Stage 2 `[x]`.
