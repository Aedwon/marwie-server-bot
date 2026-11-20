# Foundations, Data Collection, and Data Display (Human Overview)

Date: 2026-11-19
Status: approved (decisions locked in `docs/superpowers/decisions/2026-11-19-foundations-data-and-display.md`)
Audience: Human owner and reviewers
Agent companion spec: [2026-11-19-foundations-data-and-display-agent-spec.md](2026-11-19-foundations-data-and-display-agent-spec.md)
Second-opinion audit: GPT-6.2 Sol High architectural audit (synthesized below)

> [!IMPORTANT]
> This document is what **you** read. It explains the problems found in the current bot, the proposed architecture, the rollout order, and the six product decisions that need your input.
> Implementing and reviewing agents use the companion normative spec ([2026-11-19-foundations-data-and-display-agent-spec.md](2026-11-19-foundations-data-and-display-agent-spec.md)) for exact interfaces, database invariants, and test gates.

---

## 1. Executive Summary

The bot already has a clean domain-first package layout and an explicit SQLAlchemy + Alembic foundation. It does not need a rewrite.

It does have three structural weaknesses that limit both reliability and how well it collects and shows community data:

1. **Coding patterns have drifted across features.** Several cogs own multi-step business logic directly, database transactions rely on an unsafe ambient session hack, SQLite connections do not enable foreign keys or WAL mode, feature settings and runtime checkpoints are mixed in unvalidated JSON blobs, and cross-feature calls reach into private cog methods.
2. **Data collection is incomplete and occasionally wrong.** Analytics currently counts 7 raw totals over one fixed 168-hour window. Some of those counts can lose real history (for example, reopening a ticket clears `closed_at` on the ticket row, erasing the prior closure from weekly analytics even though `ticket_events` recorded it). Meanwhile, passive community signals like message volume and voice activity are not collected at all.
3. **Data display is rigid and out of sync across branches.** Discord commands mostly build embeds inline inside cogs with no period switching, filtering, or pagination. At the same time, the production Control site (`web/rob-bot-site-production`) already has a multi-range analytics UI (`1d`, `3d`, `7d`, `2w`, `1m`, `all`), while `main` still publishes only a flat 7-day summary, and the web chart adds unlike counters together (such as quiz answers plus the reputation events awarded by those answers).

The plan fixes these three areas in order: **Foundations first, Data Collection second, Data Display third**, delivered in small vertical slices that keep every existing feature working.

---

## 2. What We Found Today (Codebase Audit + GPT-6.2 Sol High)

Both my direct inspection of `main` (commit `c6ad745`) plus `web/rob-bot-site-production` (commit `5cccdb7`) and GPT-6.2 Sol High's independent audit converged on the same core issues.

### 2.1 Foundation and Coding Pattern Gaps

