# Stage 4 Implementation Plan: Upgraded Discord Data Display Layer

> **For agentic workers:** Execute tasks strictly in order using TDD (write failing test -> confirm expected failure -> write smallest passing implementation -> run focused tests -> run `scripts/verify.py`). Never run `alembic upgrade head` against `./data/marwie.db`.

Date: 2026-11-19
Status: locked (critiqued by GPT-6.2 Sol High; ready for Stage Orchestrator execution)
Critical path: `docs/superpowers/plans/2026-11-19-critical-path.md`
Depends on: `docs/superpowers/plans/2026-11-19-stage-2-analytics-and-export.md` (Tasks 2, 3, 4 and the non-activity tabs of Task 1 depend only on Stage 2; the Activity tab of Task 1 consumes Stage 3 passive metrics when available)
Specs:
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md`
- `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`

**Goal:** Upgrade every data-display command in Discord onto pure `render.py` builders and invoker-bound interactive views: multi-range tabbed `/analytics`, tie-consistent paginated `/leaderboard`, distinct `/rank` vs `/profile`, paginated `/history`, and complete `/setup status` showing both resources and feature flags/overrides, with `docs/commands.md` fully synchronized.

**Architecture:** Every feature display builds a typed read-model DTO in its service/repository, passes it to a pure `render.py` function (zero I/O), and hands the resulting embeds to thin cog handlers or shared `PaginatedEmbedView` / `AnalyticsExplorerView` controllers bound strictly to the invoking user.

**Tech Stack:** Python 3.12, discord.py 2.6, SQLAlchemy 2.0 async, pytest, ruff, mypy.

## Global Constraints

- Keep `/analytics` ephemeral and gated by `manage_guild` (per Decision D5).
- Keep universal slash-command confirmation behavior unchanged (per Decision D5).
- All interactive display views MUST check `interaction.user.id == invoker_id` and disable controls cleanly on timeout.
- Every `render.py` module MUST have zero database, SQLAlchemy, or Discord network I/O imports.
- Update `docs/commands.md` in the same change for every parameter or behavioral update, verified by `test_all_slash_commands_documented_in_commands_manual`.
- Keep all prose aligned with `AGENTS.md` (plain language, no em dashes, use `instead of`).

---

## File Table

| Path | Action | Purpose |
| --- | --- | --- |
| `src/marwie_bot/features/analytics/views.py` | create | `AnalyticsExplorerView` invoker-bound range selector (`1d`, `3d`, `7d`, `2w`, `1m`, `All`) and category tabs (`Overview`, `Operations`, `Community`, `Activity`) |
| `src/marwie_bot/features/analytics/cog.py` | modify | Add optional `range` choice parameter to `/analytics` and attach `AnalyticsExplorerView` |
| `src/marwie_bot/features/reputation/render.py` | create | Pure renderers for compact `/rank` (with tier progress bar), detailed `/profile` (with activity & quiz stats), and paginated competition-ranked `/leaderboard` |
| `src/marwie_bot/features/reputation/repository.py` | modify | Support offset/limit leaderboard queries and total ranked member count; compute competition rank consistently with `rank()` |
| `src/marwie_bot/features/reputation/service.py` | modify | Add `RankedMember(rank, user_id, points)` competition-ranked leaderboard helper (`#1, #1, #3` on ties) |
| `src/marwie_bot/features/reputation/cog.py` | modify | Replace inline embeds in `/rank`, `/profile`, and `/leaderboard` with `reputation/render.py` and `PaginatedEmbedView` |
| `src/marwie_bot/features/moderation/render.py` | create | Pure renderers for paginated `/history` embeds, member DM notices, and staff audit log embeds |
| `src/marwie_bot/features/moderation/repository.py` | modify | Support paginated history listing (`limit`, `offset`) and total case count for a target member |
| `src/marwie_bot/features/moderation/service.py` | modify | Expose `history_page` / full bounded history listing for pagination (removing the silent 10-case cap) |
| `src/marwie_bot/features/moderation/cog.py` | modify | Use `moderation/render.py` and `PaginatedEmbedView` for `/history`, audit log, and member DM embeds |
| `src/marwie_bot/features/configuration/render.py` | create | Pure renderer for `/setup status` showing both configured resources (with stale markers) AND all `FeatureName` flags + typed setting summaries |
| `src/marwie_bot/features/configuration/cog.py` | modify | Delegate `/setup status` embed generation to `configuration/render.py` |
| `docs/commands.md` | modify | Update `/analytics`, `/rank`, `/profile`, `/leaderboard`, `/history`, and `/setup status` entries to match exact implementation |
| `tests/test_discord_display_upgrade.py` | create | Unit and interaction tests for `AnalyticsExplorerView`, tie-consistent `/leaderboard` vs `/rank`, distinct `/rank` vs `/profile`, paginated `/history`, and complete `/setup status` |

