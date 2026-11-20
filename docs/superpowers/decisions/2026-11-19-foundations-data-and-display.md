# Foundations, Data Collection, and Data Display Decisions

Date: 2026-11-19
Topic: Core codebase foundations, data collection architecture, data display, and verification standards
Status: accepted

## Context

The repository owner approved the architecture in `docs/superpowers/specs/2026-11-19-foundations-data-and-display-overview.md` and `docs/superpowers/specs/2026-11-19-foundations-data-and-display-agent-spec.md`, and delegated operational and engineering judgment to the agent as operations manager.

Two additional operational constraints guide these choices:

1. The bot serves a single community of roughly 1,700 members with low message and voice volume, running locally on macOS with SQLite (while keeping PostgreSQL portability intact). Solutions must stay lean and avoid enterprise infrastructure bloat.
2. Engineering quality must enforce modern agentic-era standards: strict linting, formatting, typing, automated architectural contract tests, real-migration SQLite testing, and root-cause fixes instead of brittle workarounds.

## Decisions

### D1: Passive data collection scope

**Options considered:**
- Option A: Feature metrics only. Lowest scope, no guild pulse metrics.
- Option B: Authoritative feature metrics plus guild-level hourly message counts and observed voice minutes in allowlisted public channels, with zero per-user behavioral timelines.
- Option C: Per-channel and per-user activity timelines. High privacy, policy, and storage cost.

**Decision:** Option B.

**Reason:** Gives meaningful server health visibility for a 1,700-member community without reading message content, enabling privileged intents, or profiling individual members.

**Consequences:** `intents.message_content` and `intents.members` remain unnecessary for analytics. Passive telemetry tables never contain `user_id` or message text.

### D2: Retention policy

**Options considered:**
- Option A: 90-day hourly passive rollups, 365-day daily rollups, indefinite non-anonymous feature ledgers, and explicit separate retention for anonymous content.
- Option B: Retain raw passive events indefinitely.
- Option C: Retain aggregates for 30 days only.

**Decision:** Option A.

**Reason:** Keeps local SQLite compact and bounded while supporting `1d`, `3d`, `7d`, `2w`, `1m`, and `all` reporting windows cleanly.

**Consequences:** Phase 2 (Stage 3 on the critical path) includes a daily rollup and pruning job tracked in `guild_job_state`.

### D3: Outage and crash durability for passive telemetry

**Options considered:**
- Option A: Bounded in-memory aggregation with periodic batched SQLite flush and explicit `telemetry_coverage` gap recording. Tier A business facts stay strictly transactional.
- Option B: Disk write-ahead spool before SQLite.

**Decision:** Option A.

**Reason:** At low activity for 1,700 members, a 15-second batched flush keeps potential hard-kill loss tiny without adding custom disk-spool recovery complexity. Gateway downtime is still honestly shown through `telemetry_coverage`.

**Consequences:** Reports explicitly distinguish measured `0`, `partial` coverage with gaps/drops, and `unavailable`.

### D4: Discord display richness

**Options considered:**
- Option A: Discord-native embeds, interactive invoker-bound range/category views, pagination, and Unicode sparklines.
- Option B: Server-rendered PNG chart attachments via matplotlib/Pillow.

**Decision:** Option A.

**Reason:** Zero heavy image dependencies, fast interaction responses, crisp rendering across Discord light/dark mobile and desktop clients, and pure deterministic unit tests.

**Consequences:** Add a shared `src/marwie_bot/shared/formatting.py` module and feature `render.py` modules. Revisit PNG charts only if real operator usage later demands them.

### D5: Analytics audience and command confirmations

**Options considered:**
- Option A: Keep `/analytics` restricted to `manage_guild` ephemeral responses and keep universal command confirmation unchanged for this foundation rollout.
- Option B: Add a public community stats command and exempt read-only commands from confirmations immediately.

**Decision:** Option A.

**Reason:** Keeps policy and permission changes isolated from foundation, collection, and display engineering work.

**Consequences:** Existing confirmation tests and staff-only analytics privacy remain intact. Public member stats or confirmation exemptions can be decided separately later.

### D6: Local vs hosted Control analytics transport

**Options considered:**
- Option A: Prove the versioned `schema_version: 2` analytics contract on the shared local SQLite Control path first, keeping backward-compatible flat 7-day keys and golden JSON fixtures. Defer hosted Vercel/Neon push sync.
- Option B: Build a remote push worker to hosted Neon in the same rollout.

**Decision:** Option A.

**Reason:** Matches the active local macOS hosting topology without introducing credential handling, retry queues, or cross-network failure modes prematurely.

**Consequences:** `main` publishes `schema_version: 2` analytics alongside legacy 7-day keys inside `control_guild_snapshots` and verifies compatibility with golden fixtures. `web/rob-bot-site-production` UI adoption happens separately on the website production line.

### D7: Scale calibration and agentic-era verification harness

**Options considered:**
- Option A: Keep existing minimal Ruff rules (`E, F, I, B, UP`) and rely on manual code review to catch architectural drift.
- Option B: Expand Ruff rules (`SIM, RUF, ASYNC, DTZ, PIE, PT, T20`), add mechanical architectural contract tests (`tests/test_architecture_contracts.py`) with explicit shrinking ratchets for legacy anti-patterns, fix `migrations/env.py` so CLI `DATABASE_URL` never mutates live `./data/marwie.db`, and provide a single `scripts/verify.py` verification gate.

**Decision:** Option B.

**Reason:** Mechanical checks catch regressions deterministically on every agent run while keeping runtime architecture appropriately simple for a 1,700-member server.

**Consequences:** Every stage runs `scripts/verify.py` before completion. Legacy anti-pattern ratchets shrink stage by stage until zero legacy exemptions remain in Stage 5.

## Later changes

None yet.