| Area | Current behavior in the repo | Why it hurts |
| --- | --- | --- |
| **Fat cogs and thin services** | `TicketsCog`, `QuizzesCog`, `ModerationCog`, `ShowcaseCog`, and `CoworkingCog` mix Discord I/O, validation, state transitions, and persistence. `TicketService.claim` is a one-line wrapper around a generic `set_state`. | Business rules cannot be reused cleanly across slash commands, buttons, and Control. Control currently reaches into `ReputationCog._sync_roles` directly, and `TicketPanelView` looks up `TicketsCog` by string name. |
| **Ambient transaction hack** | `Database.transaction()` stores a `_ManagedAsyncSession` in a `ContextVar` and silently turns inner `session.commit()` calls into `flush()`. | Child async tasks inherit the same `ContextVar` session. Any concurrent DB work inside a transaction risks corrupted session state under SQLAlchemy's async rules. |
| **Unconfigured SQLite runtime** | `Database.__init__` only sets `PRAGMA query_only=ON` in cutover mode. It never sets `PRAGMA foreign_keys=ON`, `PRAGMA journal_mode=WAL`, or `PRAGMA busy_timeout`. | Foreign-key constraints are not enforced on local SQLite, and concurrent bot + local Control writes risk `database is locked` errors. |
| **Inconsistent schema and timestamps** | `migrations/env.py` imports `marwie_bot.db.models` but omits `control_plane.models`. Some tables have `guilds` foreign keys and others do not. SQLite timestamp strings from SQL `CURRENT_TIMESTAMP` (second precision) sort differently from Python `datetime.now(UTC)` (microsecond precision) at the same instant. | Schema autogeneration misses Control tables, orphan rows can accumulate, and window-boundary queries can mis-bucket rows right on period edges. |
| **Fragmented configuration** | Every cog creates its own `ResourceService` and `FeatureConfigService`. `FeatureConfigService.update_config()` reads, merges, and rewrites the whole JSON blob and `enabled` flag. Operational checkpoints (`last_reported_at`, `last_posted_at`) live inside the same JSON blob as user settings. | Overlapping writes can revert a feature toggle or drop a setting. Reputation thresholds are parsed separately in `ReputationCog` and `GuildSnapshotBuilder`. |
| **Confirmation and error seams** | `install_command_confirmations` monkey-patches private `command._callback`. When a user clicks Approve, original command checks do not run again. Error mapping differs between slash commands, button views, and Control actions. | A member whose permissions changed during the 60-second confirmation window could still trigger a privileged action unless the callback rechecks live permissions. |
| **Uneven worker reliability** | Quizzes and Pomodoro use clean deadline workers with wakeup events, and Compromise Trap records `interrupted` incidents safely on restart. In contrast, Analytics, Showcase, and AI Updates run plain loops without per-guild or per-source fault isolation, and Control's `FOR UPDATE SKIP LOCKED` does not lock rows on SQLite. | One broken guild or failing RSS feed can stall or kill loop progress for other guilds or sources. |

### 2.2 Data Collection Gaps

| System | What is stored today | What is missing or inaccurate |
| --- | --- | --- |
| **Tickets** | `tickets` row plus append-only `ticket_events`. | Analytics queries `Ticket.closed_at`, which `reopen()` clears to `NULL`. Reopening a ticket erases the prior closure from reports. Transcript logging also says "transcript logged" even if the log channel is missing or upload fails. |
| **Quizzes** | Questions, sessions, answers, deadlines. | Answering commits `quiz_answers` before awarding reputation in a second transaction. A failure between them drops the points. Closing commits before sending the summary message. |
| **Reputation** | Append-only `reputation_events` and cached `reputation_totals`. | `on_message` only writes qualifying awards after a 10-minute cooldown, so reputation events are not a measure of message activity. Cooldown checks and total increments are read-modify-write and can race. |
| **Message logs** | Ephemeral Discord embeds on edit/delete only. | Zero persisted message counts or activity history. Content-less edits can emit misleading empty before/after embeds. |
| **Voice** | `temporary_voice_channels` while a temp room exists; deleted when empty. | Zero voice attendance or duration data. `on_voice_state_update` also lacks an early same-channel check, so muting or deafening triggers DB lookups. |
| **Anonymous systems** | Both `anonymous_questions` and `anonymous_messages` persist author ID and content. | Anonymous questions insert before posting to Discord, so failed posts still count in analytics. Anonymous message renumbering queues live only in memory. Audit privacy checks only verify `@everyone` cannot view the channel. |
| **AI updates** | Sources, `last_checked_at`, and deduplicated items. | Storing an item happens before posting to Discord. If Discord send fails, future polls skip that item forever as a duplicate. Failed HTTP fetches still advance `last_checked_at`. |
| **Showcase & Coworking** | Spotlight rows and Pomodoro sessions. | Showcase ranks using live Discord thread counts only (no historical trend). Pomodoro lacks actual completion timestamp and delivery status. `/lfg` posts are not recorded. |
| **Moderation** | `moderation_cases` and `compromised_account_incidents`. | `/timeout`, `/kick`, and `/ban` execute on Discord before inserting the case, creating an audit gap if the DB write fails. Compromise Trap is already the strongest durability model in the repo. |
| **Guild membership** | `guild.members` snapshot sample. | The privileged Members intent is disabled (`intents.members = False`), so `guild.members` is only an incomplete cache sample and cannot represent true member counts or join/leave trends. |