---

## Tasks

### Task 1: Interactive Multi-Range `/analytics` Explorer View

**Files:**
- Create: `src/marwie_bot/features/analytics/views.py`
- Modify: `src/marwie_bot/features/analytics/cog.py`
- Create: `tests/test_discord_display_upgrade.py`

**Interfaces:**
- Produces:
  - `AnalyticsExplorerView(invoker_id: int, guild_id: int, analytics: AnalyticsService, initial_range: RangeKey = "7d", initial_category: AnalyticsCategory = "overview", *, timeout: float = 180.0)`:
    - Row 0: `discord.ui.Select` period picker (`1d`, `3d`, `7d`, `2w`, `1m`, `All`), which respects Discord's 5-buttons-per-ActionRow limit cleanly with zero awkward wrapping.
    - Row 1: 4 category buttons (`Overview`, `Operations`, `Community`, `Activity`).
  - `/analytics [period: 1d|3d|7d|2w|1m|all]` (optional, defaults to `7d`; defers ephemerally BEFORE DB reads, stores message reference on the view, and edits message cleanly on timeout).

- [ ] **Step 1: Write failing tests in `tests/test_discord_display_upgrade.py`**
  - Test `/analytics` works end-to-end through the `CommandConfirmationView` approval interaction (deferring ephemerally before DB queries and returning `wait=True` message reference to `AnalyticsExplorerView`).
  - Test `AnalyticsExplorerView` layout obeys Discord component limits (Row 0 Select with 6 options; Row 1 <= 4 buttons; max 5 components per row).
  - Test `AnalyticsExplorerView` rejects non-invoker clicks ephemerally.
  - Test switching range from `7d` to `1m` calls `analytics.range_report(guild_id, "1m")` (caching fetched reports per view instance) and edits the message with the updated embed.
  - Test switching category tabs (`overview` -> `operations` -> `community` -> `activity`) updates active button styles and embed content without re-querying DB for the same range.
  - Test `on_timeout` disables all controls and edits the stored message cleanly (handling `discord.HTTPException` quietly).
  - Test Discord embed limits explicitly across all rendered embeds: description `<= 4096` chars, every field `<= 1024` chars, total message embed chars `<= 6000`.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_discord_display_upgrade.py -k analytics -v`
- [ ] **Step 3: Implement `analytics/views.py` and update `analytics/cog.py`**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 2: Tie-Consistent Paginated `/leaderboard` and Distinct `/rank` vs `/profile`

**Files:**
- Create: `src/marwie_bot/features/reputation/render.py`
- Modify: `src/marwie_bot/features/reputation/repository.py`
- Modify: `src/marwie_bot/features/reputation/service.py`
- Modify: `src/marwie_bot/features/reputation/cog.py`
- Modify: `tests/test_discord_display_upgrade.py`

**Interfaces:**
- Produces:
  - `RankedEntry(rank: int, user_id: int, points: int)` using standard competition ranking (`1, 1, 3`) identical to `ReputationRepository.rank()`
  - `ReputationService.ranked_leaderboard(guild_id: int) -> list[RankedEntry]` (fetches the guild's leaderboard snapshot ONCE per `/leaderboard` command and computes competition rank in memory for deterministic, zero-drift pagination across pages, right-sized for a 1,700-member server)
  - `render_rank_embed(member_mention: str, profile: ReputationProfile, thresholds: ReputationThresholds) -> discord.Embed` (compact card with tier, rank, points, and progress bar toward next tier)
  - `render_profile_embed(member_mention: str, profile: ReputationProfile, thresholds: ReputationThresholds, *, quiz_correct: int = 0, quiz_total: int = 0) -> discord.Embed` (richer profile with activity breakdown and quiz accuracy)
  - `render_leaderboard_pages(entries: Sequence[RankedEntry], *, page_size: int = 10) -> list[discord.Embed]`

- [ ] **Step 1: Write failing tests in `tests/test_discord_display_upgrade.py`**
  - Seed three users with points `[200, 200, 100]`. Assert `ranked_leaderboard` returns ranks `[1, 1, 3]` matching `ReputationService.profile()` rank for every single user (solving the tie mismatch head-on).
  - Assert `render_rank_embed` includes next-tier progress (or max-tier badge for Mentor) and is distinct from `render_profile_embed`.
  - Assert `render_leaderboard_pages` chunks 25 users into 3 embeds (`Page 1 of 3`, etc.) and respects Discord 4,096-char description and 6,000-char embed limits.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_discord_display_upgrade.py -k "rank or profile or leaderboard" -v`