### 2.3 Data Display and Control Gaps

- **Discord displays are bare and inconsistent.** Inline embeds live inside cogs instead of testable renderers. `/analytics` shows 7 flat numbers for one fixed 7-day window. `/rank` and `/profile` duplicate the same embed while `/leaderboard` prints sequential 1..N numbers that disagree with `/rank` when members tie. `/history` hard-caps at 10 cases with no pagination. `/setup status` promises "configured resources and feature overrides" in its description, yet never shows feature flags or overrides.
- **Branch drift between `main` and `web/rob-bot-site-production`.** The production Control UI (`control-analytics.js`) already has buttons for `1d`, `3d`, `7d`, `2w`, `1m`, and `all` plus a line chart. On `main`, the bot only sends flat 7-day numbers. Worse, the web branch's chart sums all six counters into one line, double-counting events like quiz answers + reputation points earned from those quiz answers.
- **Zero vs missing data is invisible.** Neither Discord nor Control distinguishes a genuine `0` (the bot was running and saw zero activity) from a gap (the bot was offline, restarting, or telemetry was disabled).

---

## 3. Target Architecture (Three Layers)

We build three cleanly separated layers in order so each layer gives leverage to the next.

```mermaid
flowchart TD
    subgraph L1["Layer 1: Core Foundations"]
        APP["App Runtime Composition Root\n(shared services, cache, lifecycle)"]
        DB["Explicit Session & Transaction Seam\n(SQLite WAL/FK + Postgres parity + UTC contract)"]
        CFG["Typed Settings vs Operational State\n(atomic patches + invalidation)"]
        WRK["Fault-Isolated Workers & Uniform Errors"]
    end

    subgraph L2["Layer 2: Data Collection"]
        BIZ["Tier A: Authoritative Business Facts\n(tickets, quizzes, moderation, reputation,\nanon, AI feeds, showcase, coworking)"]
        PASS["Tier B: Privacy-Bounded Passive Telemetry\n(guild hourly message & voice rollups;\nbounded batch writer + coverage tracking)"]
    end

    subgraph L3["Layer 3: Query & Display"]
        RM["Shared Analytics Read Model\n(typed ranges, buckets, coverage,\nexplicit numerator/denominator ratios)"]
        DC["Discord Presentation\n(pure render.py + period selectors + pagination)"]
        CP["Control Export Contract\n(versioned JSON alongside legacy 7d keys;\ncross-runtime fixture verified)"]
    end

    L1 --> L2
    BIZ --> RM
    PASS --> RM
    RM --> DC
    RM --> CP
```

### Layer 1: Good Foundations and Coding Patterns Across the Whole Codebase

- **Standardized deep feature modules.** Every non-trivial feature follows one predictable layout:
  - `cog.py`: thin Discord adapter (slash commands, listeners, guild/permission guards, reply delivery).
  - `service.py` (or `workflow.py`): deep domain operations that own validation, state transitions, and transaction boundaries. Called identically by slash commands, Discord views, and Control.
  - `repository.py`: SQLAlchemy queries accepting an explicit session (or opening a short session for single reads). No hidden commits inside multi-step transactions.
  - `render.py`: pure formatting functions (`typed DTO -> discord.Embed / text`) with zero Discord or DB I/O.
  - `views.py`: Discord UI views and modals receiving explicit dependencies instead of calling `bot.get_cog("...")`.
- **Single Composition Root.** Shared services (`ResourceService`, `FeatureConfigService`, `TelemetryCollector`, `AnalyticsQueryService`) are constructed once on the bot runtime instead of re-instantiated inside every cog's `setup()`.
- **Explicit transactions and SQLite/Postgres parity.**
  - Replace the `ContextVar` ambient transaction hack on all new and refactored workflows with explicit `async with database.unit_of_work() as session:` passed into repositories.
  - Enable `PRAGMA foreign_keys=ON`, `PRAGMA journal_mode=WAL`, and `PRAGMA busy_timeout=5000` on SQLite connections (while keeping `query_only=ON` in cutover mode).
  - Standardize UTC timestamps across Python and SQLite/Postgres, register all ORM models in `migrations/env.py`, and add composite indexes matching actual queries.