- [ ] **Step 3: Implement `reputation/render.py`, `ranked_leaderboard`, and thin cog wiring (defer before DB reads + `PaginatedEmbedView`)**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 3: Full Paginated `/history` and Pure `moderation/render.py`

**Files:**
- Create: `src/marwie_bot/features/moderation/render.py`
- Modify: `src/marwie_bot/features/moderation/repository.py`
- Modify: `src/marwie_bot/features/moderation/service.py`
- Modify: `src/marwie_bot/features/moderation/cog.py`
- Modify: `tests/test_discord_display_upgrade.py`

**Interfaces:**
- Produces:
  - `ModerationRepository.count_history(guild_id: int, target_id: int) -> int` and `list_history_page(guild_id: int, target_id: int, *, limit: int, offset: int) -> list[ModerationCaseRecord]` (supports full unbounded history browsing with zero artificial 10-case or 100-case truncation!)
  - `render_moderation_history_page(member_name: str, cases: Sequence[ModerationCaseRecord], *, page_index: int, total_pages: int, total_cases: int) -> discord.Embed`
  - `render_moderation_audit_embed(case: ModerationCaseRecord) -> discord.Embed`
  - `render_moderation_dm_embed(guild_name: str, case: ModerationCaseRecord) -> discord.Embed`

- [ ] **Step 1: Write failing tests in `tests/test_discord_display_upgrade.py`**
  - Seed 13 moderation cases for one user (plus verify page lookup works cleanly beyond 100 cases too). Assert page 0 returns newest 5, page 1 returns next 5, page 2 returns final 3, footers show exact `Page X of Y (13 total)`, 1,000-char reasons truncate safely within Discord's 1,024-char field and 6,000-char total embed limits, and `/history` defers ephemerally before DB reads.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_discord_display_upgrade.py -k history -v`
- [ ] **Step 3: Implement `moderation/render.py`, on-demand `count_history` + `list_history_page`, and wire async page-loader pagination in `ModerationCog.history`**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 4: Complete `/setup status` Renderer (`configuration/render.py`) and `docs/commands.md` Sync

**Files:**
- Create: `src/marwie_bot/features/configuration/render.py`
- Modify: `src/marwie_bot/features/configuration/cog.py`
- Modify: `docs/commands.md`
- Modify: `tests/test_discord_display_upgrade.py`

**Interfaces:**
- Produces:
  - `ResourceStatusItem(key: ResourceKey, label: str, stale: bool)`
  - `render_setup_status_pages(resources: Sequence[ResourceStatusItem], features: Sequence[FeatureConfigRecord]) -> list[discord.Embed]` (Page 1: Discord Resources with stale markers; Page 2: Feature Flags & Key Overrides using `configuration/schemas.py`)

- [ ] **Step 1: Write failing tests in `tests/test_discord_display_upgrade.py`**
  - Assert `render_setup_status_pages` includes both resource mappings (flagging stale IDs explicitly) AND every `FeatureName` enabled/disabled state plus non-default setting summaries (such as custom reputation thresholds, quiz interval, ignored log channels count, and passive telemetry status).
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_discord_display_upgrade.py -k setup_status -v`
- [ ] **Step 3: Implement `configuration/render.py`, wire `ConfigurationCog.status`, and update `docs/commands.md`**
- [ ] **Step 4: Run Stage 4 full verification gate**
  - Run: `.venv/bin/python scripts/verify.py`
  - Update `docs/superpowers/plans/2026-11-19-critical-path.md` marking Stage 4 `[x]`.