- **Typed configuration separated from operational checkpoints.**
  - Split user-configured feature settings (validated via typed schemas with atomic updates) from bot-managed runtime checkpoints (such as `last_reported_at`, `last_posted_at`, `last_checked_at`).
  - Cache guild config and resource mappings in one shared read cache with explicit invalidation whenever Discord commands or Control actions update them.
- **Hardened safety seams.**
  - Keep the one-click confirmation flow, and enforce live permission/hierarchy rechecks inside the workflow right before privileged mutations execute.
  - Route all expected operational errors (`UserFacingCommandError`) and unexpected failures (error reference IDs) through one shared error handler across slash commands, views, and Control.
  - Standardize background loops with per-guild/per-source error containment, conditional job claiming, and explicit `interrupted` state recovery.

### Layer 2: Data Collection

Data collection splits into two tiers with different durability and privacy guarantees:

1. **Tier A: Authoritative Business Facts (strong durability, exact semantics).**
   - Query domain outcomes from canonical feature tables instead of mutable fields.
   - Example: ticket analytics counts `opened`, `claimed`, `closed`, `reopened`, and `deleted` transitions from `ticket_events`, plus distinct tickets closed and current open backlog.
   - Close durability gaps in high-risk workflows: atomic quiz answer + reputation award, explicit delivery state on AI update items so failed sends can retry without duplicate spam, moderation case audit durability, and separating anonymous submission from published post.
2. **Tier B: Privacy-Bounded Passive Guild Telemetry (bounded, aggregate-first).**
   - Captures **guild-level hourly UTC rollups** only: eligible human message count, active channel count, and observed voice minutes (plus optional per-channel rollup for explicitly allowlisted public channels only, if you want channel breakdowns).
   - **No message text is ever read or stored** for analytics (`ENABLE_MESSAGE_CONTENT` remains unnecessary for analytics).
   - **No persistent per-user behavioral timelines** are created. Voice presence is tracked transiently in memory while a member is connected, converted into guild-level hourly minutes on channel change or periodic flush, and cleared on leave or restart.
   - **Strict exclusions:** private, staff, moderation, ticket, anonymous, and bot-log channels are excluded by default.
   - **Backpressure protection:** Discord listeners (`on_message`, `on_voice_state_update`) only push lightweight counters to a bounded in-memory collector. One background `TelemetryWriter` flushes aggregated deltas in short batched SQLite transactions every few seconds. If the database is briefly busy or overloaded, telemetry drops or coalesces cleanly while recording the drop count, without ever stalling slash commands or moderation actions.
3. **Explicit Coverage and Freshness.**
   - Every guild records collection health per metric family (when collection started, last healthy flush, dropped batches, and known downtime windows).
   - Reports distinguish three states clearly: **measured zero** (`0`), **partial coverage** (`12*` with a note explaining the gap), and **unavailable** (not enabled or never collected).

### Layer 3: Data Display and Control Export

1. **One Shared Read-Model Seam.**
   - `AnalyticsQueryService` computes one typed report object for any requested time range (`1d`, `3d`, `7d`, `2w`, `1m`, `all`).
   - Every metric carries its exact definition, unit, UTC bucket series, totals, numerator + denominator for ratios (like quiz accuracy), generation timestamp, and coverage status.
   - Unlike metrics are never added together into a fake single "total activity" number.
2. **Upgraded Discord Display.**
   - Pure `render.py` builders turn read models into crisp, scannable embeds with consistent formatting, Discord native `<t:...:R>` timestamps, delta/trend context, and coverage footnotes.
   - Interactive, invoker-bound Discord views add:
     - Range switcher (`1d` / `3d` / `7d` / `2w` / `1m` / `All`) and category tabs (Overview, Operations, Community, Activity) on `/analytics`.
     - Stable pagination on `/history`, `/leaderboard` (with tie-aware rank numbers matching `/rank`), and list commands.
     - Clear separation between `/rank` (compact reputation card) and `/profile` (broader community profile), plus fixing `/setup status` so it displays both resource mappings and feature states/overrides.
   - Optional visual charts (clean ASCII/Unicode sparklines first; rendered PNG charts via an explicit later phase only if you want image attachments in Discord).
3. **Clean Cross-Branch Control Contract.**
   - Respects `AGENTS.md` branch ownership completely: `main` owns collection, metric math, and writing the versioned snapshot payload; `web/rob-bot-site-production` owns rendering it in Control.
   - `main` publishes a versioned `analytics` payload containing both the backward-compatible flat 7-day keys and the structured `schema_version: 2` multi-range per-metric series + coverage metadata.
   - `analytics` carries its own `generated_at` and `coverage` independent of configuration snapshot freshness, and `page_revisions` stays strictly tied to editable settings so incoming analytics never causes edit conflicts on Control pages.
   - Cross-runtime JSON fixture tests ensure Python-generated payloads parse cleanly in Node under `TZ=Asia/Manila` and UTC.

---

## 4. Phased Rollout Roadmap (No Big-Bang Rewrite)

| Phase | Focus | Concrete deliverables | Why this order |
| --- | --- | --- | --- |
| **Phase 0** | **Contract Lock** | Finalize your answers to the 6 decisions in Section 6, record accepted decisions in `docs/superpowers/decisions/`, and write the Phase 1 implementation plan. | Prevents rework on privacy, retention, and display scope. |
| **Phase 1** | **Foundations + Ticket Analytics Slice** | Composition root on `MarwieBot`; explicit `unit_of_work` session seam; SQLite WAL + FK + busy timeout + UTC contract; ORM model registry in `migrations/env.py`; typed feature settings vs operational checkpoints; shared config cache; unified error seam; **first vertical slice: event-based Ticket Analytics** shared by Discord renderer and versioned export; real migrated file-backed SQLite integration tests + Postgres parity checks. | Proves every new pattern end-to-end on real existing data with near-zero user disruption. |
| **Phase 2** | **Passive Telemetry Pilot + Display Upgrade** | Bounded `TelemetryCollector` + `TelemetryWriter` + `guild_activity_hourly` + `collection_coverage` tables; one-guild/allowlisted pilot measuring latency and SQLite lock behavior; multi-range `/analytics` with interactive range/category selector and pure `render.py`; tie-consistent `/leaderboard`, paginated `/history`, and fixed `/setup status`; versioned `analytics` export contract on `main` (and separate follow-up PR on `web/rob-bot-site-production` to render per-metric charts and coverage badges). | Delivers the core data-collection and display upgrade safely with real telemetry and coverage honesty. |
| **Phase 3** | **Risk-Ordered Feature Migrations** | Migrate existing features onto the Layer 1 workflow/transaction/renderer patterns in risk order: (1) Quiz answer + reputation atomicity, (2) AI feed delivery vs dedupe separation, (3) Moderation audit-before-or-reconciled durability, (4) Reputation race-safe cooldown + total update, (5) Voice listener guard + Showcase/Coworking durable outcomes, (6) Remove remaining ambient-session usage and cross-cog private calls. | Fixes the highest-risk data-integrity bugs first without stalling feature delivery. |

---

## 5. Agreement and Synthesis with GPT-6.2 Sol High

GPT-6.2 Sol High audited the repository independently with zero prompting on my specific conclusions. Our findings aligned closely:

- **Strong shared agreement:** Keep the domain-first package structure and SQLite-first local deployment; eliminate fat cogs and ambient-session transactions; fix SQLite FK/WAL/busy-timeout and UTC timestamp comparability; split settings from runtime checkpoints; use `ticket_events` as the canonical source for ticket metrics; avoid storing message content or per-user surveillance timelines; bound passive writes behind a batched writer with visible coverage gaps; keep `main` and `web/rob-bot-site-production` decoupled via a versioned contract + fixture tests.
- **High-value catches from GPT-6.2 Sol High incorporated into this spec:**
  - Reopening a ticket currently clears `Ticket.closed_at`, erasing historical closures from weekly reports.
  - SQLite second-precision `CURRENT_TIMESTAMP` strings and microsecond-precision Python UTC ISO strings sort inconsistently at boundary instants.
  - The production web branch's chart sums unlike metrics (`quiz_answers` + `reputation_events`), causing double-counting.
  - `on_voice_state_update` lacks an early `before.channel == after.channel` guard, triggering DB queries on mute/unmute events.
  - `migrations/env.py` misses `control_plane.models`, and several integration tests create tables directly from ORM metadata instead of running Alembic migrations.
  - Approval clicks on `CommandConfirmationView` bypass original slash command permission checks unless rechecked before privileged mutations.

---

## 6. Decisions Needed From You Before Planning

The agent spec currently uses the **Recommended default** column as explicit `DRAFT DEFAULTS`. Please review these six choices and tell me if you want to keep each default or change it.

| # | Decision | Options and tradeoffs | Recommended default |
| --- | --- | --- | --- |
| **D1** | **Passive data collection scope** | **A.** Feature metrics only (fastest, zero passive listeners). **B.** Feature metrics + guild-level hourly message counts & observed voice minutes in allowlisted public channels (rich server health trends, low privacy risk). **C.** Per-channel + per-user activity timelines (deepest drill-down, highest privacy/policy & storage burden). | **Option B** (start with Phase 1 feature metrics, then pilot Option B guild-level hourly rollups; optionally include per-channel totals for allowlisted public channels only, never per-user timelines). |
| **D2** | **Retention policy** | **A.** Keep passive hourly aggregates for 90 days (plus optional daily rollups for 1 year); keep feature audit records (moderation, tickets, reputation) indefinitely with explicit separate retention/deletion rules for anonymous content. **B.** Keep raw passive events indefinitely (large DB growth + privacy exposure). **C.** Keep aggregates for 30 days only. | **Option A** (90-day hourly passive rollups, 365-day daily rollups, explicit separate retention for sensitive anonymous records). |
| **D3** | **Outage & crash handling for passive telemetry** | **A.** Bounded in-memory buffer + periodic flush + visible coverage gap markers (zero extra disk I/O, minor batch loss only on sudden hard kill, honest reporting of gateway downtime). **B.** Local disk write-ahead spool before SQLite (survives local crash, adds I/O and recovery complexity, still misses Discord gateway downtime). | **Option A** for passive telemetry; keep all Tier A business records strictly durable before confirming to users. |
| **D4** | **Discord display richness** | **A.** Clean Discord-native embeds + interactive range/category buttons + Unicode trend sparklines + pagination (zero heavy dependencies, fast, accessible on mobile). **B.** Rendered PNG chart images attached to embeds (richer visuals, adds matplotlib/Pillow dependency, slower response times, harder on mobile dark/light themes). | **Option A** for Phase 1 and Phase 2; revisit PNG charts only after real data proves a need. |
| **D5** | **Analytics audience & command confirmation** | **A.** Keep `/analytics` private to `manage_guild` staff and keep universal command confirmation unchanged for now. **B.** Add a public/member-safe `/community-stats` summary and/or exempt read-only commands from confirmation prompts. | **Option A** for the foundation rollout so policy changes do not tangle with architectural changes; we can add a public summary or read-only confirmation change as a small follow-up decision. |
| **D6** | **Local vs hosted Control analytics** | **A.** Prove the versioned analytics contract on local SQLite Control first; defer hosted Vercel/Neon sync until needed. **B.** Add an explicit sanitized push/sync job to hosted Neon Control in Phase 2. | **Option A** (matches current local macOS hosting topology and avoids credential/retry surface area until hosted Control needs live local telemetry). |

---

## 7. Next Step

Once you confirm or adjust **D1 through D6** (and let me know if there are specific metrics or Discord views you want added or dropped), I will:

1. Lock the accepted decisions in `docs/superpowers/decisions/2026-11-19-foundations-data-and-display.md`.
2. Promote both specs from `draft` to `approved`.
3. Write the focused Phase 1 implementation plan in `docs/superpowers/plans/` before any code is modified.
